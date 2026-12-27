"""Optional Telegram MTProto proxy (mtg, fake-TLS) beside the bot.

Opt-in only: nothing runs unless ``MTPROXY_ENABLED`` is truthy AND
``MTPROXY_SECRET`` is a fake-TLS (``ee``) hex secret, as produced by
``mtg generate-secret --hex <domain>``.  The secret is never logged,
never put on a command line, and reaches mtg through a ``0600`` TOML
config in a ``0700`` temp directory removed on shutdown.

Single-public-port hosts (Altare: one allocation, 26649): MTProto
needs raw TCP, and sing-box cannot speak MTProto, so mtg is a second
process.  It can still share the port with the VLESS-WS proxy because
the first bytes differ unambiguously -- fake-TLS starts with a TLS
ClientHello (``0x16``), VLESS-WS behind an HTTPS front arrives as a
plain HTTP request.  :class:`TcpDemux` peeks at those bytes and
splices each connection to the right internal listener.  Shadowsocks
(random-looking first bytes) cannot be demultiplexed this way and
still conflicts.  The temporary VNC window conflicts with both.
"""

from __future__ import annotations

import logging
import os
import re
import select
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("bot.mtproxy")

DEFAULT_MTPROXY_PORT = 26649
_TRUTHY = {"1", "true", "yes", "on"}
_SECRET_RE = re.compile(r"^ee[0-9a-fA-F]{32}(?:[0-9a-fA-F]{2})+$")
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?)+$"
)
_HTTP_PREFIXES = (b"GET ", b"POST ", b"HEAD ", b"PUT ", b"DELETE ",
                  b"OPTIONS ", b"PATCH ", b"PROXY ")


class MtProxyConfigurationError(Exception):
    """Raised when MTPROXY_* configuration is present but malformed."""


@dataclass(frozen=True)
class MtProxySettings:
    secret: str = field(repr=False)
    port: int = DEFAULT_MTPROXY_PORT
    domain: str = ""
    listen_host: str = "0.0.0.0"


def secret_domain(secret: str) -> str:
    """Decode the fronting domain embedded in an ee hex secret."""
    try:
        return bytes.fromhex(secret[34:]).decode("ascii")
    except (ValueError, UnicodeDecodeError):
        return ""


def parse_mtproxy_settings(env: Mapping[str, str]) -> MtProxySettings | None:
    enabled = (env.get("MTPROXY_ENABLED", "") or "").strip().lower()
    if enabled not in _TRUTHY:
        if enabled and enabled not in {"0", "false", "no", "off"}:
            raise MtProxyConfigurationError(
                "MTPROXY_ENABLED must be true/false (or 1/0, yes/no, on/off)."
            )
        return None
    secret = (env.get("MTPROXY_SECRET", "") or "").strip().lower()
    if not _SECRET_RE.match(secret):
        raise MtProxyConfigurationError(
            "MTPROXY_ENABLED is set but MTPROXY_SECRET is missing or not a "
            "fake-TLS hex secret: generate one with "
            "'mtg generate-secret --hex <domain>' (starts with ee)."
        )
    domain = secret_domain(secret)
    if not _HOSTNAME_RE.match(domain):
        raise MtProxyConfigurationError(
            "MTPROXY_SECRET does not embed a valid fronting domain; "
            "regenerate it with 'mtg generate-secret --hex <domain>'."
        )
    if domain.endswith(".go.altare.global"):
        logger.warning(
            "MTPROXY_SECRET fronts %s, an Altare HTTPS-front domain whose "
            "DNS/Cloudflare IP does not match the raw-TCP host clients "
            "connect to; SNI/IP mismatch is easily detected/blocked. "
            "Regenerate the secret for a real HTTPS domain related to "
            "the host (e.g. altare.gg) or the public host itself.", domain)
    declared = (env.get("MTPROXY_DOMAIN", "") or "").strip().lower()
    if declared and declared != domain:
        raise MtProxyConfigurationError(
            f"MTPROXY_DOMAIN ({declared}) does not match the domain embedded "
            f"in MTPROXY_SECRET ({domain}); regenerate the secret for that "
            "domain or fix MTPROXY_DOMAIN."
        )
    port = DEFAULT_MTPROXY_PORT
    for key in ("MTPROXY_PORT", "PROXY_PORT", "PORT"):
        raw = (env.get(key, "") or "").strip()
        if raw:
            if not raw.isdigit() or not (1 <= int(raw) <= 65535):
                raise MtProxyConfigurationError(
                    f"{key} must be a TCP port number between 1 and 65535."
                )
            port = int(raw)
            break
    return MtProxySettings(secret=secret, port=port, domain=domain)


