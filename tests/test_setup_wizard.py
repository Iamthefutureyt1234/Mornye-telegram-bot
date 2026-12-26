"""Tests for the interactive ``setup.py`` first-run wizard.

The wizard is driven with scripted answers through injectable ``prompt`` /
``echo`` callables and a fake mornye ExtensionManager - no network, no real
credentials, no real Telegram token.  What IS real here: token/ID validation,
the menu flow, .env rendering/backup and the local-archive install calls.
"""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path

import pytest

import setup as setup_cli
from bot.config import ConfigurationError
from setup import (
    DEFAULT_REGISTRY_URL,
    SetupWizard,
    WizardAnswers,
    render_env,
    resolve_local_source,
    write_env_file,
)
from tests.fakes import FakeExtensionManager, FakeRegistryEntry

TOKEN = "54321:TEST_TOKEN_abcdefghijklmnop"
GOOD_IDS = "111,222"


def make_archive(path: Path, ext_id: str = "fake-ext", version: str = "1.0.0") -> Path:
    """A real .sflx-shaped ZIP with a manifest - what the wizard installs."""
    manifest = {
        "id": ext_id,
        "name": ext_id,
        "version": version,
        "runtime": "python",
        "entryPoint": "main.py",
    }
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("main.py", "# placeholder\n")
    return path


class ScriptedPrompts:
    """Feeds fixed answers to input() in order; records the questions."""

    def __init__(self, answers: list[str]) -> None:
        self.answers = list(answers)
        self.questions: list[str] = []

    def __call__(self, question: str) -> str:
        self.questions.append(question)
        if not self.answers:
            raise AssertionError(f"unexpected extra prompt: {question!r}")
        return self.answers.pop(0)


class Output:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, *parts) -> None:
        self.lines.append(" ".join(str(p) for p in parts))

    def text(self) -> str:
        return "\n".join(self.lines)


def build_wizard(
    tmp_path: Path,
    answers: list[str],
    *,
    manager: FakeExtensionManager | None = None,
    env_content: str | None = None,
) -> tuple[SetupWizard, Output]:
    manager = manager or FakeExtensionManager()
    env_path = tmp_path / ".env"
    if env_content is not None:
        env_path.write_text(env_content, encoding="utf-8")
    echo = Output()
    wizard = SetupWizard(
        prompt=ScriptedPrompts(answers),
        echo=echo,
        env_path=env_path,
        repo_root=tmp_path,
        manager_factory=lambda: manager,
    )
    return wizard, echo


# ---------------------------------------------------------------------------
# interactive flow
# ---------------------------------------------------------------------------


def test_interactive_local_folder_flow(tmp_path: Path) -> None:
    ext_dir = tmp_path / "Mornye-Extension" / "extensions"
    ext_dir.mkdir(parents=True)
    make_archive(ext_dir / "fake-ext.sflx")
    manager = FakeExtensionManager()

    wizard, echo = build_wizard(
        tmp_path,
        [TOKEN, GOOD_IDS, "3", str(ext_dir), ""],
        manager=manager,
    )
    assert wizard.run() == 0

    env_path = tmp_path / ".env"
    content = env_path.read_text(encoding="utf-8")
    assert f"TELEGRAM_BOT_TOKEN={TOKEN}" in content
    assert "ALLOWED_TELEGRAM_USER_IDS=111,222" in content
    assert f"MORNYE_LOCAL_EXTENSIONS={ext_dir}" in content
    assert not manager.fetch_calls  # no registry was contacted
    assert manager.install_from_file_calls == [str(ext_dir / "fake-ext.sflx")]
    assert "Configuration written" in echo.text()


