"""同步通道遇认证拒绝：单 Token 永久会话下直接标记会话失效并抛出 SyncError，不重试。"""
from __future__ import annotations

import io
import json
from urllib import error as urlerror

import pytest

from lvjiang.core.sync import client


def _http_error(status: int, body: dict) -> urlerror.HTTPError:
    return urlerror.HTTPError(
        "https://account.invalid", status, "err", {}, io.BytesIO(json.dumps(body).encode()))


def _install(monkeypatch, script: list) -> list[int]:
    """让下一次（及后续）HTTP 调用按 script 顺序返回或抛错，并记录调用次数。"""
    pending = list(script)
    calls: list[int] = []

    def fake_open_bytes(_request, *, timeout=30, max_bytes=None, reuse_connection=True,
                        ssl_context=None, follow_redirects=True):
        calls.append(1)
        action = pending.pop(0)
        if isinstance(action, Exception):
            raise action
        return json.dumps(action).encode("utf-8")

    monkeypatch.setattr(client, "open_bytes", fake_open_bytes)
    return calls


@pytest.mark.parametrize("code", [
    "unauthorized",
    "token_expired",
    "account_disabled",
    "device_revoked",
])
def test_auth_rejection_marks_session_invalid_without_retry(monkeypatch, code: str):
    from lvjiang.core.account import service

    service.reset_session()
    session = service.get_session()
    session.access_token = "tok-1"
    monkeypatch.setattr(service, "_clear_stored_session", lambda s=None: None)

    calls = _install(monkeypatch, [_http_error(401, {"error": code})])

    with pytest.raises(client.SyncError) as info:
        client.post("/api/sync/users/pull", {}, "tok-1")

    assert info.value.code == code
    assert len(calls) == 1
    assert session.access_token == ""
    assert session.last_auth_rejection_code == code
    service.reset_session()


def test_non_auth_errors_are_not_retried_and_keep_session(monkeypatch):
    from lvjiang.core.account import service

    service.reset_session()
    session = service.get_session()
    session.access_token = "tok-1"

    calls = _install(monkeypatch, [_http_error(503, {"error": "service_unavailable"})])

    with pytest.raises(client.SyncError) as info:
        client.post("/api/sync/users/pull", {}, "tok-1")

    assert info.value.code == "service_unavailable"
    assert len(calls) == 1
    assert session.access_token == "tok-1"
    assert session.last_auth_rejection_code == ""
    service.reset_session()


def test_426_without_error_body_asks_for_client_upgrade(monkeypatch):
    """426 但响应体没有 error（边缘代理/网关转发）：仍要说「请升级客户端」。

    服务端自己一定带 ``{"error": "client_upgrade_required"}``，但本通道是独立
    解析 HTTPError 的，缺了这段兜底就会把裸 ``HTTP 426`` 抛给用户。
    """
    _install(monkeypatch, [_http_error(426, {})])

    with pytest.raises(client.SyncError) as info:
        client.post("/api/sync/push", {}, "token")

    assert info.value.code == "client_upgrade_required"
    assert "升级客户端" in str(info.value)
