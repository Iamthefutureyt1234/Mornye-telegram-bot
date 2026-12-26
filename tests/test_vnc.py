"""Temporary VNC debugging window (bot/vnc.py).

Nothing here starts a real X server or VNC server: child processes, the
display probe and the port probe are fakes, so the suite stays offline.
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from bot.logsetup import redact_text
from bot.vnc import (
    TemporaryVncServer,
    VncConfigurationError,
    VncSettings,
    parse_vnc_settings,
)

PASSWORD = "Xk9!mQ2#zR7w"  # test-only, never a real credential


# --------------------------------------------------------------------------
# Settings parsing
# --------------------------------------------------------------------------


def test_disabled_without_password() -> None:
    assert parse_vnc_settings({}) is None
    assert parse_vnc_settings({"VNC_PASSWORD": ""}) is None
    assert parse_vnc_settings({"VNC_PASSWORD": "   "}) is None
    # PORT alone (platform allocation) must not enable anything.
    assert parse_vnc_settings({"PORT": "26649"}) is None


def test_defaults() -> None:
    settings = parse_vnc_settings({"VNC_PASSWORD": PASSWORD})
    assert settings is not None
    assert settings.port == 5901
    assert settings.timeout_minutes == 30
    assert settings.display == ":99"
    assert PASSWORD not in repr(settings)


def test_port_precedence_vnc_port_then_platform_port() -> None:
    settings = parse_vnc_settings({"VNC_PASSWORD": PASSWORD, "PORT": "26649"})
    assert settings is not None and settings.port == 26649
    settings = parse_vnc_settings(
        {"VNC_PASSWORD": PASSWORD, "PORT": "26649", "VNC_PORT": "5901"}
    )
    assert settings is not None and settings.port == 5901


@pytest.mark.parametrize(
    "env",
    [
        {"VNC_PASSWORD": "short"},
        {"VNC_PASSWORD": "has space in it"},
        {"VNC_PASSWORD": "#commented-out"},
        {"VNC_PASSWORD": "abc__SKIP__def"},
        {"VNC_PASSWORD": PASSWORD, "VNC_PORT": "0"},
        {"VNC_PASSWORD": PASSWORD, "VNC_PORT": "70000"},
        {"VNC_PASSWORD": PASSWORD, "VNC_PORT": "vnc"},
        {"VNC_PASSWORD": PASSWORD, "PORT": "not-a-port"},
        {"VNC_PASSWORD": PASSWORD, "VNC_TIMEOUT_MINUTES": "0"},
        {"VNC_PASSWORD": PASSWORD, "VNC_TIMEOUT_MINUTES": "9999"},
        {"VNC_PASSWORD": PASSWORD, "VNC_DISPLAY": "99"},
        {"VNC_PASSWORD": PASSWORD, "VNC_DISPLAY": "evil:99"},
    ],
)
def test_invalid_settings_rejected(env: dict[str, str]) -> None:
    with pytest.raises(VncConfigurationError) as excinfo:
        parse_vnc_settings(env)
    assert PASSWORD not in str(excinfo.value)


def test_password_redacted_from_logs() -> None:
    assert PASSWORD not in redact_text(f"leaked {PASSWORD} here", (PASSWORD,))


# --------------------------------------------------------------------------
# Process lifecycle with fakes
# --------------------------------------------------------------------------


class FakeProc:
    def __init__(self, args: list[str]) -> None:
        self.args = args
        self.pid = 4242
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0


class FakeTimer:
    instances: list[FakeTimer] = []

    def __init__(self, interval: float, function) -> None:
        self.interval = interval
        self.function = function
        self.daemon = False
        self.started = False
        self.cancelled = False
        FakeTimer.instances.append(self)

    def start(self) -> None:
        self.started = True

    def cancel(self) -> None:
        self.cancelled = True


def make_server(
    environ: dict[str, str] | None = None,
    *,
    display_live: bool = False,
    which_map: dict[str, str | None] | None = None,
) -> tuple[TemporaryVncServer, list[FakeProc], dict[str, str]]:
    procs: list[FakeProc] = []
    env: dict[str, str] = {} if environ is None else environ
    live = {"value": display_live}

    def fake_popen(args, **kwargs):
        proc = FakeProc(list(args))
        procs.append(proc)
        if Path(args[0]).name == "Xvfb":
            live["value"] = True
        return proc

    class FakeSocket:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    binaries = which_map or {"Xvfb": "/usr/bin/Xvfb", "x11vnc": "/usr/bin/x11vnc"}
    FakeTimer.instances.clear()
    server = TemporaryVncServer(
        VncSettings(password=PASSWORD, port=26649, timeout_minutes=30),
        environ=env,
        popen=fake_popen,
        which=lambda name: binaries.get(name),
        display_live=lambda display: live["value"],
        connect=lambda address, timeout=None: FakeSocket(),
        timer_factory=FakeTimer,  # type: ignore[arg-type]
    )
    return server, procs, env


def test_start_spawns_xvfb_then_password_protected_x11vnc() -> None:
    server, procs, env = make_server()
    server.start()
    try:
        assert [Path(p.args[0]).name for p in procs] == ["Xvfb", "x11vnc"]
        xvfb_args, vnc_args = procs[0].args, procs[1].args
        assert xvfb_args[1] == ":99"
        assert "-nolisten" in xvfb_args  # X itself never network-facing
        assert vnc_args[vnc_args.index("-rfbport") + 1] == "26649"
        assert vnc_args[vnc_args.index("-listen") + 1] == "0.0.0.0"
        assert vnc_args[vnc_args.index("-display") + 1] == ":99"
        assert "-norc" in vnc_args
        assert "-noshared" in vnc_args
        assert "-no6" in vnc_args
        # The password is never on a command line.
        assert all(PASSWORD not in arg for proc in procs for arg in proc.args)
        passwd_arg = vnc_args[vnc_args.index("-passwdfile") + 1]
        assert passwd_arg.startswith("rm:")  # x11vnc deletes it after reading
        passwd_file = Path(passwd_arg[3:])
        assert passwd_file.read_text(encoding="ascii") == PASSWORD + "\n"
        assert stat.S_IMODE(passwd_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(passwd_file.parent.stat().st_mode) == 0o700
        # Solver environment exported before Mornye import.
        assert env["DISPLAY"] == ":99"
        assert env["TS_DEBUG_VISIBLE"] == "1"
        # Auto-disable timer armed for the configured window.
        assert len(FakeTimer.instances) == 1
        assert FakeTimer.instances[0].interval == 30 * 60
        assert FakeTimer.instances[0].started
    finally:
        server.stop()
    assert all(proc.terminated for proc in procs)
    assert "DISPLAY" not in env
    assert "TS_DEBUG_VISIBLE" not in env
    assert not passwd_file.exists()
    assert FakeTimer.instances[0].cancelled


def test_start_attaches_to_live_display_without_xvfb() -> None:
    server, procs, env = make_server(display_live=True)
    server.start()
    try:
        assert [Path(p.args[0]).name for p in procs] == ["x11vnc"]
        assert env["DISPLAY"] == ":99"
    finally:
        server.stop()


def test_expire_closes_vnc_but_keeps_xvfb_for_live_solve() -> None:
    server, procs, env = make_server()
    server.start()
    xvfb, x11vnc = procs
    passwd_file = Path(x11vnc.args[x11vnc.args.index("-passwdfile") + 1][3:])
    server.expire()
    assert x11vnc.terminated
    assert not xvfb.terminated  # in-flight solve keeps its display
    assert not passwd_file.exists()
    server.expire()  # idempotent
    server.stop()
    assert xvfb.terminated


def test_stop_restores_previous_environment() -> None:
    server, _procs, env = make_server(
        {"DISPLAY": ":0", "TS_DEBUG_VISIBLE": "0"}
    )
    server.start()
    assert env["DISPLAY"] == ":99"
    server.stop()
    assert env["DISPLAY"] == ":0"
    assert env["TS_DEBUG_VISIBLE"] == "0"
    server.stop()  # idempotent


def test_missing_x11vnc_fails_fast_without_touching_env() -> None:
    server, procs, env = make_server(
        which_map={"Xvfb": "/usr/bin/Xvfb", "x11vnc": None}
    )
    with pytest.raises(RuntimeError, match="x11vnc is not installed"):
        server.start()
    assert procs == []
    assert env == {}


def test_x11vnc_immediate_exit_is_reported_and_cleaned_up() -> None:
    server, procs, env = make_server()

    original_popen = server._popen

    def dying_popen(args, **kwargs):
        proc = original_popen(args, **kwargs)
        if Path(args[0]).name == "x11vnc":
            proc.returncode = 1
        return proc

    server._popen = dying_popen  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="x11vnc exited immediately"):
        server.start()
    # Xvfb was torn down again and no solver env leaked.
    assert procs[0].terminated
    assert env == {}
