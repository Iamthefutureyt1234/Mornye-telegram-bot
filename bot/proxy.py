"""Optional personal Shadowsocks proxy (sing-box) beside the bot.

Opt-in only: nothing runs unless ``PROXY_ENABLED`` is truthy AND
``PROXY_PASSWORD`` is set.  The password comes from the environment,
is never logged, never put on a command line, and reaches sing-box
through a ``0600`` config file in a ``0700`` temp directory that is
removed on shutdown.

Port: ``PROXY_PORT`` wins, then ``VNC_PORT``, then the platform
``PORT``, else 26649.  On single-public-port hosts (e.g. Altare) the
proxy and the temporary VNC window therefore share that one port and
CANNOT run at the same time: enabling both on the same port is a
configuration error, not a silent fight.  To do a manual VNC
verification, disable the proxy (remove ``PROXY_ENABLED``) for that
restart, then re-enable it afterwards.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("bot.proxy")

DEFAULT_PROXY_PORT = 26649
DEFAULT_METHOD = "aes-256-gcm"
ALLOWED_METHODS = ("aes-256-gcm", "aes-128-gcm", "chacha20-ietf-poly1305")
_TRUTHY = {"1", "true", "yes", "on"}


class ProxyConfigurationError(Exception):
    """Raised when PROXY_* configuration is present but malformed."""


@dataclass(frozen=True)
class ProxySettings:
    password: str = field(repr=False)
    port: int = DEFAULT_PROXY_PORT
    method: str = DEFAULT_METHOD


def _parse_port(raw: str, key: str) -> int:
    value = raw.strip()
    if not value.isdigit() or not (1 <= int(value) <= 65535):
        raise ProxyConfigurationError(
            f"{key} must be a TCP port number between 1 and 65535, got {raw!r}."
        )
    return int(value)


def parse_proxy_settings(env: Mapping[str, str]) -> ProxySettings | None:
    """Return settings when the proxy is enabled, else ``None``."""
    enabled = (env.get("PROXY_ENABLED", "") or "").strip().lower()
    if enabled not in _TRUTHY:
        if enabled and enabled not in {"0", "false", "no", "off"}:
            raise ProxyConfigurationError(
                "PROXY_ENABLED must be true/false (or 1/0, yes/no, on/off)."
            )
        return None
    password = env.get("PROXY_PASSWORD", "") or ""
    if len(password) < 16 or password != password.strip() or " " in password:
        raise ProxyConfigurationError(
            "PROXY_ENABLED is set but PROXY_PASSWORD is missing or weak: "
            "use a fresh random password of at least 16 characters, "
            "without spaces."
        )
    method = (env.get("PROXY_METHOD", "") or DEFAULT_METHOD).strip()
    if method not in ALLOWED_METHODS:
        raise ProxyConfigurationError(
            f"PROXY_METHOD must be one of {', '.join(ALLOWED_METHODS)}."
        )
    for key in ("PROXY_PORT", "VNC_PORT", "PORT"):
        if (env.get(key, "") or "").strip():
            port = _parse_port(env[key], key)
            break
    else:
        port = DEFAULT_PROXY_PORT
    return ProxySettings(password=password, port=port, method=method)


def build_sing_box_config(settings: ProxySettings) -> dict:
    return {
        "log": {"level": "warn", "timestamp": True},
        "inbounds": [
            {
                "type": "shadowsocks",
                "tag": "ss-in",
                "listen": "0.0.0.0",
                "listen_port": settings.port,
                "method": settings.method,
                "password": settings.password,
            }
        ],
        "outbounds": [{"type": "direct", "tag": "direct"}],
    }


class ProxyServer:
    """Owns the sing-box child process. start() is fail-fast."""

    def __init__(
        self,
        settings: ProxySettings,
        *,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        which: Callable[[str], str | None] = shutil.which,
        connect: Callable[..., socket.socket] = socket.create_connection,
    ) -> None:
        self._settings = settings
        self._popen = popen
        self._which = which
        self._connect = connect
        self._proc: subprocess.Popen | None = None
        self._tmpdir: Path | None = None
        self._lock = threading.Lock()
        self._started = False

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            try:
                self._start_locked()
            except Exception:
                self._teardown_locked()
                self._started = False
                raise

    def _start_locked(self) -> None:
        binary = self._which("sing-box")
        if not binary:
            raise RuntimeError(
                "PROXY_ENABLED is set but sing-box is not installed on "
                "this host (the Docker image provides it)."
            )
        self._tmpdir = Path(tempfile.mkdtemp(prefix="mornye-proxy-"))
        os.chmod(self._tmpdir, 0o700)
        config_path = self._tmpdir / "config.json"
        fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(build_sing_box_config(self._settings), handle)
        self._proc = self._popen([binary, "run", "-c", str(config_path)])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError(
                    f"sing-box exited immediately (code {self._proc.returncode})"
                    f" - is port {self._settings.port} already in use?"
                )
            try:
                with self._connect(("127.0.0.1", self._settings.port), timeout=0.5):
                    logger.info(
                        "personal Shadowsocks proxy listening on port %d (%s)",
                        self._settings.port,
                        self._settings.method,
                    )
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(
            f"sing-box did not listen on port {self._settings.port} within 10 seconds."
        )

    def stop(self) -> None:
        with self._lock:
            if not self._started:
                return
            self._started = False
            self._teardown_locked()

    def _teardown_locked(self) -> None:
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    try:
                        self._proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        logger.warning("sing-box %s did not exit", self._proc.pid)
            self._proc = None
        if self._tmpdir is not None:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None
