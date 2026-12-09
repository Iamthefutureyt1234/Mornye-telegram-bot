"""Logging setup with server-side secret redaction.

Everything the bot logs passes through :class:`RedactingFilter`, which strips:

- the literal bot token and any BotFather-shaped token (``123456:AbCd...``),
- credential-looking URL query parameters (``?token=...``, ``&sig=...`` ...),
- ``Authorization: Bearer ...`` style values.

Operator/provider credentials must never end up in logs; the filter is the
last line of defense, not an excuse to log them deliberately.
"""

from __future__ import annotations

import logging
import re

_BOT_TOKEN_SHAPE = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{15,}\b")
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:token|auth|key|api_key|apikey|sig|signature|access_token"
    r"|session_id|sessionid|secret|password|credential)=)[^&#\s]*"
)
_BEARER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{15,}")

_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_BOT_TOKEN_SHAPE, "<redacted-token>"),
    (_QUERY_SECRET, r"\1<redacted>"),
    (_BEARER, r"\1<redacted>"),
)


def redact_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Return ``text`` with known secret shapes replaced by placeholders."""
    result = text
    for secret in extra_secrets:
        if secret and len(secret) >= 8:
            result = result.replace(secret, "<redacted-token>")
    for pattern, replacement in _REDACTIONS:
        result = pattern.sub(replacement, result)
    return result


class RedactingFilter(logging.Filter):
    """A logging filter that redacts secrets from the rendered message."""

    def __init__(self, extra_secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._extra_secrets = tuple(extra_secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            return True
        redacted = redact_text(message, self._extra_secrets)
        if redacted != message:
            record.msg = redacted
            record.args = None
        return True


def setup_logging(level: str, secrets: tuple[str, ...] = ()) -> None:
    """Configure root logging with a redacting console handler.

    Must be called before the Mornye library is imported so that the library
    detects a host-configured logging setup and does not attach its own
    duplicate handler.
    """
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    handler.addFilter(RedactingFilter(secrets))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Keep third-party noise down to warnings in the operator's console.
    for noisy in ("aiogram.event", "aiogram.dispatcher", "httpx", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
