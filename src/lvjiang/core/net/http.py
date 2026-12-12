"""统一 HTTP 传输层：httpx 负责协议，Happy Eyeballs 经 httpcore 的 network_backend 注入。

只自研一件事：``happy_eyeballs_connect``（RFC 8305 交错建连）。httpx 的同步后端
``httpcore._backends.sync.SyncBackend`` 走 ``socket.create_connection``——按 DNS 顺序
串行试地址，IPv6 黑洞/代理 TUN Fake-IP 场景下每个不可达地址都要等满 socket 超时才回退
IPv4，首次连接因此可能拖到几十秒。httpcore 的 ``ConnectionPool``/``HTTPProxy`` 公开
接受 ``network_backend``，本模块据此把交错建连接进 httpx，其余能力（连接池、代理、
超时、重定向、跨域剥离 Authorization）全部交给 httpx。

对外仍保留 ``urlopen`` / ``open_bytes`` 两个入口与 ``urllib.error`` 异常口径，
调用方（账号、同步、反馈、公告、在线配置、二维码、遥测、APK 校验和）无需改动。
"""
from __future__ import annotations

import errno
import io
import select
import selectors
import socket
import ssl
import threading
import time
from collections.abc import Iterator
from typing import Any, cast
from urllib import error as urlerror
from urllib import request as urlrequest

import httpcore
import httpx

#: Happy Eyeballs 错峰拉起下一地址的间隔（RFC 8305 推荐 250ms）。
_STAGGER_DELAY_S = 0.25
#: 胜出地址族的短期记忆时长（秒）；网络切换后最多 5 分钟自动重新探测。
_FAMILY_CACHE_TTL_S = 300.0
#: Keep-Alive 空闲连接上限与空闲过期时间（与 httpx 默认量级一致，显式写死便于诊断）。
_MAX_KEEPALIVE_PER_HOST = 4
_KEEPALIVE_EXPIRY_S = 45.0
#: 单次读取的错误响应体上限：与调用方 ``HTTPError.read(65_536)`` 的口径一致。
_ERROR_BODY_LIMIT = 65_536

_FAMILY_LOCK = threading.Lock()
_FAMILY_PREFERENCE: dict[tuple[str, int], tuple[int, float]] = {}

_SSL_LOCK = threading.Lock()
_DEFAULT_SSL_CONTEXT: ssl.SSLContext | None = None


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


class _HappyStream:
    """httpcore ``NetworkStream`` 协议的最小实现（read/write/start_tls/extra_info）。

    只包 socket，不碰协议：TLS 升级、连接池与报文处理都在 httpcore/httpx 内完成。
    """

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        self._sock.settimeout(timeout)
        try:
            return self._sock.recv(max_bytes)
        except TimeoutError as exc:
            raise httpcore.ReadTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore.ReadError(str(exc)) from exc

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if not buffer:
            return
        self._sock.settimeout(timeout)
        try:
            view = memoryview(buffer)
            while view:
                sent = self._sock.send(view)
                view = view[sent:]
        except TimeoutError as exc:
            raise httpcore.WriteTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore.WriteError(str(exc)) from exc

    def close(self) -> None:
        _close_quietly(self._sock)

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> "_HappyStream":
        self._sock.settimeout(timeout)
        try:
            sock = ssl_context.wrap_socket(self._sock, server_hostname=server_hostname)
        except TimeoutError as exc:
            self.close()
            raise httpcore.ConnectTimeout(str(exc)) from exc
        except OSError as exc:
            self.close()
            raise httpcore.ConnectError(str(exc)) from exc
        return _HappyStream(sock)

    def get_extra_info(self, info: str) -> Any:
        if info == "ssl_object" and isinstance(self._sock, ssl.SSLSocket):
            return self._sock._sslobj  # type: ignore[attr-defined]
        if info == "client_addr":
            return self._sock.getsockname()
        if info == "server_addr":
            return self._sock.getpeername()
        if info == "socket":
            return self._sock
        if info == "is_readable":
            try:
                readable, _, _ = select.select([self._sock], [], [], 0)
            except (OSError, ValueError):
                return False
            return bool(readable)
        return None


