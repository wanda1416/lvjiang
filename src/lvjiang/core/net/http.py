"""纯 Python Happy Eyeballs (RFC 8305) 与 Keep-Alive 连接复用传输层。

解决两类常见网络慢点（零第三方依赖，桌面端与 Android Chaquopy 通用）：
1. **IPv6 黑洞 / 代理 TUN Fake-IP 超时回退**：Python 标准库
   ``socket.create_connection`` 串行逐个尝试 DNS 结果，IPv6 排在前面且不可达时
   每次请求都要白等完整超时（8～30 秒）才回退 IPv4。本模块按 RFC 8305 交错
   并发建连（250ms 错峰），并短期记忆胜出的地址族；
2. **同域名短连接重复握手**：登录与一轮同步会连续请求同一域名多次，本模块为
   直连 HTTPS/HTTP 维护线程安全的 Keep-Alive 空闲连接池，减少重复 TCP+TLS 握手。
"""
from __future__ import annotations

import errno
import http.client
import io
import selectors
import socket
import ssl
import threading
import time
from typing import Any
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

#: Happy Eyeballs 错峰拉起下一地址的间隔（RFC 8305 推荐 250ms）。
_STAGGER_DELAY_S = 0.25
#: 胜出地址族的短期记忆时长（秒）；网络切换后最多 5 分钟自动重新探测。
_FAMILY_CACHE_TTL_S = 300.0
#: 单主机最大空闲 Keep-Alive 连接数与空闲过期时间。
_MAX_IDLE_PER_HOST = 4
_IDLE_TTL_S = 45.0

_FAMILY_LOCK = threading.Lock()
_FAMILY_PREFERENCE: dict[tuple[str, int], tuple[int, float]] = {}

_SSL_LOCK = threading.Lock()
_DEFAULT_SSL_CONTEXT: ssl.SSLContext | None = None

_RECOVERABLE_REUSE_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


def _get_default_ssl_context() -> ssl.SSLContext:
    global _DEFAULT_SSL_CONTEXT
    with _SSL_LOCK:
        if _DEFAULT_SSL_CONTEXT is None:
            _DEFAULT_SSL_CONTEXT = ssl.create_default_context()
        return _DEFAULT_SSL_CONTEXT


def clear_family_preference() -> None:
    """清空地址族偏好缓存（供测试或网络切换后重置）。"""
    with _FAMILY_LOCK:
        _FAMILY_PREFERENCE.clear()


def _get_preferred_family(host: str, port: int) -> int | None:
    now = time.monotonic()
    with _FAMILY_LOCK:
        entry = _FAMILY_PREFERENCE.get((host, port))
        if entry is None:
            return None
        family, expires_at = entry
        if now >= expires_at:
            _FAMILY_PREFERENCE.pop((host, port), None)
            return None
        return family


def _remember_family(host: str, port: int, family: int) -> None:
    with _FAMILY_LOCK:
        _FAMILY_PREFERENCE[(host, port)] = (family, time.monotonic() + _FAMILY_CACHE_TTL_S)


def _interleave_addrinfos(
    infos: list[tuple[Any, ...]],
    preferred_family: int | None,
) -> list[tuple[Any, ...]]:
    """按地址族交错排序；命中偏好缓存时将该族排在最前。"""
    if len(infos) <= 1:
        return list(infos)

    v6 = [info for info in infos if info[0] == socket.AF_INET6]
    v4 = [info for info in infos if info[0] == socket.AF_INET]
    other = [info for info in infos if info[0] not in (socket.AF_INET6, socket.AF_INET)]

    if preferred_family == socket.AF_INET and v4:
        return v4 + v6 + other
    if preferred_family == socket.AF_INET6 and v6:
        return v6 + v4 + other

    first, second = (v6, v4) if infos[0][0] == socket.AF_INET6 else (v4, v6)
    ordered: list[tuple[Any, ...]] = []
    for idx in range(max(len(first), len(second))):
        if idx < len(first):
            ordered.append(first[idx])
        if idx < len(second):
            ordered.append(second[idx])
    ordered.extend(other)
    return ordered


def _connect_error_code(sock: socket.socket) -> int:
    try:
        return int(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR))
    except OSError as exc:
        return exc.errno or errno.ECONNREFUSED


