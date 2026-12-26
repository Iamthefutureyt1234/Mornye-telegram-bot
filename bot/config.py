"""Environment configuration with fail-fast validation.

All runtime settings come from environment variables. When the bot is started
with :func:`bot.main.run`, a ``.env`` file next to the project (written by
``setup.py`` or by hand) is loaded first with ``python-dotenv``; variables
already present in the real environment always win, so a container can still
override anything. Missing or malformed required configuration raises
:class:`ConfigurationError` with an operator-facing message before the bot
starts polling.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

_VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
_TOKEN_SHAPE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{15,}$")
#: Proxy schemes aiogram's AiohttpSession accepts (via the aiohttp-socks
#: connector, which the requirements pin).
_PROXY_SCHEMES = ("http://", "https://", "socks4://", "socks5://", "socks5h://")
_INT_KEYS_WITH_DEFAULTS = {
    "MAX_ACTIVE_PARENT_JOBS_PER_USER": 5,
    "MAX_QUEUED_ITEMS_GLOBAL": 100,
    "TELEGRAM_UPLOAD_LIMIT_MB": 50,
    "TELEGRAM_CONNECT_RETRIES": 5,
}
#: Hard cap on tracks per parent request (album/playlist).  A constant, not
#: an env knob: one link must never flood the single worker or the chat.
MAX_TRACKS_PER_PARENT = 50

#: Extension archive suffixes the wizard / adapter accept from a local folder.
EXTENSION_ARCHIVE_SUFFIXES = (".sflx", ".mornye-ext", ".zip")


class ConfigurationError(Exception):
    """Raised when required configuration is missing or malformed."""


@dataclass(frozen=True)
class AppConfig:
    """Validated application configuration."""

    telegram_bot_token: str
    allowed_telegram_user_ids: tuple[int, ...]
    database_path: Path
    download_temp_dir: Path
    mornye_config_dir: Path
    mornye_registries: tuple[str, ...]
    mornye_local_extensions: tuple[Path, ...]
    telegram_proxy_url: str | None
    telegram_connect_retries: int
    log_level: str
    mornye_services: tuple[str, ...]
    mornye_timeout_s: int | None
    max_active_parent_jobs_per_user: int
    max_queued_items_global: int
    telegram_upload_limit_mb: int
    shutdown_grace_s: float
    max_tracks_per_parent: int = MAX_TRACKS_PER_PARENT

    @property
    def owner_id(self) -> int:
        """The first allowlisted ID is the owner/admin."""
        return self.allowed_telegram_user_ids[0]

    def is_allowed(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.allowed_telegram_user_ids

    def is_owner(self, user_id: int | None) -> bool:
        return user_id is not None and user_id == self.owner_id

    @property
    def upload_limit_bytes(self) -> int:
        return self.telegram_upload_limit_mb * 1024 * 1024


def validate_bot_token(token: str) -> str | None:
    """Return a human explanation when ``token`` is not BotFather-shaped.

    Public helper shared by :func:`load_config` and the ``setup.py`` wizard
    so both reject bad tokens with the same wording.
    """
    token = (token or "").strip()
    if not token:
        return "The bot token is empty. Create a bot with @BotFather first."
    if not _TOKEN_SHAPE.match(token):
        return (
            "That does not look like a BotFather token (expected the "
            "'123456789:AbCdEf...' shape)."
        )
    return None


def parse_allowed_ids(raw: str) -> tuple[int, ...]:
    """Parse the comma-separated allowlist. Raises ConfigurationError on problems.

    Public helper shared by :func:`load_config` and the ``setup.py`` wizard.
    """
    entries = [part.strip() for part in raw.split(",")]
    if not raw.strip() or not any(entries):
        raise ConfigurationError(
            "ALLOWED_TELEGRAM_USER_IDS is empty. Set it to a comma-separated "
            "list of numeric Telegram user IDs, e.g. '123456789'."
        )
    ids: list[int] = []
    for entry in entries:
        if not entry.isdigit():
            raise ConfigurationError(
                "ALLOWED_TELEGRAM_USER_IDS contains a non-numeric value "
                f"{entry!r}. Use numeric Telegram user IDs only."
            )
        value = int(entry)
        if value <= 0:
            raise ConfigurationError(
                "ALLOWED_TELEGRAM_USER_IDS contains an invalid ID "
                f"{entry!r}; Telegram user IDs are positive numbers."
            )
        if value not in ids:
            ids.append(value)
    return tuple(ids)


def parse_extension_registries(raw: str) -> tuple[str, ...]:
    """Parse MORNYE_REGISTRIES: comma-separated https:// registry.json URLs."""
    urls: list[str] = []
    for entry in (part.strip() for part in (raw or "").split(",")):
        if not entry:
            continue
        if not entry.lower().startswith("https://"):
            raise ConfigurationError(
                "MORNYE_REGISTRIES entries must be https:// registry.json URLs "
                f"(Mornye refuses plain http); got {entry!r}."
            )
        if entry not in urls:
            urls.append(entry)
    return tuple(urls)


