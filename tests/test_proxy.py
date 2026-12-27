import json

import pytest

from bot.proxy import (
    ProxyConfigurationError,
    ProxyServer,
    build_sing_box_config,
    parse_proxy_settings,
)

PW = "x" * 24


def test_disabled_by_default():
    assert parse_proxy_settings({}) is None
    assert parse_proxy_settings({"PROXY_PASSWORD": PW}) is None
    assert parse_proxy_settings({"PROXY_ENABLED": "false"}) is None


def test_enabled_requires_strong_password():
    with pytest.raises(ProxyConfigurationError):
        parse_proxy_settings({"PROXY_ENABLED": "true"})
    with pytest.raises(ProxyConfigurationError):
        parse_proxy_settings({"PROXY_ENABLED": "1", "PROXY_PASSWORD": "short"})
    with pytest.raises(ProxyConfigurationError):
        parse_proxy_settings({"PROXY_ENABLED": "maybe", "PROXY_PASSWORD": PW})


def test_port_precedence():
    env = {"PROXY_ENABLED": "yes", "PROXY_PASSWORD": PW, "PORT": "1111",
           "VNC_PORT": "2222"}
    assert parse_proxy_settings(env).port == 2222
    env["PROXY_PORT"] = "3333"
    assert parse_proxy_settings(env).port == 3333
    assert parse_proxy_settings(
        {"PROXY_ENABLED": "on", "PROXY_PASSWORD": PW}).port == 26649
    with pytest.raises(ProxyConfigurationError):
        parse_proxy_settings({"PROXY_ENABLED": "on", "PROXY_PASSWORD": PW,
                              "PROXY_PORT": "nope"})


def test_method_validation_and_config():
    with pytest.raises(ProxyConfigurationError):
        parse_proxy_settings({"PROXY_ENABLED": "on", "PROXY_PASSWORD": PW,
                              "PROXY_METHOD": "rc4"})
    s = parse_proxy_settings({"PROXY_ENABLED": "on", "PROXY_PASSWORD": PW})
    cfg = build_sing_box_config(s)
    inbound = cfg["inbounds"][0]
    assert inbound["type"] == "shadowsocks"
    assert inbound["method"] == "aes-256-gcm"
    assert inbound["listen_port"] == 26649
    assert PW not in repr(s)


class FakeProc:
    pid = 4242
    returncode = None

    def poll(self):
        return None

    def terminate(self):
        self.returncode = 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.returncode = -9


def test_server_writes_private_config_and_stops(tmp_path):
    seen = {}

    def fake_popen(argv):
        seen["argv"] = argv
        seen["config"] = json.loads(open(argv[-1]).read())
        seen["mode"] = oct(__import__("os").stat(argv[-1]).st_mode)[-3:]
        return FakeProc()

    class FakeSock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    s = parse_proxy_settings({"PROXY_ENABLED": "on", "PROXY_PASSWORD": PW})
    server = ProxyServer(s, popen=fake_popen, which=lambda _: "/bin/sing-box",
                         connect=lambda *a, **k: FakeSock())
    server.start()
    assert PW not in " ".join(seen["argv"])
    assert seen["config"]["inbounds"][0]["password"] == PW
    assert seen["mode"] == "600"
    server.stop()
    server.stop()  # idempotent


def test_missing_binary_fails_fast():
    s = parse_proxy_settings({"PROXY_ENABLED": "on", "PROXY_PASSWORD": PW})
    server = ProxyServer(s, which=lambda _: None)
    with pytest.raises(RuntimeError):
        server.start()


UUID = "123e4567-e89b-12d3-a456-426614174000"


def test_vless_ws_requires_uuid_and_builds_config():
    with pytest.raises(ProxyConfigurationError):
        parse_proxy_settings({"PROXY_ENABLED": "on", "PROXY_MODE": "vless-ws"})
    with pytest.raises(ProxyConfigurationError):
        parse_proxy_settings({"PROXY_ENABLED": "on", "PROXY_MODE": "vless-ws",
                              "PROXY_UUID": "not-a-uuid"})
    with pytest.raises(ProxyConfigurationError):
        parse_proxy_settings({"PROXY_ENABLED": "on", "PROXY_MODE": "bogus",
                              "PROXY_PASSWORD": PW})
    s = parse_proxy_settings({"PROXY_ENABLED": "on", "PROXY_MODE": "vless-ws",
                              "PROXY_UUID": UUID})
    assert s.mode == "vless-ws" and s.ws_path == "/ws" and s.port == 26649
    assert UUID not in repr(s)
    inbound = build_sing_box_config(s)["inbounds"][0]
    assert inbound["type"] == "vless"
    assert inbound["users"] == [{"uuid": UUID}]
    assert inbound["transport"] == {"type": "ws", "path": "/ws"}


def test_vless_ws_custom_path_validation():
    s = parse_proxy_settings({"PROXY_ENABLED": "on", "PROXY_MODE": "vless",
                              "PROXY_UUID": UUID, "PROXY_WS_PATH": "/abc"})
    assert s.ws_path == "/abc"
    with pytest.raises(ProxyConfigurationError):
        parse_proxy_settings({"PROXY_ENABLED": "on", "PROXY_MODE": "vless-ws",
                              "PROXY_UUID": UUID, "PROXY_WS_PATH": "no-slash"})
