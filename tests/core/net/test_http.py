"""core.net 传输层测试：httpx 统一栈下的 Keep-Alive、重定向、TLS 与 Happy Eyeballs 注入。"""
from __future__ import annotations

import datetime
import ipaddress
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import error as urlerror
from urllib import request as urlrequest

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from lvjiang.core.net import http as net_http


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    client_ports: set[int] = set()
    seen_authorization: list[str | None] = []
    lock = threading.Lock()
    redirect_to: str = ""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _record(self) -> None:
        with self.lock:
            self.client_ports.add(self.client_address[1])
            self.seen_authorization.append(self.headers.get("Authorization"))

    def _send(self, status: int, body: bytes = b"", *, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self._record()
        if self.path == "/redirect":
            self._send(302, b"", headers={"Location": "/final"})
            return
        if self.path == "/cross-origin":
            self._send(302, b"", headers={"Location": _Handler.redirect_to})
            return
        if self.path == "/not-modified":
            self._send(304)
            return
        if self.path == "/error":
            self._send(400, b'{"error":"bad_request"}')
            return
        self._send(200, f"ok:{self.path}".encode())


class _Server:
    def __init__(self, tls: bool = False, cert: tuple[str, str] | None = None) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        if tls:
            assert cert is not None
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert[0], cert[1])
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.scheme = "https" if tls else "http"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_Server":
        self.thread.start()
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        return False


@pytest.fixture(autouse=True)
def _reset_transport_state():
    _Handler.client_ports = set()
    _Handler.seen_authorization = []
    _Handler.redirect_to = ""
    net_http.clear_connection_pool()
    net_http.clear_family_preference()
    yield
    net_http.clear_connection_pool()
    net_http.clear_family_preference()


def _self_signed(tmp_path) -> tuple[str, str]:
    """生成 127.0.0.1 的自签证书（仅用于本地 TLS 用例）。"""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "server.crt"
    key_path = tmp_path / "server.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return str(cert_path), str(key_path)


# ── Happy Eyeballs 原语 ────────────────────────────────────────────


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


def test_httpx_transport_uses_happy_eyeballs_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """请求真正经过自定义 network backend，而不是 httpx 默认的 create_connection。"""
    calls: list[tuple[str, int]] = []
    original = net_http.happy_eyeballs_connect

    def counting(address, timeout=None, source_address=None, **kwargs):
        calls.append(address)
        return original(address, timeout, source_address, **kwargs)

    monkeypatch.setattr(net_http, "happy_eyeballs_connect", counting)
    with _Server() as server:
        assert net_http.open_bytes(urlrequest.Request(f"{server.scheme}://127.0.0.1:{server.port}/x"),
                                   timeout=5.0) == b"ok:/x"
    assert calls == [("127.0.0.1", server.port)]


# ── httpx 统一栈：Keep-Alive / 错误口径 / 重定向 ──────────────────


def test_keepalive_connection_is_reused() -> None:
    with _Server() as server:
        base = f"{server.scheme}://127.0.0.1:{server.port}"
        assert net_http.open_bytes(urlrequest.Request(f"{base}/first"), timeout=5.0) == b"ok:/first"
        assert net_http.open_bytes(urlrequest.Request(f"{base}/second"), timeout=5.0) == b"ok:/second"
    assert len(_Handler.client_ports) == 1


def test_error_response_raises_http_error_with_readable_body() -> None:
    with _Server() as server:
        request = urlrequest.Request(f"{server.scheme}://127.0.0.1:{server.port}/error")
        with pytest.raises(urlerror.HTTPError) as info:
            net_http.open_bytes(request, timeout=5.0)
    assert info.value.code == 400
    assert info.value.read() == b'{"error":"bad_request"}'


def test_max_bytes_is_respected() -> None:
    with _Server() as server:
        request = urlrequest.Request(f"{server.scheme}://127.0.0.1:{server.port}/abcdef")
        assert net_http.open_bytes(request, timeout=5.0, max_bytes=4) == b"ok:/"


def test_redirect_is_followed_and_final_url_is_exposed() -> None:
    with _Server() as server:
        base = f"{server.scheme}://127.0.0.1:{server.port}"
        assert net_http.open_bytes(urlrequest.Request(f"{base}/redirect"), timeout=5.0) == b"ok:/final"
        with net_http.urlopen(f"{base}/redirect", timeout=5.0) as response:
            assert response.status == 200
            assert response.geturl().endswith("/final")
            assert response.read() == b"ok:/final"


def test_cross_origin_redirect_strips_authorization() -> None:
    with _Server() as target, _Server() as origin:
        _Handler.redirect_to = f"{target.scheme}://127.0.0.1:{target.port}/final"
        request = urlrequest.Request(
            f"{origin.scheme}://127.0.0.1:{origin.port}/cross-origin",
            headers={"Authorization": "Bearer secret-token"},
        )
        assert net_http.open_bytes(request, timeout=5.0) == b"ok:/final"
    assert _Handler.seen_authorization[0] == "Bearer secret-token"
    assert _Handler.seen_authorization[-1] is None


def test_not_modified_and_unfollowed_redirect_raise_http_error() -> None:
    with _Server() as server:
        base = f"{server.scheme}://127.0.0.1:{server.port}"
        # 304 必须走 HTTPError：公告/在线配置靠它判定「未修改」。
        with pytest.raises(urlerror.HTTPError) as not_modified:
            net_http.open_bytes(urlrequest.Request(f"{base}/not-modified"), timeout=5.0)
        assert not_modified.value.code == 304
        # 内容服务等场景显式禁用跟随：3xx 也是 HTTPError。
        with pytest.raises(urlerror.HTTPError) as redirect:
            net_http.open_bytes(
                urlrequest.Request(f"{base}/redirect"), timeout=5.0, follow_redirects=False,
            )
        assert redirect.value.code == 302


# ── TLS：注入自签 CA，且默认上下文必须严格校验 ─────────────────────


def test_https_uses_injected_context_and_reuses_connection(tmp_path) -> None:
    cert, key = _self_signed(tmp_path)
    context = ssl.create_default_context(cafile=cert)
    with _Server(tls=True, cert=(cert, key)) as server:
        url = f"https://127.0.0.1:{server.port}/secure"
        assert net_http.open_bytes(urlrequest.Request(url), timeout=5.0, ssl_context=context) == b"ok:/secure"
        assert net_http.open_bytes(urlrequest.Request(url), timeout=5.0, ssl_context=context) == b"ok:/secure"
    assert len(_Handler.client_ports) == 1


def test_https_rejects_untrusted_certificate(tmp_path) -> None:
    cert, key = _self_signed(tmp_path)
    with _Server(tls=True, cert=(cert, key)) as server:
        url = f"https://127.0.0.1:{server.port}/secure"
        with pytest.raises(urlerror.URLError):
            net_http.open_bytes(urlrequest.Request(url), timeout=5.0)