def parse_telegram_proxy(raw: str) -> str | None:
    """Parse TELEGRAM_PROXY_URL: empty means a direct connection.

    Accepted: http://, https://, socks4://, socks5:// and socks5h:// URLs
    (optionally with user:password). Anything else is rejected fail-fast so
    operators see the problem in the config error, not in an aiohttp
    traceback at the first API call.
    """
    value = (raw or "").strip()
    if not value:
        return None
    scheme = next(
        (s for s in _PROXY_SCHEMES if value.lower().startswith(s)), ""
    )
    host_part = value[len(scheme):].strip("/")
    if not scheme or not host_part:
        raise ConfigurationError(
            "TELEGRAM_PROXY_URL must be a proxy URL starting with one of "
            + ", ".join(s.rstrip("/") for s in _PROXY_SCHEMES)
            + " (or be empty for a direct connection); got "
            + f"{value!r}."
        )
    return value


def parse_local_extensions(raw: str) -> tuple[Path, ...]:
    """Parse MORNYE_LOCAL_EXTENSIONS: comma-separated folders or archive files.

    Every path must exist now (fail fast before polling starts); folders are
    scanned for ``.sflx`` / ``.mornye-ext`` / ``.zip`` archives at startup.
    """
    paths: list[Path] = []
    for entry in (part.strip() for part in (raw or "").split(",")):
        if not entry:
            continue
        path = Path(entry).expanduser()
        if not path.exists():
            raise ConfigurationError(
                "MORNYE_LOCAL_EXTENSIONS points to a path that does not exist: "
                f"{entry!r}."
            )
        if path not in paths:
            paths.append(path)
    return tuple(paths)


def _parse_positive_int(raw: str, key: str, default: int) -> int:
    value = (raw or "").strip()
    if not value:
        return default
    if not value.isdigit() or int(value) <= 0:
        raise ConfigurationError(f"{key} must be a positive integer, got {value!r}.")
    return int(value)