def test_interactive_registry_flow_installs_selection(tmp_path: Path) -> None:
    manager = FakeExtensionManager(
        entries=[
            FakeRegistryEntry("tidal-web", "Tidal", "1.2.14", "download"),
            FakeRegistryEntry("qobuz-web", "Qobuz", "1.2.27", "download"),
            FakeRegistryEntry("utilities", "Utilities", "0.3.1", "integration"),
        ]
    )
    wizard, echo = build_wizard(
        tmp_path,
        [TOKEN, GOOD_IDS, "2", DEFAULT_REGISTRY_URL, "", "1,3"],
        manager=manager,
    )
    assert wizard.run() == 0

    assert manager.fetch_calls == [DEFAULT_REGISTRY_URL]
    assert [ext_id for ext_id, _ in manager.install_calls] == [
        "tidal-web",
        "utilities",
    ]
    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert f"MORNYE_REGISTRIES={DEFAULT_REGISTRY_URL}" in content
    assert "Tidal" in echo.text()  # the listing was shown


def test_interactive_registry_default_choice_uses_community_url(tmp_path: Path) -> None:
    # The default must be the unified registry: plain registry.json is
    # JavaScript-only and lacks the Python utilities metadata extension.
    assert DEFAULT_REGISTRY_URL.endswith("/registry-unified.json")
    manager = FakeExtensionManager(entries=[FakeRegistryEntry("utilities")])
    wizard, _ = build_wizard(tmp_path, [TOKEN, GOOD_IDS, "1", "", "all"], manager=manager)
    assert wizard.run() == 0

    assert manager.fetch_calls == [DEFAULT_REGISTRY_URL]
    assert manager.install_calls[0][0] == "utilities"


def test_interactive_registry_fetch_failure_still_writes_env(tmp_path: Path) -> None:
    manager = FakeExtensionManager(fetch_error=RuntimeError("no network"))
    wizard, echo = build_wizard(
        tmp_path, [TOKEN, GOOD_IDS, "1", "all", ""], manager=manager
    )
    assert wizard.run() == 0

    assert "Could not fetch" in echo.text()
    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert f"MORNYE_REGISTRIES={DEFAULT_REGISTRY_URL}" in content


def test_interactive_skip_source_writes_env_without_sources(tmp_path: Path) -> None:
    wizard, _ = build_wizard(tmp_path, [TOKEN, GOOD_IDS, "4", ""])
    assert wizard.run() == 0

    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "MORNYE_REGISTRIES=" not in content.replace("# MORNYE_REGISTRIES=", "")
    assert "MORNYE_LOCAL_EXTENSIONS=" not in content.replace(
        "# MORNYE_LOCAL_EXTENSIONS=", ""
    )
    # The commented examples are still there for the operator.
    assert "# MORNYE_REGISTRIES=" in content
    assert "# MORNYE_LOCAL_EXTENSIONS=" in content


def test_interactive_bad_token_then_good_token(tmp_path: Path) -> None:
    wizard, echo = build_wizard(
        tmp_path, ["not a token", TOKEN, GOOD_IDS, "4", ""]
    )
    assert wizard.run() == 0
    assert "does not look like a BotFather token" in echo.text()


def test_interactive_bad_ids_then_good_ids(tmp_path: Path) -> None:
    wizard, echo = build_wizard(tmp_path, [TOKEN, "abc,123", GOOD_IDS, "4", ""])
    assert wizard.run() == 0
    assert "non-numeric" in echo.text()


# ---------------------------------------------------------------------------
# proxy question (step 4/4)
# ---------------------------------------------------------------------------


def test_interactive_proxy_saved_to_env(tmp_path: Path) -> None:
    wizard, echo = build_wizard(
        tmp_path, [TOKEN, GOOD_IDS, "4", "socks5://127.0.0.1:1080"]
    )
    assert wizard.run() == 0

    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "TELEGRAM_PROXY_URL=socks5://127.0.0.1:1080" in content
    assert "never printed to logs" in echo.text()


def test_interactive_bad_proxy_reasked_then_accepted(tmp_path: Path) -> None:
    wizard, echo = build_wizard(
        tmp_path, [TOKEN, GOOD_IDS, "4", "127.0.0.1:1080", "http://p.example:3128"]
    )
    assert wizard.run() == 0
    assert "TELEGRAM_PROXY_URL must be a proxy URL" in echo.text()
    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "TELEGRAM_PROXY_URL=http://p.example:3128" in content