class _HappyBackend:
    """httpcore 同步 network backend：建连换成 Happy Eyeballs，其余交给 ``_HappyStream``。"""

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> _HappyStream:
        source = None if local_address is None else (local_address, 0)
        try:
            sock = happy_eyeballs_connect((host, port), timeout, source)
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore.ConnectError(str(exc)) from exc
        try:
            for option in socket_options or ():
                sock.setsockopt(*option)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            _close_quietly(sock)
            raise
        return _HappyStream(sock)

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> _HappyStream:
        # 客户端只走 TCP；Unix socket 留给调用方按需扩展。
        raise httpcore.ConnectError("unix socket 未启用")

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class _HappyTransport(httpx.HTTPTransport):
    """直连传输：与 ``httpx.HTTPTransport`` 同构，连接池注入 Happy Eyeballs backend。

    httpx 0.28 未把 ``network_backend`` 透出到 ``HTTPTransport``，因此构造完同一份
    SSL 上下文与 limits 后重建连接池；不使用任何 httpx 私有属性。
    """

    def __init__(self, *, context: ssl.SSLContext, limits: httpx.Limits) -> None:
        super().__init__(verify=context, limits=limits, trust_env=False)
        self._pool.close()
        self._pool = httpcore.ConnectionPool(
            ssl_context=context,
            # httpcore 的 NetworkBackend 协议在本模块用鸭子类型实现（见 _HappyBackend），
            # 协议类本身不对外导出，故此处不再做静态校验。
            network_backend=cast(Any, _HappyBackend()),
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
        )


def _proxy_for(url: httpx.URL) -> str | None:
    """按环境代理配置决定该请求是否走代理（语义等同原 urllib 回退分支）。"""
    proxies = urlrequest.getproxies()
    scheme = url.scheme
    if scheme not in proxies:
        return None
    host = url.host or ""
    try:
        bypassed = urlrequest.proxy_bypass(host)
    except OSError:
        bypassed = False
    return None if bypassed else proxies[scheme]


class _RoutingTransport(httpx.BaseTransport):
    """直连走 Happy Eyeballs，命中环境代理时交给 httpx 的代理传输（隧道/TLS 由它负责）。"""

    def __init__(self, *, context: ssl.SSLContext, limits: httpx.Limits) -> None:
        self._context = context
        self._limits = limits
        self._direct = _HappyTransport(context=context, limits=limits)
        self._proxied: dict[str, httpx.HTTPTransport] = {}

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        proxy = _proxy_for(request.url)
        if proxy is None:
            return self._direct.handle_request(request)
        transport = self._proxied.get(proxy)
        if transport is None:
            transport = httpx.HTTPTransport(proxy=proxy, verify=self._context)
            self._proxied[proxy] = transport
        return transport.handle_request(request)

    def close(self) -> None:
        self._direct.close()
        for transport in self._proxied.values():
            transport.close()
        self._proxied.clear()


_LIMITS = httpx.Limits(
    max_keepalive_connections=_MAX_KEEPALIVE_PER_HOST,
    keepalive_expiry=_KEEPALIVE_EXPIRY_S,
)
_CLIENTS: dict[int, tuple[ssl.SSLContext, httpx.Client]] = {}
_CLIENT_LOCK = threading.Lock()


def _default_context() -> ssl.SSLContext:
    global _DEFAULT_SSL_CONTEXT
    with _SSL_LOCK:
        if _DEFAULT_SSL_CONTEXT is None:
            _DEFAULT_SSL_CONTEXT = ssl.create_default_context()
        return _DEFAULT_SSL_CONTEXT


def _client_for(context: ssl.SSLContext | None) -> httpx.Client:
    """按 SSL 上下文取（并缓存）客户端；生产只用默认上下文，测试可注入自签 CA。"""
    ctx = context or _default_context()
    key = id(ctx)
    stale: httpx.Client | None = None
    with _CLIENT_LOCK:
        entry = _CLIENTS.get(key)
        if entry is not None and entry[0] is ctx:
            return entry[1]
        if entry is not None:
            stale = entry[1]
        client = httpx.Client(
            transport=_RoutingTransport(context=ctx, limits=_LIMITS),
            follow_redirects=True,
            timeout=None,
        )
        _CLIENTS[key] = (ctx, client)
    if stale is not None:
        stale.close()
    return client


def clear_connection_pool() -> None:
    """关闭并清空所有 Keep-Alive 空闲连接（测试与网络切换后重置用）。"""
    with _CLIENT_LOCK:
        clients = [entry[1] for entry in _CLIENTS.values()]
        _CLIENTS.clear()
    for client in clients:
        client.close()


def _timeout(value: float | None) -> httpx.Timeout:
    return httpx.Timeout(value)


def _to_httpx_request(request: urlrequest.Request) -> httpx.Request:
    headers = {key: value for key, value in request.header_items()}
    return httpx.Request(
        method=request.get_method(),
        url=request.full_url,
        headers=headers,
        # urllib 的 Request.data 联合类型比 httpx 的 content 宽（含只读流），
        # 本仓调用方只传 bytes。
        content=cast(bytes | None, request.data),
    )