def build_mtg_config(settings: MtProxySettings) -> str:
    return (
        f'secret = "{settings.secret}"\n'
        f'bind-to = "{settings.listen_host}:{settings.port}"\n'
    )


class MtProxyServer:
    """Owns the mtg child process. start() is fail-fast."""

    def __init__(self, settings: MtProxySettings, *,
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
        binary = self._which("mtg")
        if not binary:
            raise RuntimeError(
                "MTPROXY_ENABLED is set but mtg is not installed on this "
                "host (the Docker image provides it)."
            )
        self._tmpdir = Path(tempfile.mkdtemp(prefix="mornye-mtproxy-"))
        os.chmod(self._tmpdir, 0o700)
        config_path = self._tmpdir / "config.toml"
        fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(build_mtg_config(self._settings))
        self._proc = self._popen([binary, "run", str(config_path)])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError(
                    f"mtg exited immediately (code {self._proc.returncode})"
                    f" - is port {self._settings.port} already in use?"
                )
            try:
                with self._connect(("127.0.0.1", self._settings.port), timeout=0.5):
                    logger.info(
                        "MTProto fake-TLS proxy (fronting %s) listening on port %d",
                        self._settings.domain, self._settings.port,
                    )
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(
            f"mtg did not listen on port {self._settings.port} within 10 seconds."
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
                        logger.warning("mtg %s did not exit", self._proc.pid)
            self._proc = None
        if self._tmpdir is not None:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None


def classify_prefix(prefix: bytes) -> str | None:
    """'mtproxy' for a TLS ClientHello, 'http' for HTTP, else None.

    Returns None also for a too-short prefix that could still become
    HTTP, so callers peek again; a definite mismatch returns 'drop'
    via the empty-string sentinel handled by the caller.
    """
    if not prefix:
        return None
    if prefix[0] == 0x16:  # TLS handshake record (fake-TLS ClientHello)
        return "mtproxy"
    for method in _HTTP_PREFIXES:
        if prefix.startswith(method):
            return "http"
        if method.startswith(prefix):
            return None  # need more bytes to decide
    return "drop"


class TcpDemux:
    """Share one public port between fake-TLS and plain-HTTP backends."""

    def __init__(self, public_port: int, *, http_port: int, mtproxy_port: int,
                 peek_timeout: float = 5.0) -> None:
        self._public_port = public_port
        self._backends = {"http": http_port, "mtproxy": mtproxy_port}
        self._peek_timeout = peek_timeout
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()

    def start(self) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("0.0.0.0", self._public_port))
        listener.listen(128)
        listener.settimeout(0.5)
        self._listener = listener
        self._thread = threading.Thread(
            target=self._accept_loop, name="tcp-demux", daemon=True)
        self._thread.start()
        logger.info(
            "port %d demultiplexed: fake-TLS -> %d, HTTP/WS -> %d",
            self._public_port, self._backends["mtproxy"], self._backends["http"],
        )

    def stop(self) -> None:
        self._stopping.set()
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def _accept_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                conn, _ = self._listener.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,),
                             daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(self._peek_timeout)
            kind = None
            deadline = time.monotonic() + self._peek_timeout
            while kind is None and time.monotonic() < deadline:
                prefix = conn.recv(16, socket.MSG_PEEK)
                if not prefix:
                    conn.close()
                    return
                kind = classify_prefix(prefix)
                if kind is None:
                    time.sleep(0.02)
            if kind not in self._backends:
                conn.close()
                return
            upstream = socket.create_connection(
                ("127.0.0.1", self._backends[kind]), timeout=5)
            conn.settimeout(None)
            upstream.settimeout(None)
            self._splice(conn, upstream)
        except OSError:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def _splice(a: socket.socket, b: socket.socket) -> None:
        try:
            while True:
                readable, _, _ = select.select([a, b], [], [], 300)
                if not readable:
                    break
                for src, dst in ((a, b), (b, a)):
                    if src in readable:
                        data = src.recv(65536)
                        if not data:
                            return
                        dst.sendall(data)
        except OSError:
            pass
        finally:
            for sock in (a, b):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
