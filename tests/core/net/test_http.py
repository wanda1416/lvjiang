"""core.net.http 的 Happy Eyeballs 与 Keep-Alive 连接复用单测。"""
from __future__ import annotations

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import error as urlerror
from urllib import request as urlrequest

import pytest

from lvjiang.core.net import http as net_http


class _KeepAliveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    client_ports: set[int] = set()
    lock = threading.Lock()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        with self.lock:
            self.client_ports.add(self.client_address[1])
        if self.path == "/error":
            body = b'{"error":"bad_request"}'
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = f"ok:{self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        payload = self.rfile.read(length) if length else b""
        with self.lock:
            self.client_ports.add(self.client_address[1])
        body = b"echo:" + payload
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def local_http_server():
    _KeepAliveHandler.client_ports = set()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    net_http.clear_connection_pool()
    net_http.clear_family_preference()
    try:
        yield f"http://127.0.0.1:{port}", port
    finally:
        net_http.clear_connection_pool()
        net_http.clear_family_preference()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_interleave_addrinfos_alternates_families() -> None:
    v6_a = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0))
    v6_b = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::2", 443, 0, 0))
    v4_a = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))
    v4_b = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("2.2.2.2", 443))

    ordered = net_http._interleave_addrinfos([v6_a, v6_b, v4_a, v4_b], None)
    assert ordered == [v6_a, v4_a, v6_b, v4_b]


def test_interleave_addrinfos_respects_preferred_family() -> None:
    v6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0))
    v4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))

    assert net_http._interleave_addrinfos([v6, v4], socket.AF_INET) == [v4, v6]
    assert net_http._interleave_addrinfos([v4, v6], socket.AF_INET6) == [v6, v4]


def test_happy_eyeballs_falls_back_and_caches_family(monkeypatch: pytest.MonkeyPatch) -> None:
    net_http.clear_family_preference()
    # 准备一个已关闭端口（触发连接拒绝）和一个本地监听端口（成功建连）。
    dead_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    dead_sock.bind(("127.0.0.1", 0))
    dead_port = dead_sock.getsockname()[1]
    dead_sock.close()

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    live_port = listener.getsockname()[1]

    fake_infos = [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", dead_port)),
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", live_port)),
    ]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: fake_infos)
    monkeypatch.setattr(net_http, "_STAGGER_DELAY_S", 0.05)

    try:
        sock = net_http.happy_eyeballs_connect(("example.invalid", live_port), timeout=3.0)
        try:
            assert sock.getpeername() == ("127.0.0.1", live_port)
            assert net_http._get_preferred_family("example.invalid", live_port) == socket.AF_INET
        finally:
            sock.close()
    finally:
        listener.close()
        net_http.clear_family_preference()


def test_open_bytes_reuses_keep_alive_connection(local_http_server: tuple[str, int]) -> None:
    base_url, _ = local_http_server
    req1 = urlrequest.Request(f"{base_url}/first", method="GET")
    req2 = urlrequest.Request(f"{base_url}/second", data=b"hello", method="POST")

    assert net_http.open_bytes(req1, timeout=5.0) == b"ok:/first"
    assert net_http.open_bytes(req2, timeout=5.0) == b"echo:hello"
    assert len(_KeepAliveHandler.client_ports) == 1


def test_open_bytes_recovers_from_stale_pooled_connection(
    local_http_server: tuple[str, int],
) -> None:
    base_url, port = local_http_server
    req1 = urlrequest.Request(f"{base_url}/one", method="GET")
    assert net_http.open_bytes(req1, timeout=5.0) == b"ok:/one"
    assert len(_KeepAliveHandler.client_ports) == 1

    # 模拟服务端静默关闭空闲连接
    key = ("http", "127.0.0.1", port)
    with net_http._POOL._lock:
        pooled = net_http._POOL._idle.get(key)
        assert pooled
        conn = pooled[-1][0]
        assert conn.sock is not None
        conn.sock.close()

    req2 = urlrequest.Request(f"{base_url}/two", method="GET")
    assert net_http.open_bytes(req2, timeout=5.0) == b"ok:/two"
    assert len(_KeepAliveHandler.client_ports) == 2


def test_open_bytes_without_reuse_uses_fresh_connection(
    local_http_server: tuple[str, int],
) -> None:
    base_url, _ = local_http_server
    req1 = urlrequest.Request(f"{base_url}/a", method="GET")
    req2 = urlrequest.Request(f"{base_url}/b", method="GET")

    assert net_http.open_bytes(req1, timeout=5.0, reuse_connection=False) == b"ok:/a"
    assert net_http.open_bytes(req2, timeout=5.0, reuse_connection=False) == b"ok:/b"
    assert len(_KeepAliveHandler.client_ports) == 2


def test_open_bytes_raises_http_error_with_readable_body(
    local_http_server: tuple[str, int],
) -> None:
    base_url, _ = local_http_server
    req = urlrequest.Request(f"{base_url}/error", method="GET")

    with pytest.raises(urlerror.HTTPError) as exc_info:
        net_http.open_bytes(req, timeout=5.0)
    assert exc_info.value.code == 400
    assert exc_info.value.read() == b'{"error":"bad_request"}'


def test_open_bytes_respects_max_bytes_and_urlopen_works(
    local_http_server: tuple[str, int],
) -> None:
    base_url, _ = local_http_server
    req = urlrequest.Request(f"{base_url}/abcdef", method="GET")
    assert net_http.open_bytes(req, timeout=5.0, max_bytes=4) == b"ok:/"

    with net_http.urlopen(f"{base_url}/via-urlopen", timeout=5.0) as resp:
        assert resp.read() == b"ok:/via-urlopen"