def load_config(env: Mapping[str, str] | None = None) -> AppConfig:
    """Load and validate configuration. ``env`` defaults to ``os.environ``."""
    source: Mapping[str, str] = os.environ if env is None else env
    errors: list[str] = []

    token = (source.get("TELEGRAM_BOT_TOKEN", "") or "").strip()
    if not token:
        errors.append("TELEGRAM_BOT_TOKEN is required (create a bot with @BotFather).")
    else:
        problem = validate_bot_token(token)
        if problem:
            errors.append(f"TELEGRAM_BOT_TOKEN: {problem}")

    raw_ids = (source.get("ALLOWED_TELEGRAM_USER_IDS", "") or "").strip()
    allowed: tuple[int, ...] = ()
    if not raw_ids:
        errors.append("ALLOWED_TELEGRAM_USER_IDS is required (numeric Telegram IDs).")
    else:
        try:
            allowed = parse_allowed_ids(raw_ids)
        except ConfigurationError as exc:
            errors.append(str(exc))

    log_level = (source.get("LOG_LEVEL", "") or "INFO").strip().upper()
    if log_level not in _VALID_LOG_LEVELS:
        raise ConfigurationError(
            f"LOG_LEVEL must be one of {sorted(_VALID_LOG_LEVELS)}, got {log_level!r}."
        )

    services_raw = (source.get("MORNYE_SERVICES", "") or "").strip()
    services = tuple(s for s in (part.strip() for part in services_raw.split(",")) if s)

    timeout_raw = (source.get("MORNYE_TIMEOUT_S", "") or "").strip()
    timeout_s: int | None = None
    if timeout_raw:
        if not timeout_raw.isdigit() or int(timeout_raw) <= 0:
            raise ConfigurationError(
                f"MORNYE_TIMEOUT_S must be a positive integer, got {timeout_raw!r}."
            )
        timeout_s = int(timeout_raw)

    grace_raw = (source.get("SHUTDOWN_GRACE_S", "") or "20").strip()
    if not grace_raw.replace(".", "", 1).isdigit() or float(grace_raw) < 0:
        raise ConfigurationError(f"SHUTDOWN_GRACE_S must be a number >= 0, got {grace_raw!r}.")

    registries: tuple[str, ...] = ()
    try:
        registries = parse_extension_registries(source.get("MORNYE_REGISTRIES", "") or "")
    except ConfigurationError as exc:
        errors.append(str(exc))

    local_extensions: tuple[Path, ...] = ()
    try:
        local_extensions = parse_local_extensions(
            source.get("MORNYE_LOCAL_EXTENSIONS", "") or ""
        )
    except ConfigurationError as exc:
        errors.append(str(exc))

    try:
        telegram_proxy_url = parse_telegram_proxy(
            source.get("TELEGRAM_PROXY_URL", "") or ""
        )
    except ConfigurationError as exc:
        errors.append(str(exc))

    if errors:
        raise ConfigurationError("Invalid configuration:\n  - " + "\n  - ".join(errors))

    return AppConfig(
        telegram_bot_token=token,
        allowed_telegram_user_ids=allowed,
        database_path=Path(
            (source.get("DATABASE_PATH", "") or "data/bot.sqlite3").strip()
        ).expanduser(),
        download_temp_dir=Path(
            (source.get("DOWNLOAD_TEMP_DIR", "") or "data/tmp").strip()
        ).expanduser(),
        mornye_config_dir=Path(
            (source.get("MORNYE_CONFIG_DIR", "") or "data/mornye").strip()
        ).expanduser(),
        mornye_registries=registries,
        mornye_local_extensions=local_extensions,
        telegram_proxy_url=telegram_proxy_url,
        telegram_connect_retries=_parse_positive_int(
            source.get("TELEGRAM_CONNECT_RETRIES", ""),
            "TELEGRAM_CONNECT_RETRIES",
            5,
        ),
        log_level=log_level,
        mornye_services=services,
        mornye_timeout_s=timeout_s,
        max_active_parent_jobs_per_user=_parse_positive_int(
            source.get("MAX_ACTIVE_PARENT_JOBS_PER_USER", ""),
            "MAX_ACTIVE_PARENT_JOBS_PER_USER",
            5,
        ),
        max_queued_items_global=_parse_positive_int(
            source.get("MAX_QUEUED_ITEMS_GLOBAL", ""),
            "MAX_QUEUED_ITEMS_GLOBAL",
            100,
        ),
        telegram_upload_limit_mb=_parse_positive_int(
            source.get("TELEGRAM_UPLOAD_LIMIT_MB", ""),
            "TELEGRAM_UPLOAD_LIMIT_MB",
            50,
        ),
        shutdown_grace_s=float(grace_raw),
    )
