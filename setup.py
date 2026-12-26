#!/usr/bin/env python3
"""Interactive first-run setup wizard for the Mornye Telegram bot.

Asks for the things every operator must supply (the BotFather token, the
numeric Telegram user IDs, the Mornye extension source, and optionally a
proxy for reaching Telegram), then writes a ready-to-use ``.env`` next to
this script.  Mornye ships with no providers, so without extensions every
link fails - the wizard is the easy way to point the bot at:

  * an extension registry URL (the community Mornye-Extension registry by
    default, or any registry.json URL you trust), or
  * a local folder of extension archives (``.sflx`` / ``.mornye-ext`` /
    ``.zip``), e.g. your own clone of an extensions repository - installed
    completely offline.

Run it with ``python setup.py`` (or ``python3 setup.py``).  Everything it
does can also be done by hand: see README.md.

Non-interactive use (CI, scripts):

    python setup.py --token 123:Abc --users 111,222 \
        --registry https://example.com/registry.json --no-install

The wizard never sends anything to Telegram and never writes credentials
anywhere except ``.env`` (mode 0600 on POSIX).  The token is never printed
back after entry.
"""

from __future__ import annotations

import argparse
import os
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:  # let `import bot.config` work from anywhere
    sys.path.insert(0, str(REPO_ROOT))

from bot.config import (
    EXTENSION_ARCHIVE_SUFFIXES,
    ConfigurationError,
    parse_allowed_ids,
    parse_telegram_proxy,
    validate_bot_token,
)

#: The community extension registry referenced by Mornye's own docs.  Purely a
#: default suggestion: replace it with any registry URL you trust.  The
#: *unified* registry is required for Mornye-Python: the plain registry.json
#: is JavaScript-only and lacks the Python `utilities` metadata extension,
#: without which link resolution fails on a fresh install.
DEFAULT_REGISTRY_URL = (
    "https://raw.githubusercontent.com/mornyeapp/Mornye-Extension/main/registry-unified.json"
)

ENV_HEADER = """\
# ---------------------------------------------------------------------------
# Mornye Telegram Bot - configuration written by setup.py
# Keep this file private (.gitignore already excludes it).
# ---------------------------------------------------------------------------
"""

NEXT_STEPS = """\
Next steps:

    pip install -r requirements.txt   # if not done yet
    python -m bot                     # start the bot (Ctrl-C stops it)

If Telegram is blocked or flaky from your network, the wizard's step 4 can
set TELEGRAM_PROXY_URL for you (or edit .env by hand).  Run `python setup.py`
again any time to change any setting."""


# ---------------------------------------------------------------------------
# answers + .env rendering (pure functions, unit-tested)
# ---------------------------------------------------------------------------


@dataclass
class WizardAnswers:
    """Everything the wizard collected."""

    token: str = ""
    user_ids: tuple[int, ...] = ()
    registries: tuple[str, ...] = ()
    local_extensions: tuple[Path, ...] = ()
    proxy_url: str = ""
    install_now: bool = True