def test_interactive_enter_keeps_saved_proxy_and_none_clears_it(
    tmp_path: Path,
) -> None:
    existing = f"TELEGRAM_BOT_TOKEN={TOKEN}\nALLOWED_TELEGRAM_USER_IDS={GOOD_IDS}\nTELEGRAM_PROXY_URL=socks5://old:1080\n"
    # Plain Enter keeps the saved proxy.
    wizard, _ = build_wizard(
        tmp_path, ["", "", "4", ""], env_content=existing
    )
    assert wizard.run() == 0
    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "TELEGRAM_PROXY_URL=socks5://old:1080" in content

    # ... and 'none' clears it again.
    wizard, _ = build_wizard(
        tmp_path, ["", "", "4", "none"], env_content=existing
    )
    assert wizard.run() == 0
    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "TELEGRAM_PROXY_URL=socks5://old:1080" not in content.split("#   TELEGRAM_PROXY_URL")[0]


def test_interactive_existing_env_values_used_as_defaults(tmp_path: Path) -> None:
    existing = (
        f"TELEGRAM_BOT_TOKEN={TOKEN}\n"
        f"ALLOWED_TELEGRAM_USER_IDS={GOOD_IDS}\n"
        "MORNYE_LOCAL_EXTENSIONS=/old/path\n"
        "DATABASE_PATH=custom.sqlite3\n"
        "MORNYE_SERVICES=ext:tidal-web\n"
    )
    ext_dir = tmp_path / "exts"
    ext_dir.mkdir()
    make_archive(ext_dir / "x.sflx")
    wizard, _ = build_wizard(
        tmp_path,
        # token: keep saved; ids: keep saved; choice 3; folder typed for real
        ["", "", "3", str(ext_dir), ""],
        env_content=existing,
    )
    assert wizard.run() == 0

    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert f"TELEGRAM_BOT_TOKEN={TOKEN}" in content
    assert "ALLOWED_TELEGRAM_USER_IDS=111,222" in content
    # Optional operator settings survive a re-run.
    assert "DATABASE_PATH=custom.sqlite3" in content
    assert "MORNYE_SERVICES=ext:tidal-web" in content
    # The saved local path was offered as the default for the folder question.
    assert f"MORNYE_LOCAL_EXTENSIONS={ext_dir}" in content


