"""Temporary, opt-in VNC access to the Mornye solver display.

Why this exists: Mornye's signed-session solver drives a headed Chromium on
an X display (its own Xvfb ``:99`` when no live ``DISPLAY`` exists) and
auto-clicks the Cloudflare Turnstile checkbox.  When Cloudflare distrusts
the host's IP the auto-click never verifies, and the only remaining proof
is a human clicking the same checkbox *on the server itself* so the
verified signed session is stored in ``MORNYE_CONFIG_DIR``.

Setting ``VNC_PASSWORD`` turns that into a one-shot debugging window:

* an Xvfb display (default ``:99``, 1280x900 - the solver's own geometry)
  is started up front and exported as ``DISPLAY``, so the solver reuses it
  instead of starting a private one nobody can see;
* ``TS_DEBUG_VISIBLE=1`` is exported before Mornye is imported (the solver
  reads it once at import time), so the browser window stays on-screen and
  is not minimised;
* ``x11vnc`` serves that display on ``VNC_PORT`` (else ``PORT``, else
  5901), bound to ``0.0.0.0``, password-protected, single-client;
* after ``VNC_TIMEOUT_MINUTES`` (default 30) x11vnc is killed and the
  password file removed.  Xvfb stays up until bot shutdown so an in-flight
  solve is not destroyed by the timeout.

Security notes (read before enabling): classic VNC/RFB authentication uses
only the **first 8 characters** of the password (DES key) and the session
traffic itself is **unencrypted**.  This is a short-lived debugging aid,
not a remote-desktop service: use a fresh random password, connect
promptly, and remove ``VNC_PASSWORD`` (and restart) as soon as the manual
verification is done.  The password is never logged, never put on a
command line, and reaches x11vnc through a ``0600`` file in a ``0700``
temp directory that x11vnc deletes right after reading (``rm:`` prefix).
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("bot.vnc")

DEFAULT_VNC_PORT = 5901
DEFAULT_TIMEOUT_MINUTES = 30
MAX_TIMEOUT_MINUTES = 120
DEFAULT_DISPLAY = ":99"
_DISPLAY_SHAPE = re.compile(r"^:\d+(\.\d+)?$")
# Tokens x11vnc's passwdfile parser treats specially; a password containing
# one would be silently mangled or ignored, so reject instead of guessing.
_PASSWDFILE_TOKENS = ("__SKIP__", "__COMM__", "__EMPTY__", "__BEGIN_VIEWONLY__")


class VncConfigurationError(Exception):
    """Raised when VNC_* configuration is present but malformed."""


@dataclass(frozen=True)
class VncSettings:
    """Validated temporary-VNC settings.  The password never reprs."""

    password: str = field(repr=False)
    port: int = DEFAULT_VNC_PORT
    timeout_minutes: int = DEFAULT_TIMEOUT_MINUTES
    display: str = DEFAULT_DISPLAY


def _parse_port(raw: str, key: str) -> int:
    value = raw.strip()
    if not value.isdigit() or not (1 <= int(value) <= 65535):
        raise VncConfigurationError(
            f"{key} must be a TCP port number between 1 and 65535, got {raw!r}."
        )
    return int(value)


def parse_vnc_settings(env: Mapping[str, str]) -> VncSettings | None:
    """Return settings when ``VNC_PASSWORD`` enables VNC, else ``None``.

    Port precedence: explicit ``VNC_PORT`` wins, then the platform's
    ``PORT`` (hosting panels such as Altare allocate one public port and
    expose it that way), then 5901.
    """
    password = env.get("VNC_PASSWORD", "") or ""
    if not password.strip():
        return None
    if len(password) < 8:
        raise VncConfigurationError(
            "VNC_PASSWORD must be at least 8 characters. Note that classic "
            "VNC authentication only uses the first 8 characters, so make "
            "those 8 random (letters, digits, symbols) and unique to this "
            "one debugging session."
        )
    if (
        password != password.strip()
        or any(not (33 <= ord(ch) <= 126) for ch in password)
        or password.startswith("#")
        or any(token in password for token in _PASSWDFILE_TOKENS)
    ):
        raise VncConfigurationError(
            "VNC_PASSWORD must be printable ASCII without spaces, must not "
            "start with '#', and must not contain x11vnc passwdfile tokens "
            "(__SKIP__, __COMM__, __EMPTY__, __BEGIN_VIEWONLY__)."
        )

    if (env.get("VNC_PORT", "") or "").strip():
        port = _parse_port(env["VNC_PORT"], "VNC_PORT")
    elif (env.get("PORT", "") or "").strip():
        port = _parse_port(env["PORT"], "PORT")
    else:
        port = DEFAULT_VNC_PORT

    timeout_raw = (env.get("VNC_TIMEOUT_MINUTES", "") or "").strip()
    if not timeout_raw:
        timeout_minutes = DEFAULT_TIMEOUT_MINUTES
    elif not timeout_raw.isdigit() or not (
        1 <= int(timeout_raw) <= MAX_TIMEOUT_MINUTES
    ):
        raise VncConfigurationError(
            "VNC_TIMEOUT_MINUTES must be a whole number between 1 and "
            f"{MAX_TIMEOUT_MINUTES}, got {timeout_raw!r}."
        )
    else:
        timeout_minutes = int(timeout_raw)

    display = (env.get("VNC_DISPLAY", "") or DEFAULT_DISPLAY).strip()
    if not _DISPLAY_SHAPE.match(display):
        raise VncConfigurationError(
            f"VNC_DISPLAY must look like ':99', got {display!r}."
        )

    return VncSettings(
        password=password,
        port=port,
        timeout_minutes=timeout_minutes,
        display=display,
    )


def _display_is_live(display: str, socket_dir: Path) -> bool:
    """Whether an X server answers on the local ``display`` socket."""
    number = display[1:].split(".", 1)[0]
    path = socket_dir / f"X{number}"
    for candidate in (str(path), "\0" + str(path)):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.5)
                probe.connect(candidate)
        except OSError:
            continue
        return True
    return False


class TemporaryVncServer:
    """Owns the Xvfb + x11vnc child processes for one debugging window.

    ``start()`` is fail-fast: if VNC was explicitly enabled but cannot come
    up, the operator hears about it at startup instead of sending a test
    link that burns another gateway cooldown.  ``stop()`` is idempotent
    and safe to register with :mod:`atexit`.
    """

    def __init__(
        self,
        settings: VncSettings,
        *,
        environ: MutableMapping[str, str] | None = None,
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        which: Callable[[str], str | None] = shutil.which,
        display_live: Callable[[str], bool] | None = None,
        connect: Callable[..., socket.socket] = socket.create_connection,
        timer_factory: Callable[..., threading.Timer] = threading.Timer,
        socket_dir: Path = Path("/tmp/.X11-unix"),
    ) -> None:
        self._settings = settings
        self._environ: MutableMapping[str, str] = (
            os.environ if environ is None else environ
        )
        self._popen = popen
        self._which = which
        self._display_live = display_live or (
            lambda display: _display_is_live(display, socket_dir)
        )
        self._connect = connect
        self._timer_factory = timer_factory
        self._xvfb: subprocess.Popen | None = None
        self._x11vnc: subprocess.Popen | None = None
        self._timer: threading.Timer | None = None
        self._tmpdir: Path | None = None
        self._passwd_file: Path | None = None
        self._previous_env: dict[str, str | None] = {}
        self._lock = threading.Lock()
        self._started = False
        self._expired = False

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            try:
                self._start_locked()
            except Exception:
                self._teardown_locked(kill_xvfb=True)
                self._started = False
                raise

    def _start_locked(self) -> None:
        settings = self._settings
        x11vnc_bin = self._which("x11vnc")
        if not x11vnc_bin:
            raise RuntimeError(
                "VNC_PASSWORD is set but x11vnc is not installed on this "
                "host (the Docker image provides it). Install x11vnc or "
                "remove VNC_PASSWORD."
            )
        xvfb_bin = self._which("Xvfb")
        if not xvfb_bin and not self._display_live(settings.display):
            raise RuntimeError(
                "VNC_PASSWORD is set but Xvfb is not installed and no X "
                f"server is live on {settings.display}. Install xvfb or "
                "remove VNC_PASSWORD."
            )

        self._tmpdir = Path(tempfile.mkdtemp(prefix="mornye-vnc-"))
        os.chmod(self._tmpdir, 0o700)
        self._passwd_file = self._tmpdir / "passwd"
        fd = os.open(
            self._passwd_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(settings.password + "\n")

        if self._display_live(settings.display):
            logger.info(
                "VNC: attaching to the X server already live on %s",
                settings.display,
            )
        else:
            # Same geometry the Mornye solver uses for its own Xvfb, and
            # -nolisten tcp so the X server itself is never network-facing;
            # x11vnc (password + timeout) is the only way in.
            self._xvfb = self._popen(
                [
                    xvfb_bin,
                    settings.display,
                    "-screen",
                    "0",
                    "1280x900x24",
                    "-nolisten",
                    "tcp",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._wait_for_display()

        # -norc: a stray ~/.x11vncrc must never widen this exposure.
        # -forever: survive client disconnects inside the window so a
        # dropped connection can reconnect; the timer still ends it.
        # Default sharing stays off: one client at a time.
        # rm: makes x11vnc delete the password file right after reading it.
        self._x11vnc = self._popen(
            [
                x11vnc_bin,
                "-norc",
                "-display",
                settings.display,
                "-rfbport",
                str(settings.port),
                "-listen",
                "0.0.0.0",
                "-no6",  # IPv4 only: the allocated public port is IPv4
                "-passwdfile",
                f"rm:{self._passwd_file}",
                "-forever",
                "-noshared",
                "-noxdamage",
                "-wait",
                "50",
                "-defer",
                "50",
            ]
        )
        self._wait_for_port()

        # Export only after everything is actually up.  The solver checks
        # DISPLAY liveness itself and reuses this display; TS_DEBUG_VISIBLE
        # is read once at solver import, which happens after startup.
        for key, value in (
            ("DISPLAY", settings.display),
            ("TS_DEBUG_VISIBLE", "1"),
        ):
            self._previous_env[key] = self._environ.get(key)
            self._environ[key] = value

        self._timer = self._timer_factory(
            settings.timeout_minutes * 60, self.expire
        )
        self._timer.daemon = True
        self._timer.start()

        logger.warning(
            "VNC debugging window OPEN on port %d (display %s) for %d "
            "minute(s). Classic VNC auth uses only the first 8 password "
            "characters and traffic is unencrypted - connect now, solve "
            "the challenge, then remove VNC_PASSWORD and restart.",
            settings.port,
            settings.display,
            settings.timeout_minutes,
        )

    def _wait_for_display(self) -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self._xvfb is not None and self._xvfb.poll() is not None:
                raise RuntimeError(
                    "Xvfb exited immediately (code "
                    f"{self._xvfb.returncode}). A stale "
                    f"/tmp/.X{self._settings.display[1:]}-lock from a "
                    "previous run will do this - remove it or set "
                    "VNC_DISPLAY to a free display number."
                )
            if self._display_live(self._settings.display):
                return
            time.sleep(0.05)
        raise RuntimeError(
            f"Xvfb on {self._settings.display} did not accept connections "
            "within 10 seconds."
        )

    def _wait_for_port(self) -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self._x11vnc is not None and self._x11vnc.poll() is not None:
                raise RuntimeError(
                    "x11vnc exited immediately (code "
                    f"{self._x11vnc.returncode}) - is port "
                    f"{self._settings.port} already in use? See the x11vnc "
                    "output above this message."
                )
            try:
                with self._connect(
                    ("127.0.0.1", self._settings.port), timeout=0.5
                ):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(
            f"x11vnc did not listen on port {self._settings.port} within "
            "10 seconds."
        )

    def expire(self) -> None:
        """Timeout: close the VNC window, keep Xvfb for any live solve."""
        with self._lock:
            if self._expired or not self._started:
                return
            self._expired = True
            self._stop_x11vnc_locked()
            self._remove_passwd_locked()
            logger.warning(
                "VNC debugging window CLOSED after %d minute(s) (timeout). "
                "Remove VNC_PASSWORD and restart to keep it closed.",
                self._settings.timeout_minutes,
            )

    def stop(self) -> None:
        """Full shutdown: x11vnc, Xvfb, password file, exported env."""
        with self._lock:
            if not self._started:
                return
            self._started = False
            self._teardown_locked(kill_xvfb=True)

    def _teardown_locked(self, *, kill_xvfb: bool) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._stop_x11vnc_locked()
        if kill_xvfb and self._xvfb is not None:
            self._terminate(self._xvfb)
            self._xvfb = None
        self._remove_passwd_locked()
        if self._tmpdir is not None:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None
        for key, previous in self._previous_env.items():
            if previous is None:
                self._environ.pop(key, None)
            else:
                self._environ[key] = previous
        self._previous_env.clear()

    def _stop_x11vnc_locked(self) -> None:
        if self._x11vnc is not None:
            self._terminate(self._x11vnc)
            self._x11vnc = None

    def _remove_passwd_locked(self) -> None:
        if self._passwd_file is not None:
            # Usually already deleted by x11vnc's rm: prefix.
            self._passwd_file.unlink(missing_ok=True)
            self._passwd_file = None

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - stuck child
                logger.warning("child process %s did not exit", proc.pid)

    def __enter__(self) -> TemporaryVncServer:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()