def _read_env_file(path: Path) -> dict[str, str]:
    """Minimal KEY=VALUE reader (no interpolation, comments skipped)."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        value = value.strip().strip('"').strip("'")
        if key.strip():
            values[key.strip()] = value
    return values


def render_env(
    answers: WizardAnswers, existing: dict[str, str], *, repo_root: Path
) -> str:
    """Render the .env file content from wizard answers + previous values."""
    previous = existing.get

    def keep(key: str, default: str) -> str:
        return previous(key, "") or default

    lines = [ENV_HEADER]

    lines.append("# REQUIRED. Bot token issued by @BotFather.")
    lines.append(f"TELEGRAM_BOT_TOKEN={answers.token}")
    lines.append("")
    lines.append(
        "# REQUIRED. Comma-separated numeric Telegram user IDs allowed to use\n"
        "# the bot. For a private bot just put YOUR OWN ID once - it is\n"
        "# automatically the owner/admin. You never list yourself twice; add\n"
        "# more IDs only to let other people use this bot."
    )
    lines.append(f"ALLOWED_TELEGRAM_USER_IDS={','.join(str(i) for i in answers.user_ids)}")
    lines.append("")
    lines.append("# SQLite database location.")
    lines.append(f"DATABASE_PATH={keep('DATABASE_PATH', 'data/bot.sqlite3')}")
    lines.append("")
    lines.append("# Temporary directory for in-flight downloads (deleted after delivery).")
    lines.append(f"DOWNLOAD_TEMP_DIR={keep('DOWNLOAD_TEMP_DIR', 'data/tmp')}")
    lines.append("")
    lines.append(
        "# Directory where the Mornye library keeps its own state and extensions."
    )
    lines.append(f"MORNYE_CONFIG_DIR={keep('MORNYE_CONFIG_DIR', 'data/mornye')}")
    lines.append("")

    if answers.registries:
        lines.append(
            "# Extension registry URL(s). With these set, Mornye installs/updates\n"
            "# download-provider extensions from them when the bot starts a job\n"
            "# (documented mornye behavior - `registries=[...]`, sync on start)."
        )
        lines.append(f"MORNYE_REGISTRIES={','.join(answers.registries)}")
    else:
        lines.append(
            "# Optional: extension registry URL(s) (comma-separated, https://).\n"
            "# Mornye installs/updates download-provider extensions from them at\n"
            "# startup when set. Example:\n"
            f"# MORNYE_REGISTRIES={DEFAULT_REGISTRY_URL}"
        )
    lines.append("")

    if answers.local_extensions:
        lines.append(
            "# Local extension archives (folder(s) or file(s)). Installed offline\n"
            "# at every bot startup - point this at your clone of an extensions\n"
            "# repository to use it without any registry network access."
        )
        lines.append(
            "MORNYE_LOCAL_EXTENSIONS="
            + ",".join(str(p) for p in answers.local_extensions)
        )
    else:
        lines.append(
            "# Optional: local extension folder(s)/file(s) with .sflx / .mornye-ext\n"
            "# / .zip archives, installed offline at startup. Example:\n"
            "# MORNYE_LOCAL_EXTENSIONS=./Mornye-Extension/extensions"
        )
    lines.append("")

    lines.append(
        "# Optional proxy for reaching api.telegram.org. Leave empty for a\n"
        "# direct connection. Needed only where Telegram is blocked or\n"
        "# degraded by the network (a common cause of 'Bad Gateway' at\n"
        "# startup). Examples:\n"
        "#   TELEGRAM_PROXY_URL=socks5://127.0.0.1:1080\n"
        "#   TELEGRAM_PROXY_URL=http://user:pass@10.0.0.1:8080"
    )
    lines.append(f"TELEGRAM_PROXY_URL={answers.proxy_url}")
    lines.append(
        "# Attempts to reach Telegram at startup before giving up\n"
        "# (exponential backoff between them; default 5)."
    )
    lines.append(f"TELEGRAM_CONNECT_RETRIES={keep('TELEGRAM_CONNECT_RETRIES', '5')}")
    lines.append("")
    lines.append("# Standard Python logging level.")
    lines.append(f"LOG_LEVEL={keep('LOG_LEVEL', 'INFO')}")
    lines.append("")
    lines.append("# Optional: comma-separated Mornye service ids (e.g. ext:tidal-web).")
    lines.append(f"MORNYE_SERVICES={previous('MORNYE_SERVICES', '')}")
    lines.append("")
    lines.append("# Optional: per-request timeout (seconds) handed to Mornye.")
    lines.append(f"MORNYE_TIMEOUT_S={previous('MORNYE_TIMEOUT_S', '')}")
    lines.append("")
    lines.append("# Per-user limit: max queued/running requests per user.")
    lines.append(
        f"MAX_ACTIVE_PARENT_JOBS_PER_USER={keep('MAX_ACTIVE_PARENT_JOBS_PER_USER', '5')}"
    )
    lines.append("# Global limit: max queued item jobs across all users.")
    lines.append(
        f"MAX_QUEUED_ITEMS_GLOBAL={keep('MAX_QUEUED_ITEMS_GLOBAL', '100')}"
    )
    lines.append("# Telegram bot upload ceiling in MB (files above fail with a message).")
    lines.append(
        f"TELEGRAM_UPLOAD_LIMIT_MB={keep('TELEGRAM_UPLOAD_LIMIT_MB', '50')}"
    )
    lines.append("# Seconds to wait for the active download on shutdown.")
    lines.append(f"SHUTDOWN_GRACE_S={keep('SHUTDOWN_GRACE_S', '20')}")
    lines.append("")
    return "\n".join(lines)


def write_env_file(path: Path, content: str) -> Path:
    """Write .env (backing up any previous one to .env.bak); returns path."""
    if path.exists():
        backup = path.with_name(path.name + ".bak")
        previous = path.read_text(encoding="utf-8")
        if os.name == "posix":
            if backup.exists():
                backup.chmod(stat.S_IRUSR | stat.S_IWUSR)
            fd = os.open(
                backup,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                stat.S_IRUSR | stat.S_IWUSR,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as backup_file:
                backup_file.write(previous)
        else:
            backup.write_text(previous, encoding="utf-8")
    path.write_text(content, encoding="utf-8")
    if os.name == "posix":
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 0600 - contains the token
    return path


# ---------------------------------------------------------------------------
# the wizard
# ---------------------------------------------------------------------------


class SetupWizard:
    """Ask questions, install extensions, write ``.env``.

    ``prompt``/``echo`` are injectable for tests (defaults: ``input``/``print``).
    ``manager_factory`` builds the mornye ExtensionManager used for installs;
    the default one points Mornye's state at ``<repo_root>/MORNYE_CONFIG_DIR``
    so the wizard installs exactly what the bot will later use.
    """

    def __init__(
        self,
        *,
        prompt: Callable[[str], str] = input,
        echo: Callable[..., None] = print,
        env_path: Path | None = None,
        repo_root: Path = REPO_ROOT,
        manager_factory: Callable[[], object] | None = None,
    ) -> None:
        self._prompt = prompt
        self._echo = echo
        self._repo_root = Path(repo_root)
        self._env_path = Path(env_path) if env_path else self._repo_root / ".env"
        self._existing = _read_env_file(self._env_path)
        self._manager_factory = manager_factory or self._build_manager_factory()

    # -- manager construction ---------------------------------------------

    def _build_manager_factory(self) -> Callable[[], object]:
        mornye_dir = Path(
            self._existing.get("MORNYE_CONFIG_DIR", "") or "data/mornye"
        ).expanduser()
        if not mornye_dir.is_absolute():
            mornye_dir = self._repo_root / mornye_dir

        def factory() -> object:
            # Must happen before the first mornye import anywhere in the
            # process (same contract the bot's adapter follows).
            os.environ["MORNYE_DATA_DIR"] = str(mornye_dir)
            os.environ.setdefault("MORNYE_CACHE_DIR", str(mornye_dir / ".cache"))
            from mornye.extensions.manager import ExtensionManager

            return ExtensionManager(auto_install_downloads=False)

        return factory

    def _get_manager(self) -> object | None:
        try:
            return self._manager_factory()
        except Exception as exc:
            self._echo(
                f"[!] The 'mornye' package could not be loaded, so extensions "
                f"cannot be installed here: {type(exc).__name__}: {exc}"
            )
            self._echo(
                "    Install the pinned requirements first "
                "(pip install -r requirements.txt), then re-run setup.py."
            )
            return None

    # -- interactive questions ----------------------------------------------

    def _ask(self, question: str, default: str = "") -> str:
        suffix = f" [{default}]" if default else ""
        answer = self._prompt(f"{question}{suffix}: ").strip()
        return answer or default

    def _ask_token(self) -> str:
        saved = self._existing.get("TELEGRAM_BOT_TOKEN", "")
        while True:
            if saved:
                raw = self._ask(
                    "1/4 BotFather token (Enter keeps the previously saved one)",
                    default="keep",
                )
                if raw == "keep":
                    raw = saved
            else:
                raw = self._prompt("1/4 BotFather token (from @BotFather): ").strip()
            problem = validate_bot_token(raw)
            if problem is None:
                return raw
            self._echo(f"[!] {problem}  Try again (Ctrl-C to quit).")

    def _ask_ids(self) -> tuple[int, ...]:
        saved = self._existing.get("ALLOWED_TELEGRAM_USER_IDS", "")
        while True:
            if saved:
                raw = self._ask(
                    "2/4 Who may use the bot? Telegram user IDs, comma-separated "
                    "(Enter keeps the saved list)",
                    default=saved,
                )
            else:
                raw = self._prompt(
                    "2/4 Who may use the bot? Telegram user IDs, comma-separated.\n"
                    "    For a private bot enter YOUR OWN ID once - it becomes\n"
                    "    the owner automatically; you never list yourself twice.\n"
                    "    Add other IDs only to allow other people.\n"
                    "    (@userinfobot replies with your numeric ID): "
                ).strip()
            try:
                return parse_allowed_ids(raw)
            except ConfigurationError as exc:
                self._echo(f"[!] {exc}  Try again (Ctrl-C to quit).")

    def _ask_source(self) -> tuple[tuple[str, ...], tuple[Path, ...]]:
        saved_registries = self._existing.get("MORNYE_REGISTRIES", "")
        saved_local = self._existing.get("MORNYE_LOCAL_EXTENSIONS", "")
        self._echo("")
        self._echo(
            "3/4 Mornye ships with no music providers - extensions must come from"
        )
        self._echo("a source YOU choose. How should this bot get them?")
        self._echo("  1) Community extension registry (downloads over HTTPS)")
        self._echo("     " + DEFAULT_REGISTRY_URL)
        self._echo("  2) Another registry.json URL you trust")
        self._echo("  3) A local folder of extension files (.sflx), e.g. your own")
        self._echo("     clone of the Mornye-Extension repository (fully offline)")
        self._echo("  4) Skip for now (links will fail until extensions are installed)")
        if saved_registries or saved_local:
            self._echo("     (previously configured source is offered as default)")
        while True:
            default = "1"
            choice = self._ask("Choice", default=default)
            if choice in ("1", ""):
                url = saved_registries or DEFAULT_REGISTRY_URL
                return (url,), ()
            if choice == "2":
                url = self._ask(
                    "Registry.json URL (must start with https://)",
                    default=saved_registries,
                )
                if url.lower().startswith("https://"):
                    return (url,), ()
                self._echo("[!] Mornye only accepts https:// registry URLs. Try again.")
            if choice == "3":
                raw = self._ask(
                    "Folder (or single .sflx/.zip file) with extension archives",
                    default=saved_local,
                )
                folder, note = resolve_local_source(Path(raw), self._echo)
                if folder is not None:
                    return (), (folder,)
                self._echo(f"[!] {note} Try again (Ctrl-C to quit).")
            if choice in ("4", "skip", "none"):
                return (), ()
            self._echo("[!] Enter 1, 2, 3 or 4.")

    def _ask_proxy(self) -> str:
        """Step 4/4: optional proxy for reaching Telegram (empty = direct)."""
        self._echo("")
        self._echo(
            "4/4 Optional: proxy for reaching Telegram. Only needed where "
            "api.telegram.org"
        )
        self._echo(
            "    is blocked or degraded by the network (the bot would keep "
            "failing at"
        )
        self._echo(
            "    startup with 'Bad Gateway'). Leave empty to connect "
            "directly. Examples:"
        )
        self._echo("      socks5://127.0.0.1:1080        (local SOCKS5 proxy)")
        self._echo("      http://user:pass@10.0.0.1:8080 (HTTP proxy)")
        saved = self._existing.get("TELEGRAM_PROXY_URL", "")
        while True:
            raw = self._prompt(
                "4/4 Proxy URL (Enter "
                + ("keeps the saved one" if saved else "= direct connection")
                + "; 'none' clears it): "
            ).strip()
            if raw.lower() in ("none", "direct", "off"):
                return ""
            if not raw and saved:
                return saved
            try:
                value = parse_telegram_proxy(raw)
            except ConfigurationError as exc:
                self._echo(f"[!] {exc}  Try again (Ctrl-C to quit).")
                continue
            if value is not None:
                self._echo(
                    "[i] Saved. The bot will reach Telegram through this proxy "
                    "(it is never printed to logs)."
                )
            return value or ""

    # -- extension installation ---------------------------------------------

    def _install_from_registries(self, urls: tuple[str, ...]) -> None:
        manager = self._get_manager()
        if manager is None:
            return
        for url in urls:
            try:
                entries = manager.fetch_registry(url)
            except Exception as exc:
                self._echo(
                    f"[!] Could not fetch {url}: {type(exc).__name__}: {exc}\n"
                    "    The URL is still saved to .env - the bot will retry "
                    "at startup. You can also re-run setup.py later."
                )
                continue
            if not entries:
                self._echo(f"[i] The registry at {url} lists no extensions.")
                continue
            self._echo(f"[i] {len(entries)} extension(s) available in that registry:")
            for index, entry in enumerate(entries, start=1):
                name = getattr(entry, "display_name", None) or getattr(entry, "id", "?")
                version = getattr(entry, "version", "")
                category = getattr(entry, "category", "")
                line = f"    {index:>2}) {name}"
                if version:
                    line += f"  v{version}"
                if category:
                    line += f"  [{category}]"
                self._echo(line)
            selection = self._ask(
                "Install which (comma numbers, 'all', 'none')", default="all"
            ).lower()
            chosen = self._select_entries(entries, selection)
            for entry in chosen:
                ext_id = getattr(entry, "id", "")
                try:
                    manager.install(ext_id, registry_url=url)
                    self._echo(f"[+] installed extension '{ext_id}'")
                except Exception as exc:
                    self._echo(f"[!] installing '{ext_id}' failed: {exc}")

    @staticmethod
    def _select_entries(entries: list, selection: str) -> list:
        """Turn the '1,3' / 'all' / 'none' answer into chosen entries."""
        selection = (selection or "all").strip()
        if selection in ("all", "*", ""):
            return list(entries)
        if selection in ("none", "skip", "0"):
            return []
        chosen: list = []
        for part in selection.split(","):
            part = part.strip()
            if not part.isdigit():
                continue
            index = int(part) - 1
            if 0 <= index < len(entries) and entries[index] not in chosen:
                chosen.append(entries[index])
        return chosen

    def _install_local(self, paths: tuple[Path, ...]) -> None:
        manager = self._get_manager()
        if manager is None:
            return
        archives: list[Path] = []
        for path in paths:
            if path.is_file():
                archives.append(path)
            else:
                archives.extend(
                    p
                    for p in sorted(path.iterdir(), key=lambda p: p.name.lower())
                    if p.is_file()
                    and p.suffix.lower() in EXTENSION_ARCHIVE_SUFFIXES
                )
        self._echo(f"[i] {len(archives)} extension archive(s) found locally.")
        for archive in archives:
            try:
                manager.install_from_file(archive)
                self._echo(f"[+] installed extension archive {archive.name}")
            except Exception as exc:
                self._echo(
                    f"[!] installing {archive.name} failed: "
                    f"{type(exc).__name__}: {exc}"
                )

    # -- entry -------------------------------------------------------------

    def run(
        self,
        *,
        source: tuple[tuple[str, ...], tuple[Path, ...]] | None = None,
        proxy: str | None = None,
    ) -> int:
        """Run the interactive flow.  ``source`` (from CLI flags) skips 3/4;
        ``proxy`` (from --proxy) skips 4/4."""
        try:
            token = self._ask_token()
            ids = self._ask_ids()
            if source is None:
                registries, local = self._ask_source()
            else:
                registries, local = source
            if proxy is None:
                proxy_url = self._ask_proxy()
            else:
                proxy_url = parse_telegram_proxy(proxy) or ""
        except (KeyboardInterrupt, EOFError):
            self._echo("\n[i] Cancelled - nothing was written.")
            return 1

        answers = WizardAnswers(
            token=token,
            user_ids=ids,
            registries=registries,
            local_extensions=local,
            proxy_url=proxy_url,
        )
        self._apply(answers)
        return 0

    def _apply(self, answers: WizardAnswers) -> Path:
        """Install chosen extensions and write the .env file."""
        if answers.install_now and (answers.registries or answers.local_extensions):
            if answers.registries:
                self._install_from_registries(answers.registries)
            if answers.local_extensions:
                self._install_local(answers.local_extensions)
            installed = self._count_installed()
            if installed is not None:
                self._echo(
                    f"[i] {installed} extension(s) now installed in the bot's "
                    "Mornye state directory."
                )
        content = render_env(answers, self._existing, repo_root=self._repo_root)
        path = write_env_file(self._env_path, content)
        self._echo(f"[+] Configuration written to {path}")
        if self._env_path.exists():
            self._echo("    (a previous .env, if any, was backed up to .env.bak)")
        self._echo("")
        self._echo(NEXT_STEPS)
        return path

    def _count_installed(self) -> int | None:
        manager = self._get_manager()
        if manager is None:
            return None
        try:
            return len(manager.list_installed())
        except Exception:  # pragma: no cover - defensive
            return None


def resolve_local_source(
    raw: Path, echo: Callable[..., None]
) -> tuple[Path | None, str]:
    """Validate a local extension source; understand repo clones.

    Accepts a folder of archives, a single archive file, or the ROOT of a
    cloned extensions repository (which keeps its archives in ``extensions/``).
    Returns ``(path, "")`` on success or ``(None, reason)`` on failure.
    """
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    if path.is_file():
        if path.suffix.lower() in EXTENSION_ARCHIVE_SUFFIXES:
            return path, ""
        return None, f"{path.name} is not a .sflx/.mornye-ext/.zip archive."

    def archives_in(folder: Path) -> list[Path]:
        if not folder.is_dir():
            return []
        return [
            p
            for p in folder.iterdir()
            if p.is_file() and p.suffix.lower() in EXTENSION_ARCHIVE_SUFFIXES
        ]

    if not path.is_dir():
        return None, f"'{raw}' does not exist."

    found = archives_in(path)
    if not found:
        nested = path / "extensions"
        inner = archives_in(nested)
        if inner:
            echo(
                f"[i] {path} itself has no archives - using its "
                f"'extensions/' subfolder ({len(inner)} archive(s))."
            )
            return nested, ""
        return (
            None,
            f"'{path}' contains no .sflx/.mornye-ext/.zip archives "
            "(and no usable 'extensions/' subfolder).",
        )
    return path, ""


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="setup.py",
        description=(
            "Interactive setup for the Mornye Telegram bot: bot token, "
            "allowed user IDs and the Mornye extension source (registry URL "
            "or local extensions folder)."
        ),
    )
    parser.add_argument("--token", help="BotFather token (skips the question)")
    parser.add_argument(
        "--users",
        help="comma-separated allowed Telegram user IDs (skips the question)",
    )
    parser.add_argument(
        "--registry",
        help=(
            "extension registry.json URL (https://); the default suggestion is "
            "the community Mornye-Extension registry"
        ),
    )
    parser.add_argument(
        "--local",
        help=(
            "local extension source: folder with .sflx/.mornye-ext/.zip "
            "archives or a single archive file (cloned extensions repos work)"
        ),
    )
    parser.add_argument(
        "--proxy",
        help=(
            "proxy URL for reaching Telegram (http/https/socks4/socks5/socks5h; "
            "empty = direct connection) - useful where api.telegram.org is "
            "blocked or degraded"
        ),
    )
    parser.add_argument(
        "--no-install",
        action="store_true",
        help="write .env without installing extensions now",
    )
    parser.add_argument(
        "--env-path",
        default=None,
        help="where to write .env (default: next to setup.py)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    env_path = Path(args.env_path).expanduser() if args.env_path else None
    wizard = SetupWizard(env_path=env_path)

    # Fully non-interactive: both required values came from the flags; the
    # extension source flags are optional (none = "skip for now").
    if args.token and args.users:
        problem = validate_bot_token(args.token)
        if problem:
            print(f"Invalid --token: {problem}")
            return 2
        try:
            ids = parse_allowed_ids(args.users)
        except ConfigurationError as exc:
            print(f"Invalid --users: {exc}")
            return 2
        registries: tuple[str, ...] = ()
        if args.registry:
            url = args.registry.strip()
            if not url.lower().startswith("https://"):
                print("Invalid --registry: must be an https:// URL (Mornye rule).")
                return 2
            registries = (url,)
        local: tuple[Path, ...] = ()
        if args.local:
            folder, note = resolve_local_source(Path(args.local), print)
            if folder is None:
                print(f"Invalid --local: {note}")
                return 2
            local = (folder,)
        proxy_url = ""
        if args.proxy:
            try:
                proxy_url = parse_telegram_proxy(args.proxy) or ""
            except ConfigurationError as exc:
                print(f"Invalid --proxy: {exc}")
                return 2
        answers = WizardAnswers(
            token=args.token.strip(),
            user_ids=ids,
            registries=registries,
            local_extensions=local,
            proxy_url=proxy_url,
            install_now=not args.no_install,
        )
        try:
            wizard._apply(answers)
        except (KeyboardInterrupt, EOFError):  # pragma: no cover - scripted use
            print("\nCancelled - nothing was written.")
            return 1
        return 0

    # Interactive mode; provided flags act as pre-filled answers.
    if args.token:
        wizard._existing["TELEGRAM_BOT_TOKEN"] = args.token.strip()
    if args.users:
        wizard._existing["ALLOWED_TELEGRAM_USER_IDS"] = args.users.strip()
    source: tuple[tuple[str, ...], tuple[Path, ...]] | None = None
    if args.registry or args.local:
        registries = ()
        local: tuple[Path, ...] = ()
        if args.registry:
            url = args.registry.strip()
            if not url.lower().startswith("https://"):
                print("Invalid --registry: must be an https:// URL (Mornye rule).")
                return 2
            registries = (url,)
        if args.local:
            folder, note = resolve_local_source(Path(args.local), print)
            if folder is None:
                print(f"Invalid --local: {note}")
                return 2
            local = (folder,)
        source = (registries, local)

    proxy: str | None = None
    if args.proxy is not None:
        try:
            proxy = parse_telegram_proxy(args.proxy) or ""
        except ConfigurationError as exc:
            print(f"Invalid --proxy: {exc}")
            return 2

    return wizard.run(source=source, proxy=proxy)


if __name__ == "__main__":
    sys.exit(main())