def _close_quietly(sock: socket.socket) -> None:
    try:
        sock.close()
    except OSError:
        pass


def happy_eyeballs_connect(
    address: tuple[str, int],
    timeout: float | None = socket._GLOBAL_DEFAULT_TIMEOUT,  # type: ignore[attr-defined]
    source_address: tuple[str, int] | None = None,
    *,
    stagger_delay: float = _STAGGER_DELAY_S,
) -> socket.socket:
    """RFC 8305 风格的交错并发 TCP 建连，兼容 ``socket.create_connection`` 签名。"""
    host, port = address
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"getaddrinfo returns an empty list for {host}:{port}")

    preferred = _get_preferred_family(host, port)
    candidates = _interleave_addrinfos(infos, preferred)

    eff_timeout: float | None
    if timeout is socket._GLOBAL_DEFAULT_TIMEOUT:  # type: ignore[attr-defined]
        eff_timeout = socket.getdefaulttimeout()
    else:
        eff_timeout = timeout

    if len(candidates) == 1:
        af, socktype, proto, _canon, sa = candidates[0]
        sock = socket.socket(af, socktype, proto)
        try:
            if eff_timeout is not None:
                sock.settimeout(eff_timeout)
            if source_address is not None:
                sock.bind(source_address)
            sock.connect(sa)
            _remember_family(host, port, int(af))
            return sock
        except OSError:
            _close_quietly(sock)
            raise

    deadline = (
        time.monotonic() + eff_timeout
        if eff_timeout is not None
        else None
    )
    selector = selectors.DefaultSelector()
    pending: dict[socket.socket, int] = {}
    next_idx = 0
    last_error: OSError | None = None
    next_attempt_at = time.monotonic()

    def _start_next() -> socket.socket | None:
        nonlocal next_idx, last_error, next_attempt_at
        while next_idx < len(candidates):
            af, socktype, proto, _canon, sa = candidates[next_idx]
            next_idx += 1
            sock = socket.socket(af, socktype, proto)
            try:
                sock.setblocking(False)
                if source_address is not None:
                    sock.bind(source_address)
                err = sock.connect_ex(sa)
                if err == 0:
                    sock.setblocking(True)
                    if eff_timeout is not None:
                        sock.settimeout(eff_timeout)
                    _remember_family(host, port, int(af))
                    return sock
                if err in (
                    errno.EINPROGRESS,
                    errno.EWOULDBLOCK,
                    errno.EAGAIN,
                    10035,  # Windows WSAEWOULDBLOCK
                    10036,  # Windows WSAEINPROGRESS
                ):
                    pending[sock] = int(af)
                    selector.register(sock, selectors.EVENT_WRITE)
                    next_attempt_at = time.monotonic() + stagger_delay
                    return None
                last_error = OSError(err, f"connect failed ({err})")
                _close_quietly(sock)
            except OSError as exc:
                last_error = exc
                _close_quietly(sock)
        return None

    try:
        while True:
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                raise TimeoutError(f"timed out connecting to {host}:{port}")

            if next_idx < len(candidates) and (not pending or now >= next_attempt_at):
                winner = _start_next()
                if winner is not None:
                    return winner

            if not pending and next_idx >= len(candidates):
                break

            wait_s: float | None = None
            if deadline is not None:
                wait_s = max(0.0, deadline - time.monotonic())
            if next_idx < len(candidates):
                until_next = max(0.0, next_attempt_at - time.monotonic())
                wait_s = until_next if wait_s is None else min(wait_s, until_next)

            events = selector.select(timeout=wait_s)
            for key, _mask in events:
                ready_sock = key.fileobj
                if not isinstance(ready_sock, socket.socket):
                    continue
                selector.unregister(ready_sock)
                af = pending.pop(ready_sock)
                err = _connect_error_code(ready_sock)
                if err == 0:
                    ready_sock.setblocking(True)
                    if eff_timeout is not None:
                        ready_sock.settimeout(eff_timeout)
                    _remember_family(host, port, af)
                    return ready_sock
                last_error = OSError(err, f"connect failed ({err})")
                _close_quietly(ready_sock)

        if last_error is not None:
            raise last_error
        raise OSError(f"unable to connect to {host}:{port}")
    finally:
        for sock in list(pending):
            try:
                selector.unregister(sock)
            except (KeyError, ValueError):
                pass
            _close_quietly(sock)
        selector.close()


