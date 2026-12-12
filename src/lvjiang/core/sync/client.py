"""文档通道传输层：manifest / pull / push；409 冲突把服务端现行版带给调用方。"""
from __future__ import annotations

import json
from urllib import error as urlerror
from urllib import request as urlrequest

from ..account.service import ACCOUNT_SERVICE
from ..net.http import open_bytes

_USER_AGENT = "lvjiang-account-client"
_ORIG_BUILD_OPENER = urlrequest.build_opener

#: 服务端判定「这枚令牌不再被会话认」的两种码；遇到就换一枚再试一次。
_AUTH_RETRY_CODES = frozenset({"unauthorized", "token_expired"})


class SyncError(Exception):
    """文档通道请求失败；message 可直接展示。"""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


class SyncConflict(SyncError):
    """push 乐观锁冲突；remote 是服务端现行版（含 payload_base64）。"""

    def __init__(self, remote: dict):
        super().__init__("云端文档已被另一设备更新", code="conflict")
        self.remote = remote


def _fresh_token(stale: str) -> str:
    """把失效的 ``stale`` 换成一枚新 access 令牌；刷新不了返回空串。

    服务端 ``/api/refresh`` 是「单行会话 + 轮换令牌」，所以统一走会话的单飞
    刷新：别处已经刷新过就直接复用，不重复打接口把别人的令牌顶掉。
    """
    from ..account.service import AccountError, get_session

    try:
        return get_session().refresh_token_for(stale)
    except AccountError:
        return ""


def _request(method: str, route: str, data: dict | None, token: str, *,
             allow_refresh: bool = True) -> dict:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
        "Authorization": f"Bearer {token}",
        "X-Lvjiang-E2E-Docs": "1",
    }
    request = urlrequest.Request(
        ACCOUNT_SERVICE + route,
        data=None if data is None else json.dumps(data, ensure_ascii=False).encode("utf-8"),
        headers=headers, method=method)
    try:
        if urlrequest.build_opener is not _ORIG_BUILD_OPENER:
            with urlrequest.build_opener().open(request, timeout=30) as response:
                raw = response.read(32_000_000)
        else:
            raw = open_bytes(request, timeout=30, max_bytes=32_000_000)
    except urlerror.HTTPError as exc:
        try:
            details = json.loads(exc.read(32_000_000).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, OSError):
            details = {}
        if exc.code == 409 and isinstance(details, dict) and details.get("error") == "conflict":
            raise SyncConflict(details) from None
        code = details.get("error") if isinstance(details, dict) and isinstance(details.get("error"), str) else ""
        if exc.code == 426 and not code:
            # 与 account/transport.py 的 http_error 保持同一口径：426 = 服务端要求
            # 升级客户端。本仓库的服务端一定带 error 字段，但边缘代理/网关转发
            # 的状态码可能没有 body——此时也要给出「请升级客户端」而不是裸 HTTP 码。
            code = "client_upgrade_required"
        if code in ("account_disabled", "device_revoked"):
            from ..account.service import get_session

            message = get_session().mark_auth_rejected(code)
            raise SyncError(message, code=code) from None
        # 令牌被判失效：同一进程里可能刚被别处刷新轮换过，换一枚再试一次。只重试
        # 一次，再失败就是真的需要重新登录，交给上层报表。
        if allow_refresh and code in _AUTH_RETRY_CODES:
            fresh = _fresh_token(token)
            if fresh and fresh != token:
                return _request(method, route, data, fresh, allow_refresh=False)
        # 与账户层共用一套中文文案：界面只展示 message，不把 error code 抛给用户。
        from ..account.service import ERROR_MESSAGES

        message = ERROR_MESSAGES.get(str(code)) or f"同步请求失败（HTTP {exc.code}）"
        detail = details.get("detail") if isinstance(details.get("detail"), str) else ""
        if detail:
            message = f"{message}（{detail}）"
        raise SyncError(message, code=str(code)) from None
    except TimeoutError:
        # socket 超时（30 秒）走这里：服务端可能仍在处理，但本机不再等。
        raise SyncError("账号服务响应超时（30 秒），同步未完成", code="timeout") from None
    except urlerror.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError):
            raise SyncError("账号服务响应超时（30 秒），同步未完成", code="timeout") from None
        raise SyncError("连不上账号服务，同步未完成", code="offline") from None
    except OSError:
        raise SyncError("连不上账号服务，同步未完成", code="offline") from None
    try:
        result = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise SyncError("同步响应格式无效") from None
    if not isinstance(result, dict):
        raise SyncError("同步响应格式无效")
    return result


def manifest(token: str) -> list[dict]:
    return list(_request("POST", "/api/sync/manifest", {}, token).get("documents") or [])


def post(route: str, data: dict, token: str) -> dict:
    """向账号服务发一次带 Bearer 的 POST；供 profile 账本通道复用。"""
    return _request("POST", route, data, token)


def pull(token: str, label: str, kind: str) -> dict:
    return _request("POST", "/api/sync/pull", {"label": label, "kind": kind}, token)


def pull_all(token: str) -> list[dict]:
    """分页拉取账号下全部文档 payload；每批最多 20 份，避免响应过大。"""
    documents: list[dict] = []
    offset = 0
    while True:
        page = _request("POST", "/api/sync/documents/pull",
                        {"limit": 20, "offset": offset}, token)
        batch = list(page.get("documents") or [])
        documents.extend(batch)
        if not page.get("has_more") or not batch:
            break
        offset += len(batch)
    return documents


def push(token: str, label: str, kind: str, sha256: str,
         payload_base64: str, expected_sha256: str | None = None) -> dict:
    data = {"label": label, "kind": kind, "sha256": sha256, "payload_base64": payload_base64}
    if expected_sha256 is not None:
        data["expected_sha256"] = expected_sha256
    return _request("POST", "/api/sync/push", data, token)


def enable_e2e_docs(token: str) -> dict:
    """显式开启当前账号的全文档端到端加密开关（开启后服务端拦截旧版客户端）。"""
    return _request("POST", "/api/sync/e2e/enable", {}, token)
