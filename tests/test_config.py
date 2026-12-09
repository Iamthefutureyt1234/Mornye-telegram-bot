"""Startup configuration validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from bot.config import ConfigurationError, load_config
from tests.conftest import make_env

TOKEN = "54321:TEST_TOKEN_abcdefghijklmnop"


def test_valid_configuration(tmp_path: Path) -> None:
    cfg = load_config(make_env(tmp_path))
    assert cfg.telegram_bot_token == TOKEN
    assert cfg.allowed_telegram_user_ids == (100, 200)
    assert cfg.owner_id == 100
    assert cfg.database_path == tmp_path / "bot.sqlite3"
    assert cfg.download_temp_dir == tmp_path / "tmp"
    assert cfg.mornye_config_dir == tmp_path / "mornye"
    assert cfg.log_level == "INFO"
    assert cfg.upload_limit_bytes == 50 * 1024 * 1024


def test_defaults_apply_when_optional_keys_missing() -> None:
    cfg = load_config(
        {"TELEGRAM_BOT_TOKEN": TOKEN, "ALLOWED_TELEGRAM_USER_IDS": "123"}
    )
    assert cfg.allowed_telegram_user_ids == (123,)
    assert cfg.owner_id == 123
    assert cfg.database_path == Path("data/bot.sqlite3")
    assert cfg.download_temp_dir == Path("data/tmp")
    assert cfg.mornye_config_dir == Path("data/mornye")
    assert cfg.log_level == "INFO"
    assert cfg.max_active_parent_jobs_per_user == 5
    assert cfg.max_queued_items_global == 100
    assert cfg.telegram_upload_limit_mb == 50
    assert cfg.shutdown_grace_s == 20.0
    assert cfg.mornye_services == ()
    assert cfg.mornye_timeout_s is None


def test_missing_token_fails_fast() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_config({"ALLOWED_TELEGRAM_USER_IDS": "1"})
    assert "TELEGRAM_BOT_TOKEN" in str(excinfo.value)


def test_bad_token_shape_rejected() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_config(
            {"TELEGRAM_BOT_TOKEN": "not a token", "ALLOWED_TELEGRAM_USER_IDS": "1"}
        )
    assert "BotFather" in str(excinfo.value)


def test_empty_allowlist_rejected() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_config({"TELEGRAM_BOT_TOKEN": TOKEN, "ALLOWED_TELEGRAM_USER_IDS": ""})
    assert "ALLOWED_TELEGRAM_USER_IDS" in str(excinfo.value)


@pytest.mark.parametrize("raw", ["abc,123", "12,,34", "0", "-5,12", "12.5"])
def test_malformed_allowlist_rejected(raw: str) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_config({"TELEGRAM_BOT_TOKEN": TOKEN, "ALLOWED_TELEGRAM_USER_IDS": raw})
    assert "ALLOWED_TELEGRAM_USER_IDS" in str(excinfo.value)


def test_all_errors_reported_together() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_config({})
    message = str(excinfo.value)
    assert "TELEGRAM_BOT_TOKEN" in message
    assert "ALLOWED_TELEGRAM_USER_IDS" in message


def test_invalid_log_level_rejected() -> None:
    with pytest.raises(ConfigurationError):
        load_config(
            {
                "TELEGRAM_BOT_TOKEN": TOKEN,
                "ALLOWED_TELEGRAM_USER_IDS": "1",
                "LOG_LEVEL": "LOUD",
            }
        )


@pytest.mark.parametrize(
    "key, value",
    [
        ("MAX_ACTIVE_PARENT_JOBS_PER_USER", "abc"),
        ("MAX_QUEUED_ITEMS_GLOBAL", "0"),
        ("TELEGRAM_UPLOAD_LIMIT_MB", "-3"),
        ("MORNYE_TIMEOUT_S", "soon"),
        ("SHUTDOWN_GRACE_S", "later"),
    ],
)
def test_invalid_numeric_settings_rejected(key: str, value: str) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_config(
            {
                "TELEGRAM_BOT_TOKEN": TOKEN,
                "ALLOWED_TELEGRAM_USER_IDS": "1",
                key: value,
            }
        )
    assert key in str(excinfo.value)


def test_services_and_timeout_parsed(tmp_path: Path) -> None:
    cfg = load_config(
        make_env(
            tmp_path,
            MORNYE_SERVICES="ext:tidal-web, ext:qobuz-web",
            MORNYE_TIMEOUT_S="60",
            LOG_LEVEL="debug",
        )
    )
    assert cfg.mornye_services == ("ext:tidal-web", "ext:qobuz-web")
    assert cfg.mornye_timeout_s == 60
    assert cfg.log_level == "DEBUG"


def test_new_sources_default_to_empty(tmp_path: Path) -> None:
    cfg = load_config(make_env(tmp_path))
    assert cfg.mornye_registries == ()
    assert cfg.mornye_local_extensions == ()


def test_registries_parsed_deduplicated(tmp_path: Path) -> None:
    url = "https://raw.githubusercontent.com/mornyeapp/Mornye-Extension/main/registry.json"
    cfg = load_config(
        make_env(tmp_path, MORNYE_REGISTRIES=f"{url}, {url},https://other.example/r.json")
    )
    assert cfg.mornye_registries == (url, "https://other.example/r.json")


@pytest.mark.parametrize("raw", ["http://plain.example/r.json", "ftp://x.example/r.json"])
def test_non_https_registry_rejected(tmp_path: Path, raw: str) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_config(make_env(tmp_path, MORNYE_REGISTRIES=raw))
    assert "https" in str(excinfo.value)


def test_local_extensions_parsed(tmp_path: Path) -> None:
    folder = tmp_path / "exts"
    folder.mkdir()
    archive = folder / "one.sflx"
    archive.write_bytes(b"zip")
    cfg = load_config(make_env(tmp_path, MORNYE_LOCAL_EXTENSIONS=f"{folder},{archive}"))
    assert cfg.mornye_local_extensions == (folder, archive)


def test_missing_local_extension_path_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_config(
            make_env(
                tmp_path, MORNYE_LOCAL_EXTENSIONS=str(tmp_path / "does-not-exist")
            )
        )
    assert "does not exist" in str(excinfo.value)


def test_access_predicates() -> None:
    cfg = load_config({"TELEGRAM_BOT_TOKEN": TOKEN, "ALLOWED_TELEGRAM_USER_IDS": "10,20"})
    assert cfg.is_allowed(10)
    assert cfg.is_allowed(20)
    assert not cfg.is_allowed(30)
    assert not cfg.is_allowed(None)
    assert cfg.is_owner(10)
    assert not cfg.is_owner(20)


# ---------------------------------------------------------------------------
# Telegram proxy / connect retries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "socks5://127.0.0.1:1080",
        "socks5h://proxy.internal:1080",
        "socks4://10.0.0.2:5678",
        "http://10.0.0.1:8080",
        "https://proxy.example.org:3128",
        "http://user:secret@10.0.0.1:8080",
        "  socks5://127.0.0.1:1080  ",
    ],
)
def test_valid_proxy_urls_accepted(raw: str) -> None:
    from bot.config import parse_telegram_proxy

    assert parse_telegram_proxy(raw) == raw.strip()


@pytest.mark.parametrize("raw", ["", "   ", None])
def test_empty_proxy_means_direct_connection(raw: str) -> None:
    from bot.config import parse_telegram_proxy

    assert parse_telegram_proxy(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "127.0.0.1:1080",
        "ftp://proxy.example:1080",
        "socks5://",
        "localhost",
    ],
)
def test_malformed_proxy_rejected(raw: str) -> None:
    from bot.config import parse_telegram_proxy

    with pytest.raises(ConfigurationError) as excinfo:
        parse_telegram_proxy(raw)
    assert "TELEGRAM_PROXY_URL" in str(excinfo.value)


def test_proxy_and_retries_defaults(tmp_path: Path) -> None:
    cfg = load_config(make_env(tmp_path))
    assert cfg.telegram_proxy_url is None
    assert cfg.telegram_connect_retries == 5


def test_proxy_and_retries_parsed(tmp_path: Path) -> None:
    cfg = load_config(
        make_env(
            tmp_path,
            TELEGRAM_PROXY_URL="socks5://127.0.0.1:1080",
            TELEGRAM_CONNECT_RETRIES="9",
        )
    )
    assert cfg.telegram_proxy_url == "socks5://127.0.0.1:1080"
    assert cfg.telegram_connect_retries == 9


@pytest.mark.parametrize(
    "key, value",
    [
        ("TELEGRAM_PROXY_URL", "ftp://nope"),
        ("TELEGRAM_PROXY_URL", "127.0.0.1:1080"),
        ("TELEGRAM_CONNECT_RETRIES", "0"),
        ("TELEGRAM_CONNECT_RETRIES", "soon"),
    ],
)
def test_invalid_proxy_settings_rejected(tmp_path: Path, key: str, value: str) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_config(make_env(tmp_path, **{key: value}))
    assert key in str(excinfo.value)
