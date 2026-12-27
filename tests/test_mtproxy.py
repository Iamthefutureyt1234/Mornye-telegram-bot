import socket
import threading

import pytest

from bot.mtproxy import (
    MtProxyConfigurationError,
    MtProxyServer,
    TcpDemux,
    build_mtg_config,
    classify_prefix,
    parse_mtproxy_settings,
    secret_domain,
)

DOMAIN = "example.com"
SECRET = "ee" + "ab" * 16 + DOMAIN.encode().hex()


def test_disabled_by_default():
    assert parse_mtproxy_settings({}) is None
    assert parse_mtproxy_settings({"MTPROXY_SECRET": SECRET}) is None


def test_secret_validation_and_domain():
    with pytest.raises(MtProxyConfigurationError):
        parse_mtproxy_settings({"MTPROXY_ENABLED": "true"})
    with pytest.raises(MtProxyConfigurationError):
        parse_mtproxy_settings({"MTPROXY_ENABLED": "true",
                                "MTPROXY_SECRET": "dd" + "ab" * 16})
    with pytest.raises(MtProxyConfigurationError):
        parse_mtproxy_settings({"MTPROXY_ENABLED": "true",
                                "MTPROXY_SECRET": SECRET,
                                "MTPROXY_DOMAIN": "other.example"})
    s = parse_mtproxy_settings({"MTPROXY_ENABLED": "on",
                                "MTPROXY_SECRET": SECRET.upper()})
    assert s.domain == DOMAIN and s.port == 26649
    assert SECRET not in repr(s)
    assert secret_domain(SECRET) == DOMAIN
    cfg = build_mtg_config(s)
    assert f'secret = "{SECRET}"' in cfg
    assert 'bind-to = "0.0.0.0:26649"' in cfg


def test_port_precedence():
    env = {"MTPROXY_ENABLED": "1", "MTPROXY_SECRET": SECRET, "PORT": "1111",
           "PROXY_PORT": "2222"}
    assert parse_mtproxy_settings(env).port == 2222
    env["MTPROXY_PORT"] = "3333"
    assert parse_mtproxy_settings(env).port == 3333


class FakeProc:
    pid = 4243
    returncode = None

    def poll(self):
        return None

    def terminate(self):
        self.returncode = 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.returncode = -9


def test_server_private_config_and_missing_binary():
    seen = {}

    def fake_popen(argv):
        seen["argv"] = argv
        seen["config"] = open(argv[-1]).read()
        seen["mode"] = oct(__import__("os").stat(argv[-1]).st_mode)[-3:]
        return FakeProc()

    class FakeSock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    s = parse_mtproxy_settings({"MTPROXY_ENABLED": "on",
                                "MTPROXY_SECRET": SECRET})
    server = MtProxyServer(s, popen=fake_popen, which=lambda _: "/bin/mtg",
                           connect=lambda *a, **k: FakeSock())
    server.start()
    assert SECRET not in " ".join(seen["argv"])
    assert SECRET in seen["config"] and seen["mode"] == "600"
    server.stop()
    server.stop()
    with pytest.raises(RuntimeError):
        MtProxyServer(s, which=lambda _: None).start()


def test_classify_prefix():
    assert classify_prefix(b"\x16\x03\x01\x00") == "mtproxy"
    assert classify_prefix(b"GET /ws HTTP/1.1") == "http"
    assert classify_prefix(b"PROXY TCP4 ") == "http"
    assert classify_prefix(b"GE") is None
    assert classify_prefix(b"\x05\x01\x00") == "drop"
    assert classify_prefix(b"") is None


def _echo_server():
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    port = listener.getsockname()[1]

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=_echo, args=(conn,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return listener, port


def _echo(conn):
    try:
        while True:
            data = conn.recv(4096)
            if not data:
                break
            conn.sendall(b"echo:" + data)
    except OSError:
        pass
    conn.close()


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_demux_routes_tls_and_http_on_one_port():
    http_listener, http_port = _echo_server()
    mt_listener, mt_port = _echo_server()
    public = _free_port()
    demux = TcpDemux(public, http_port=http_port, mtproxy_port=mt_port)
    demux.start()
    try:
        with socket.create_connection(("127.0.0.1", public), timeout=5) as c:
            c.sendall(b"GET /ws HTTP/1.1\r\n\r\n")
            assert c.recv(4096).startswith(b"echo:GET /ws")
        with socket.create_connection(("127.0.0.1", public), timeout=5) as c:
            c.sendall(b"\x16\x03\x01\x00\x2ahello")
            assert c.recv(4096).startswith(b"echo:\x16\x03\x01")
    finally:
        demux.stop()
        http_listener.close()
        mt_listener.close()