class _HappyHTTPConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        self.sock = happy_eyeballs_connect(
            (self.host, self.port),
            self.timeout,
            self.source_address,  # type: ignore[attr-defined]
        )
        if self._tunnel_host:  # type: ignore[attr-defined]
            self._tunnel()  # type: ignore[attr-defined]


class _HappyHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        timeout: float | None = socket._GLOBAL_DEFAULT_TIMEOUT,  # type: ignore[attr-defined]
        source_address: tuple[str, int] | None = None,
        context: ssl.SSLContext | None = None,
        **kwargs: Any,
    ) -> None:
        ssl_context = context or _get_default_ssl_context()
        self._ssl_context = ssl_context
        super().__init__(
            host,
            port=port,
            timeout=timeout,
            source_address=source_address,
            context=ssl_context,
            **kwargs,
        )

    def connect(self) -> None:
        raw_sock = happy_eyeballs_connect(
            (self.host, self.port),
            self.timeout,
            self.source_address,  # type: ignore[attr-defined]
        )
        server_hostname = self.host
        tunnel_host: str | None = self._tunnel_host  # type: ignore[attr-defined]
        if tunnel_host:
            self.sock = raw_sock
            self._tunnel()  # type: ignore[attr-defined]
            server_hostname = tunnel_host
        try:
            self.sock = self._ssl_context.wrap_socket(
                raw_sock, server_hostname=server_hostname,
            )
        except Exception:
            _close_quietly(raw_sock)
            raise
class _HappyHTTPHandler(urlrequest.HTTPHandler):
    def http_open(self, req: urlrequest.Request) -> http.client.HTTPResponse:
        return self.do_open(_HappyHTTPConnection, req)


class _HappyHTTPSHandler(urlrequest.HTTPSHandler):
    def __init__(self, context: ssl.SSLContext | None = None) -> None:
        ssl_context = context or _get_default_ssl_context()
        self._ssl_context = ssl_context
        super().__init__(context=ssl_context)

    def https_open(self, req: urlrequest.Request) -> http.client.HTTPResponse:
        return self.do_open(
            _HappyHTTPSConnection,  # type: ignore[arg-type]
            req,
            context=self._ssl_context,
        )

def build_http_opener(
    *handlers: urlrequest.BaseHandler | type[urlrequest.BaseHandler],
) -> urlrequest.OpenerDirector:
    """构建启用 Happy Eyeballs 的 ``urllib`` OpenerDirector。"""
    return urlrequest.build_opener(
        _HappyHTTPHandler(),
        _HappyHTTPSHandler(),
        *handlers,
    )


def urlopen(
    url: str | urlrequest.Request,
    data: bytes | None = None,
    timeout: float | None = socket._GLOBAL_DEFAULT_TIMEOUT,  # type: ignore[attr-defined]
) -> Any:
    """启用 Happy Eyeballs 的 ``urllib.request.urlopen`` 替代入口。"""
    opener = build_http_opener()
    if timeout is socket._GLOBAL_DEFAULT_TIMEOUT:  # type: ignore[attr-defined]
        return opener.open(url, data=data)
    return opener.open(url, data=data, timeout=timeout)