def _read_limited(response: httpx.Response, max_bytes: int | None) -> bytes:
    """按上限读取响应体；上限用于 ``MAX + 1`` 式的超限探测。"""
    if max_bytes is None:
        return b"".join(response.iter_bytes())
    buffer = bytearray()
    for chunk in response.iter_bytes():
        buffer += chunk
        if len(buffer) >= max_bytes:
            return bytes(buffer[:max_bytes])
    return bytes(buffer)


def _http_error(response: httpx.Response, body: bytes) -> urlerror.HTTPError:
    # HTTPError 的 hdrs 形参声明为 email.message.Message；httpx.Headers 提供同样的
    # get/items 读取面，调用方只用 .get()。
    return urlerror.HTTPError(
        str(response.url),
        response.status_code,
        response.reason_phrase,
        cast(Any, response.headers),
        io.BytesIO(body),
    )


class _Response:
    """``urlopen`` 的返回值：保留 urllib 的 ``read/headers/status/geturl`` 口径。"""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response
        self._iterator: Iterator[bytes] | None = None
        self._buffer = b""
        self._closed = False

    @property
    def status(self) -> int:
        return self._response.status_code

    @property
    def headers(self) -> httpx.Headers:
        return self._response.headers

    def geturl(self) -> str:
        return str(self._response.url)

    def read(self, amt: int | None = None) -> bytes:
        try:
            if self._iterator is None:
                self._iterator = self._response.iter_bytes()
            if amt is None:
                parts = [self._buffer]
                self._buffer = b""
                parts.extend(self._iterator)
                return b"".join(parts)
            while len(self._buffer) < amt:
                try:
                    self._buffer += next(self._iterator)
                except StopIteration:
                    break
            chunk, self._buffer = self._buffer[:amt], self._buffer[amt:]
            return chunk
        except httpx.TimeoutException as exc:
            raise TimeoutError("timed out") from exc
        except httpx.RequestError as exc:
            raise urlerror.URLError(exc) from exc

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._response.close()

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def urlopen(
    url: str | urlrequest.Request,
    data: bytes | None = None,
    *,
    timeout: float | None = 15.0,
    follow_redirects: bool = True,
) -> _Response:
    """``urllib.request.urlopen`` 的替代入口；3xx/unfollowed 一律按 ``HTTPError`` 抛出。"""
    client = _client_for(None)
    if isinstance(url, urlrequest.Request):
        method = url.get_method()
        target = url.full_url
        headers = {key: value for key, value in url.header_items()}
        content: bytes | None = cast(bytes | None, url.data)
    else:
        method = "POST" if data is not None else "GET"
        target = url
        headers = None
        content = data
    request = client.build_request(
        method, target, headers=headers, content=content, timeout=_timeout(timeout),
    )
    try:
        response = client.send(request, stream=True, follow_redirects=follow_redirects)
    except httpx.TimeoutException as exc:
        raise TimeoutError("timed out") from exc
    except httpx.RequestError as exc:
        raise urlerror.URLError(exc) from exc
    if response.status_code >= 300:
        body = _read_limited(response, _ERROR_BODY_LIMIT)
        response.close()
        raise _http_error(response, body)
    return _Response(response)


def open_bytes(
    request: urlrequest.Request,
    *,
    timeout: float = 15.0,
    max_bytes: int | None = None,
    reuse_connection: bool = True,
    ssl_context: ssl.SSLContext | None = None,
    follow_redirects: bool = True,
) -> bytes:
    """发送 ``urllib.request.Request`` 并返回响应字节。

    异常口径与改造前一致：4xx/5xx（以及未跟随的 3xx）抛 ``urllib.error.HTTPError``
    且携带可读 body；超时抛 ``TimeoutError``；其它网络失败抛 ``URLError``。
    ``ssl_context`` 仅用于测试注入自签 CA，生产传 ``None`` 走系统信任库。
    """
    client = _client_for(ssl_context)
    prepared = _to_httpx_request(request)
    if not reuse_connection:
        prepared.headers["Connection"] = "close"
    try:
        with client.stream(
            prepared.method,
            prepared.url,
            headers=prepared.headers,
            content=prepared.content,
            timeout=_timeout(timeout),
            follow_redirects=follow_redirects,
        ) as response:
            if response.status_code >= 300:
                raise _http_error(response, _read_limited(response, _ERROR_BODY_LIMIT))
            return _read_limited(response, max_bytes)
    except httpx.TimeoutException as exc:
        raise TimeoutError("timed out") from exc
    except httpx.RequestError as exc:
        raise urlerror.URLError(exc) from exc


__all__ = [
    "clear_connection_pool",
    "clear_family_preference",
    "happy_eyeballs_connect",
    "open_bytes",
    "urlopen",
]