def test_previous_env_is_backed_up(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("TELEGRAM_BOT_TOKEN=old\n", encoding="utf-8")
    write_env_file(env_path, "TELEGRAM_BOT_TOKEN=new\n")
    assert (tmp_path / ".env.bak").read_text(encoding="utf-8") == (
        "TELEGRAM_BOT_TOKEN=old\n"
    )
    assert env_path.read_text(encoding="utf-8") == "TELEGRAM_BOT_TOKEN=new\n"
    if os.name == "posix":
        assert (tmp_path / ".env.bak").stat().st_mode & 0o777 == 0o600


def test_existing_env_backup_permissions_are_restricted(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    backup_path = tmp_path / ".env.bak"
    env_path.write_text("TELEGRAM_BOT_TOKEN=old\n", encoding="utf-8")
    backup_path.write_text("stale backup\n", encoding="utf-8")
    backup_path.chmod(0o644)

    write_env_file(env_path, "TELEGRAM_BOT_TOKEN=new\n")

    if os.name == "posix":
        assert backup_path.stat().st_mode & 0o777 == 0o600
    assert backup_path.read_text(encoding="utf-8") == "TELEGRAM_BOT_TOKEN=old\n"


# ---------------------------------------------------------------------------
# selection parsing + local source resolution
# ---------------------------------------------------------------------------


def test_selection_parsing() -> None:
    entries = ["a", "b", "c"]
    assert SetupWizard._select_entries(entries, "all") == entries
    assert SetupWizard._select_entries(entries, "") == entries
    assert SetupWizard._select_entries(entries, "none") == []
    assert SetupWizard._select_entries(entries, "1,3") == ["a", "c"]
    assert SetupWizard._select_entries(entries, "2") == ["b"]
    assert SetupWizard._select_entries(entries, "0,9,banana") == []


def test_resolve_local_source_accepts_folder(tmp_path: Path) -> None:
    folder = tmp_path / "exts"
    folder.mkdir()
    make_archive(folder / "one.sflx")
    resolved, note = resolve_local_source(folder, lambda *a: None)
    assert resolved == folder and note == ""


def test_resolve_local_source_accepts_single_archive(tmp_path: Path) -> None:
    archive = make_archive(tmp_path / "one.sflx")
    resolved, note = resolve_local_source(archive, lambda *a: None)
    assert resolved == archive and note == ""


def test_resolve_local_source_understands_repo_root(tmp_path: Path) -> None:
    """A clone of an extensions repo keeps archives in extensions/."""
    repo = tmp_path / "Mornye-Extension"
    (repo / "extensions").mkdir(parents=True)
    make_archive(repo / "extensions" / "tidal-web.sflx")
    notes: list[str] = []

    resolved, note = resolve_local_source(repo, lambda *a: notes.append(str(a[0])))
    assert resolved == repo / "extensions"
    assert any("extensions/" in n for n in notes)


def test_resolve_local_source_rejects_missing_and_empty(tmp_path: Path) -> None:
    resolved, note = resolve_local_source(tmp_path / "nope", lambda *a: None)
    assert resolved is None and "does not exist" in note

    empty = tmp_path / "empty"
    empty.mkdir()
    resolved, note = resolve_local_source(empty, lambda *a: None)
    assert resolved is None and "no .sflx" in note

    not_archive = tmp_path / "photo.jpg"
    not_archive.write_bytes(b"jpg")
    resolved, note = resolve_local_source(not_archive, lambda *a: None)
    assert resolved is None and "not a .sflx" in note


def test_relative_local_source_resolves_against_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "exts"
    folder.mkdir()
    make_archive(folder / "one.sflx")
    monkeypatch.chdir(tmp_path)
    resolved, _ = resolve_local_source(Path("exts"), lambda *a: None)
    assert resolved == folder


# ---------------------------------------------------------------------------
# .env rendering
# ---------------------------------------------------------------------------


def test_render_env_contains_all_documented_keys(tmp_path: Path) -> None:
    answers = WizardAnswers(
        token=TOKEN, user_ids=(111,), registries=("https://reg.example/x.json",)
    )
    content = render_env(answers, {}, repo_root=tmp_path)
    for key in (
        "TELEGRAM_BOT_TOKEN",
        "ALLOWED_TELEGRAM_USER_IDS",
        "DATABASE_PATH",
        "DOWNLOAD_TEMP_DIR",
        "MORNYE_CONFIG_DIR",
        "MORNYE_REGISTRIES",
        "MORNYE_LOCAL_EXTENSIONS",
        "TELEGRAM_PROXY_URL",
        "TELEGRAM_CONNECT_RETRIES",
        "LOG_LEVEL",
        "MORNYE_SERVICES",
        "MORNYE_TIMEOUT_S",
        "MAX_ACTIVE_PARENT_JOBS_PER_USER",
        "MAX_QUEUED_ITEMS_GLOBAL",
        "TELEGRAM_UPLOAD_LIMIT_MB",
        "SHUTDOWN_GRACE_S",
    ):
        assert key in content
    assert "MORNYE_REGISTRIES=https://reg.example/x.json" in content


def test_render_env_never_prints_placeholder_token(tmp_path: Path) -> None:
    answers = WizardAnswers(token=TOKEN, user_ids=(111,))
    content = render_env(answers, {}, repo_root=tmp_path)
    assert "ReplaceWithYourBotFatherToken" not in content
    assert "123456789" not in content.split("TELEGRAM_BOT_TOKEN=")[1].split()[0]


# ---------------------------------------------------------------------------
# non-interactive CLI
# ---------------------------------------------------------------------------


def run_cli(argv: list[str], tmp_path: Path, manager: FakeExtensionManager) -> int:
    env_path = tmp_path / ".env"
    # Patch the default factory: the CLI path constructs its own wizard.
    original = setup_cli.SetupWizard.__init__

    def patched_init(self, *args, **kwargs):
        kwargs.setdefault("manager_factory", lambda: manager)
        kwargs.setdefault("repo_root", tmp_path)
        return original(self, *args, **kwargs)

    setup_cli.SetupWizard.__init__ = patched_init
    try:
        return setup_cli.main(argv + ["--env-path", str(env_path)])
    finally:
        setup_cli.SetupWizard.__init__ = original


def test_cli_non_interactive_writes_env(tmp_path: Path) -> None:
    ext_dir = tmp_path / "exts"
    ext_dir.mkdir()
    make_archive(ext_dir / "one.sflx")
    manager = FakeExtensionManager()

    code = run_cli(
        [
            "--token",
            TOKEN,
            "--users",
            GOOD_IDS,
            "--local",
            str(ext_dir),
            "--proxy",
            "socks5://127.0.0.1:1080",
        ],
        tmp_path,
        manager,
    )
    assert code == 0
    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert f"TELEGRAM_BOT_TOKEN={TOKEN}" in content
    assert f"MORNYE_LOCAL_EXTENSIONS={ext_dir}" in content
    assert "TELEGRAM_PROXY_URL=socks5://127.0.0.1:1080" in content
    assert manager.install_from_file_calls == [str(ext_dir / "one.sflx")]


def test_cli_rejects_bad_proxy(tmp_path: Path) -> None:
    manager = FakeExtensionManager()
    code = run_cli(
        ["--token", TOKEN, "--users", GOOD_IDS, "--proxy", "ftp://nope"],
        tmp_path,
        manager,
    )
    assert code == 2
    assert not (tmp_path / ".env").exists()


def test_cli_non_interactive_no_source_is_allowed(tmp_path: Path) -> None:
    manager = FakeExtensionManager()
    code = run_cli(["--token", TOKEN, "--users", "111"], tmp_path, manager)
    assert code == 0
    content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "MORNYE_REGISTRIES=" not in content.replace("# MORNYE_REGISTRIES=", "")


def test_cli_rejects_bad_token_and_ids(tmp_path: Path) -> None:
    manager = FakeExtensionManager()
    assert run_cli(["--token", "junk", "--users", GOOD_IDS], tmp_path, manager) == 2
    assert run_cli(["--token", TOKEN, "--users", "abc"], tmp_path, manager) == 2
    assert not (tmp_path / ".env").exists()


def test_cli_rejects_http_registry_url(tmp_path: Path) -> None:
    manager = FakeExtensionManager()
    code = run_cli(
        ["--token", TOKEN, "--users", GOOD_IDS, "--registry", "http://insecure.json"],
        tmp_path,
        manager,
    )
    assert code == 2
    assert not (tmp_path / ".env").exists()


def test_cli_rejects_missing_local_path(tmp_path: Path) -> None:
    manager = FakeExtensionManager()
    code = run_cli(
        ["--token", TOKEN, "--users", GOOD_IDS, "--local", str(tmp_path / "nope")],
        tmp_path,
        manager,
    )
    assert code == 2


def test_cli_no_install_flag_skips_installs(tmp_path: Path) -> None:
    ext_dir = tmp_path / "exts"
    ext_dir.mkdir()
    make_archive(ext_dir / "one.sflx")
    manager = FakeExtensionManager()
    code = run_cli(
        ["--token", TOKEN, "--users", GOOD_IDS, "--local", str(ext_dir), "--no-install"],
        tmp_path,
        manager,
    )
    assert code == 0
    assert manager.install_from_file_calls == []


def test_parse_allowed_ids_shared_with_config() -> None:
    from bot.config import parse_allowed_ids

    assert parse_allowed_ids(" 111 ,222 ") == (111, 222)
    with pytest.raises(ConfigurationError):
        parse_allowed_ids("111;222")