class _ConnectionPool:
    """线程安全的同主机 HTTP/HTTPS Keep-Alive 空闲连接池。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle: dict[
            tuple[str, str, int],
            list[tuple[http.client.HTTPConnection, float]],
        ] = {}

    def acquire(
        self,
        scheme: str,
        host: str,
        port: int,
        timeout: float,
    ) -> tuple[http.client.HTTPConnection, bool]:
        """返回一个 ``(conn, reused)``；优先复用未过期的空闲连接。"""
        key = (scheme, host, port)
        now = time.monotonic()
        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                conn, idle_since = bucket.pop()
                if now - idle_since <= _IDLE_TTL_S and conn.sock is not None:
                    conn.timeout = timeout
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        self._close_conn(conn)
                        continue
                    return conn, True
                self._close_conn(conn)
        return self._new_connection(scheme, host, port, timeout), False

    def release(
        self,
        scheme: str,
        host: str,
        port: int,
        conn: http.client.HTTPConnection,
    ) -> None:
        if conn.sock is None:
            self._close_conn(conn)
            return
        key = (scheme, host, port)
        now = time.monotonic()
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) >= _MAX_IDLE_PER_HOST:
                old, _ts = bucket.pop(0)
                self._close_conn(old)
            bucket.append((conn, now))

    def clear(self) -> None:
        with self._lock:
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for conn, _ts in bucket:
                self._close_conn(conn)

    @staticmethod
    def _new_connection(
        scheme: str,
        host: str,
        port: int,
        timeout: float,
    ) -> http.client.HTTPConnection:
        if scheme == "https":
            return _HappyHTTPSConnection(host, port, timeout=timeout)
        return _HappyHTTPConnection(host, port, timeout=timeout)

    @staticmethod
    def _close_conn(conn: http.client.HTTPConnection) -> None:
        try:
            conn.close()
        except OSError:
            pass


_POOL = _ConnectionPool()


def clear_connection_pool() -> None:
    """关闭并清空所有 Keep-Alive 空闲连接。"""
    _POOL.clear()


def _uses_proxy(scheme: str, host: str) -> bool:
    proxies = urlrequest.getproxies()
    if scheme not in proxies:
        return False
    return not urlrequest.proxy_bypass(host)


def _merge_headers(req: urlrequest.Request) -> dict[str, str]:
    headers: dict[str, str] = {}
    for k, v in req.header_items():
        headers[k] = v
    has_conn = any(k.lower() == "connection" for k in headers)
    if not has_conn:
        headers["Connection"] = "keep-alive"
    return headers


def _read_bounded(resp: http.client.HTTPResponse, max_bytes: int | None) -> bytes:
    if max_bytes is None:
        return resp.read()
    return resp.read(max_bytes)


def _consume_remaining(resp: http.client.HTTPResponse) -> bool:
    """确认响应体已读完（确保连接可安全归还 Keep-Alive 池）。"""
    if resp.will_close:
        return False
    if resp.isclosed():
        return True
    try:
        # 若调用方用 max_bytes 截断了响应且仍有余量，直接关闭连接不复池
        extra = resp.read(1)
        return extra == b"" and resp.isclosed()
    except OSError:
        return False


def open_bytes(
    req: urlrequest.Request,
    *,
    timeout: float = 15.0,
    max_bytes: int | None = None,
    reuse_connection: bool = True,
) -> bytes:
    """发送 ``urllib.request.Request`` 并返回响应字节，启用 Happy Eyeballs + Keep-Alive。

    异常口径与 ``urllib.request.urlopen`` 保持一致：
    - 4xx/5xx 抛出 ``urllib.error.HTTPError``（携带可读 body）；
    - 网络/TLS/建连失败抛出 ``urllib.error.URLError`` / ``TimeoutError``。
    """
    parsed = urlparse.urlsplit(req.full_url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    if scheme not in ("http", "https") or not host or _uses_proxy(scheme, host):
        with build_http_opener().open(req, timeout=timeout) as response:
            return _read_bounded(response, max_bytes)

    port = parsed.port or (443 if scheme == "https" else 80)
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    method = req.get_method()
    body: Any = req.data
    headers = _merge_headers(req)

    for attempt in range(2):
        if reuse_connection and attempt == 0:
            conn, reused = _POOL.acquire(scheme, host, port, timeout)
        else:
            conn = _POOL._new_connection(scheme, host, port, timeout)
            reused = False

        try:
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
            raw = _read_bounded(resp, max_bytes)
            reusable = reuse_connection and _consume_remaining(resp)
            if reusable:
                _POOL.release(scheme, host, port, conn)
            else:
                _POOL._close_conn(conn)
        except _RECOVERABLE_REUSE_ERRORS:
            _POOL._close_conn(conn)
            if reused and attempt == 0:
                # 复用的空闲连接被服务端提前关闭：立即换新连接重发一次
                continue
            raise
        except TimeoutError:
            _POOL._close_conn(conn)
            raise
        except OSError as exc:
            _POOL._close_conn(conn)
            raise urlerror.URLError(exc) from exc

        if resp.status >= 400:
            raise urlerror.HTTPError(
                req.full_url,
                resp.status,
                resp.reason,
                resp.headers,
                io.BytesIO(raw),
            )
        return raw

    raise urlerror.URLError("connection retry exhausted")
