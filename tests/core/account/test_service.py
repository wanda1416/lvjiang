"""账号客户端服务层：单 Token 永久会话统一落盘 config/session/account.json。"""

from __future__ import annotations

import json
from urllib.error import URLError

import pytest

from lvjiang.core.account import identity as account_identity
from lvjiang.core.account import service as account_service
from lvjiang.core.account.service import AccountError, AccountSession


@pytest.fixture()
def fake_env(tmp_path, monkeypatch):
    monkeypatch.setattr(account_service, "account_config_path", lambda: tmp_path / "account.json")
    # 机器指纹在测试里固定，避免依赖真实硬件；实例维度仍由 instance.id 决定。
    monkeypatch.setattr(account_identity, "_machine_component", lambda: "test:fixed")
    requests: list[tuple[str, str, dict | None]] = []

    def fake_request(method, route, data=None, token="", timeout=None):
        requests.append((method, route, data))
        if route == "/api/login":
            return {"account_id": "a" * 32, "login": data["login"], "display_name": "王某",
                    "instance_id": data["instance_id"], "token": "tok-1",
                    "access_token": "tok-1", "access_expires_at": "9999-12-31T23:59:59.000Z",
                    "refresh_token": "tok-1"}
        if route == "/api/summary":
            if token not in ("tok-1", "tok-2"):
                raise AccountError("未登录或会话已失效", code="unauthorized")
            return {"account": {"login": "wang", "display_name": "王某"}, "devices": [],
                    "active_sessions": 1}
        if route == "/api/change_password":
            if data["new_password"] == "short":
                raise AccountError("请求无效", code="invalid_request")
            return {"changed": True, "account_id": "a" * 32, "token": "tok-2", "access_token": "tok-2"}
        if route == "/api/logout":
            return {"ok": True}
        raise AssertionError(route)

    monkeypatch.setattr(account_service, "_request", fake_request)
    return {"requests": requests}


def test_login_stores_token_in_account_json(fake_env) -> None:
    session = AccountSession()
    summary = session.login("wang", "pw")
    assert summary["account"]["login"] == "wang"
    assert session.access_token == "tok-1"
    profile = json.loads(account_service.account_config_path().read_text(encoding="utf-8"))
    assert profile["login"] == "wang"
    assert profile["instance_id"]
    assert profile["instance_uuid"]
    assert profile["token"] == "tok-1"
    assert len(profile["e2e_key"]) == 64


def test_relogin_same_account_preserves_sync_state(fake_env) -> None:
    """事故回归：掉线/登出后重新登录不得抹掉同步水位。

    2026-11-04 事故根源：login() 整写 account.json，profile_sync 被清 →
    下一轮同步退回 bootstrap，云端旧快照静默盖掉本地未推送的更新。
    同账号重登必须保留；换账号才换干净的运行态。
    """
    session = AccountSession()
    session.login("wang", "pw")
    path = account_service.account_config_path()
    account_service.save_profile_sync_state({
        "remote_history_id": 199, "local_history_id": 31120,
        "profile_snapshot_id": 2})
    # 掉线后重新登录同一账号
    session.login("wang", "pw")
    profile = json.loads(path.read_text(encoding="utf-8"))
    assert profile["profile_sync"]["remote_history_id"] == 199
    assert profile["profile_sync"]["local_history_id"] == 31120
    assert profile["profile_sync"]["profile_snapshot_id"] == 2
    # 换账号 → 运行态重置（水位属于旧账号，不能带到新账号）：
    # 把 account.json 的 account_id 改成别的账号再登录即可模拟
    profile["account_id"] = "b" * 32
    path.write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
    session.login("wang", "pw")
    profile = json.loads(path.read_text(encoding="utf-8"))
    assert "profile_sync" not in profile


def test_restore_reads_account_json_without_refresh_and_change_password_updates_token(fake_env) -> None:
    session = AccountSession()
    session.login("wang", "pw")
    fake_env["requests"].clear()

    restored_session = AccountSession()
    assert restored_session.restore(fetch_summary=False) == {"ok": True}
    assert restored_session.access_token == "tok-1"
    assert fake_env["requests"] == []  # 0 次网络请求

    assert restored_session.restore(fetch_summary=True) is not None
    assert all(route != "/api/refresh" for _, route, _ in fake_env["requests"])

    # 改密后本地 token 与 e2e_key 同步更新
    restored_session.change_password("pw", "new-password-1")
    assert restored_session.access_token == "tok-2"
    profile = json.loads(account_service.account_config_path().read_text(encoding="utf-8"))
    assert profile["token"] == "tok-2"


def test_logout_clears_account_json_token_even_if_service_unreachable(fake_env, monkeypatch) -> None:
    session = AccountSession()
    session.login("wang", "pw")

    def unreachable(method, route, data=None, token=""):
        raise AccountError("账号服务暂时不可用，请稍后再试")

    monkeypatch.setattr(account_service, "_request", unreachable)
    session.logout()
    profile = json.loads(account_service.account_config_path().read_text(encoding="utf-8"))
    assert "token" not in profile
    assert "e2e_key" not in profile
    assert session.access_token == ""


def test_logout_forgets_derived_e2e_key(fake_env) -> None:
    """登出必须把派生密钥一起带走：内存三处 + account.json 的 hex 缓存。

    密钥是口令的 PBKDF2 派生（等价于口令的可验证副本）。登出后它若还挂在
    ``e2e._KEY`` 或留在沙箱 account.json 里，后续任何拿 ``current_key()`` 的
    路径（文档通道、名册通道）都能用它解云端密文。
    """
    from lvjiang.core.account import e2e

    session = AccountSession()
    session.login("wang", "pw")
    path = account_service.account_config_path()
    assert e2e.current_key() is not None
    assert "e2e_key" in json.loads(path.read_text(encoding="utf-8"))
    account_service.save_profile_sync_state({"remote_history_id": 42})

    session.logout()

    assert session.e2e_key is None
    assert e2e.current_key() is None
    profile = json.loads(path.read_text(encoding="utf-8"))
    assert "e2e_key" not in profile
    # 同步水位属于运行态，登出后保留（同账号重登继续用，不退回 bootstrap）
    assert profile["profile_sync"]["remote_history_id"] == 42


def test_auth_rejection_forgets_derived_e2e_key(fake_env, monkeypatch) -> None:
    """会话被服务端明确拒绝时，密钥与令牌一样必须清掉。

    被踢（设备吊销 / 令牌过期）后进程若还挂着旧钥，而用户迟迟没有重登，
    这把钥就一直有效——它不属于任何现存会话。
    """
    from lvjiang.core.account import e2e

    session = AccountSession()
    session.login("wang", "pw")
    assert e2e.current_key() is not None

    def rejected(method, route, data=None, token="", timeout=None):
        raise AccountError("登录已过期，请重新登录", code="token_expired")

    monkeypatch.setattr(account_service, "_request", rejected)

    assert session.restore(fetch_summary=True) is None
    assert session.e2e_key is None
    assert e2e.current_key() is None
    assert "e2e_key" not in json.loads(
        account_service.account_config_path().read_text(encoding="utf-8"))


def test_change_password_rejects_short_new_password(fake_env) -> None:
    session = AccountSession()
    session.login("wang", "pw")
    with pytest.raises(AccountError):
        session.change_password("pw", "short")


def test_distinct_instances_get_distinct_device_ids_and_tokens(tmp_path, monkeypatch) -> None:
    """同机多实例（源码版 / 安装版）必须各算各的设备身份，登录态互不顶替。"""
    monkeypatch.setattr(account_identity, "_machine_component", lambda: "test:fixed")

    def login_with(config_name: str) -> tuple[str, str, str]:
        path = tmp_path / config_name / "account.json"
        marker = tmp_path / config_name / "instance.id"
        monkeypatch.setattr(account_service, "account_config_path", lambda p=path: p)
        # 实例身份 = 出生文件；两个实例各有各的出生文件
        monkeypatch.setattr(account_identity, "_instance_id_path", lambda m=marker: m)
        account_identity._stable_instance_id_cache = None
        monkeypatch.setattr(account_service, "_request",
                            lambda method, route, data=None, token="", timeout=None: {
            "account_id": "a" * 32, "login": data["login"], "display_name": "",
            "instance_id": data["instance_id"], "token": f"tok-{config_name}",
            "access_token": f"tok-{config_name}", "access_expires_at": "9999-12-31T23:59:59.000Z"}
        if route == "/api/login" else {"account": {"login": "wang", "display_name": ""},
                                       "devices": [], "active_sessions": 1})
        AccountSession().login("wang", "pw")
        profile = json.loads(path.read_text(encoding="utf-8"))
        return profile["instance_id"], marker.read_text(encoding="utf-8").strip(), profile["token"]

    source_id, source_uuid, source_tok = login_with("source")
    install_id, install_uuid, install_tok = login_with("install")
    assert source_id != install_id
    assert source_uuid != install_uuid
    assert source_tok == "tok-source"
    assert install_tok == "tok-install"

def test_android_reports_model_name_and_android_platform(monkeypatch) -> None:
    """Android 上 sys.platform 是 linux、gethostname 是 localhost：
    上报必须换成机型 + android，否则设备列表里全是认不出的条目。"""
    monkeypatch.setattr(account_service, "_on_android", lambda: True)
    monkeypatch.setattr(account_service, "_android_device_name", lambda: "Pixel 7")
    monkeypatch.setattr(account_identity, "stable_instance_id", lambda: "inst-1")

    instance, device_name, instance_uuid = account_service._device_identity()

    assert (instance, device_name, instance_uuid) == ("inst-1", "Pixel 7", "inst-1")
    assert account_service._platform_tag() == "android"


def test_desktop_keeps_hostname_and_sys_platform(monkeypatch) -> None:
    monkeypatch.setattr(account_service, "_on_android", lambda: False)
    monkeypatch.setattr(account_service.socket, "gethostname", lambda: "PC-01")
    monkeypatch.setattr(account_service.sys, "platform", "win32")

    assert account_service._device_identity()[1] == "PC-01"
    assert account_service._platform_tag() == "win32"


def test_request_retries_once_after_network_error(monkeypatch) -> None:
    """弱网下一次握手超时不该直接判失败：重试一次成功就正常返回。"""
    calls: list[int] = []

    def flaky(_request, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            raise URLError(OSError(101, "Network is unreachable"))
        return json.dumps({"ok": True}).encode("utf-8")

    monkeypatch.setattr(account_service, "_open_once", flaky)
    monkeypatch.setattr(account_service.time, "sleep", lambda _seconds: None)

    assert account_service._request("POST", "/api/login", {}) == {"ok": True}
    assert len(calls) == 2


def test_request_network_failure_is_actionable(monkeypatch) -> None:
    """两次都失败时给可行动的中文原因，而不是笼统的"服务暂时不可用"。"""

    def always_fail(_request, timeout=None):
        raise URLError(TimeoutError("The handshake operation timed out"))

    monkeypatch.setattr(account_service, "_open_once", always_fail)
    monkeypatch.setattr(account_service.time, "sleep", lambda _seconds: None)

    with pytest.raises(AccountError) as info:
        account_service._request("POST", "/api/login", {})
    assert info.value.code == "network"
    assert "握手超时" in str(info.value)

def test_network_error_never_clears_stored_token(monkeypatch) -> None:
    """网络失败只说明"现在问不到"，绝不能把本地登录态清掉。"""
    cleared: list[int] = []
    monkeypatch.setattr(account_service, "_stored_token", lambda: "tok-1")
    monkeypatch.setattr(account_service, "_clear_stored_session",
                        lambda session=None: cleared.append(1))

    def offline(method, route, data=None, token="", timeout=None):
        raise AccountError("和账号服务握手超时，请检查网络后重试", code="network")

    monkeypatch.setattr(account_service, "_request", offline)
    session = AccountSession()

    with pytest.raises(AccountError):
        session.restore()
    assert cleared == []


def test_auth_rejection_clears_stored_token(monkeypatch) -> None:
    """服务端明确说令牌不行时，才清本地登录态。"""
    cleared: list[int] = []
    monkeypatch.setattr(account_service, "_stored_token", lambda: "tok-1")
    monkeypatch.setattr(account_service, "_clear_stored_session",
                        lambda session=None: cleared.append(1))

    def rejected(method, route, data=None, token="", timeout=None):
        raise AccountError("登录已过期，请重新登录", code="token_expired")

    monkeypatch.setattr(account_service, "_request", rejected)

    assert AccountSession().restore() is None
    assert cleared == [1]


def _http_error(status: int, body: bytes) -> AccountError:
    """把 (状态码, 响应体) 走一遍 ``_request`` 的错误映射，返回映射后的异常。"""
    import io
    from urllib import error as urlerror

    try:
        raise urlerror.HTTPError("https://x/api", status, "err", {}, io.BytesIO(body))
    except urlerror.HTTPError as exc:
        return account_service._http_error(exc)


def test_http_5xx_is_service_unavailable_not_auth() -> None:
    """网关 502 / 非 JSON 响应：服务不可用，不能当成认证失败。"""
    error = _http_error(502, b"<html>bad gateway</html>")
    assert error.code == "service_unavailable"
    assert error.code not in account_service.AUTH_REJECTED_CODES


def test_http_403_html_is_rejected_but_not_auth() -> None:
    """Cloudflare Bot 防护那种 403 HTML 不能把用户踢下线。"""
    error = _http_error(403, b"<html>blocked</html>")
    assert error.code == "rejected"
    assert error.code not in account_service.AUTH_REJECTED_CODES


def test_http_401_with_explicit_code_is_auth() -> None:
    error = _http_error(401, b'{"error": "token_expired"}')
    assert error.code == "token_expired"
    assert error.code in account_service.AUTH_REJECTED_CODES

def test_login_fast_path_costs_one_request(monkeypatch, tmp_path) -> None:
    """手机端登录只发一次 POST /api/login：每少一跳就少一次 TLS 握手。"""
    calls: list[str] = []

    def fake_request(method, route, data=None, token="", timeout=None):
        calls.append(route)
        if route == "/api/login":
            return {"login": "wang", "display_name": "王", "account_id": "a" * 32,
                    "instance_id": "inst", "access_token": "at",
                    "access_expires_at": "later", "refresh_token": "rt"}
        return {"account": {"login": "wang", "display_name": "王"}}    # /api/summary

    monkeypatch.setattr(account_service, "_request", fake_request)
    monkeypatch.setattr(account_service, "account_config_path",
                        lambda: tmp_path / "account.json")
    monkeypatch.setattr(account_identity, "stable_instance_id", lambda: "inst")

    summary = AccountSession().login("wang", "pw", fetch_summary=False)

    assert calls == ["/api/login"]
    assert summary["account"]["login"] == "wang"

    calls.clear()
    AccountSession().login("wang", "pw")          # 桌面端仍要设备列表 → 多取一次
    assert calls == ["/api/login", "/api/summary"]


def test_restore_fast_path_returns_truthy_without_network(monkeypatch) -> None:
    """同步路径只要令牌：restore(fetch_summary=False) 走纯本地恢复，0 次网络请求。"""
    calls: list[str] = []
    monkeypatch.setattr(account_service, "_stored_token", lambda: "tok-1")
    monkeypatch.setattr(account_service, "_request", lambda *a, **k: calls.append(a[1]) or {})

    session = AccountSession()
    assert session.restore(fetch_summary=False) == {"ok": True}
    assert calls == []
    assert session.access_token == "tok-1"


@pytest.mark.parametrize(("code", "expected_fragment"), [
    ("device_revoked", "当前设备已下线"),
    ("invalid_credentials", "当前登录状态已失效"),
    ("token_expired", "当前登录状态已失效"),
    ("account_disabled", "账号已被禁用"),
])
def test_restore_explicit_rejection_clears_session_and_records_reason(
    monkeypatch, code: str, expected_fragment: str,
) -> None:
    """只有服务端明确拒绝会话时才清理本地令牌，并记录可展示的失效原因。"""
    cleared: list[int] = []
    monkeypatch.setattr(account_service, "_stored_token", lambda: "tok-1")
    monkeypatch.setattr(account_service, "_clear_stored_session",
                        lambda session=None: cleared.append(1))

    def rejected(method, route, data=None, token="", timeout=None):
        raise AccountError("服务端拒绝", code=code)

    monkeypatch.setattr(account_service, "_request", rejected)
    session = AccountSession()
    session.access_token = "old-access"

    assert code in account_service.AUTH_REJECTED_CODES
    assert session.restore(fetch_summary=True) is None
    assert cleared == [1]
    assert session.last_auth_rejection_code == code
    assert expected_fragment in session.last_auth_rejection_message


@pytest.mark.parametrize("code", ["network", "service_unavailable", "rejected"])
def test_restore_non_auth_error_keeps_token_and_clears_no_rejection(
    monkeypatch, code: str,
) -> None:
    """网络/5xx/网关拦截绝不清本地令牌，也不能记录成会话失效。"""
    cleared: list[int] = []
    monkeypatch.setattr(account_service, "_stored_token", lambda: "tok-1")
    monkeypatch.setattr(account_service, "_clear_stored_session",
                        lambda session=None: cleared.append(1))

    def offline(method, route, data=None, token="", timeout=None):
        raise AccountError("暂时连不上", code=code)

    monkeypatch.setattr(account_service, "_request", offline)
    session = AccountSession()

    with pytest.raises(AccountError) as info:
        session.restore(fetch_summary=True)
    assert info.value.code == code
    assert cleared == []
    assert session.last_auth_rejection_code == ""
    assert session.last_auth_rejection_message == ""


@pytest.mark.parametrize("code", ["account_disabled", "device_revoked", "token_expired", "unauthorized"])
def test_authorized_immediate_rejection_clears_session(monkeypatch, code: str) -> None:
    cleared: list[int] = []
    monkeypatch.setattr(account_service, "_clear_stored_session",
                        lambda session=None: cleared.append(1))

    def rejected(method, route, data=None, token="", timeout=None):
        raise AccountError("rejected", code=code)

    monkeypatch.setattr(account_service, "_request", rejected)
    session = AccountSession()
    session.access_token = "access-1"

    with pytest.raises(AccountError) as info:
        session.summary()
    assert info.value.code == code
    assert cleared == [1]
    assert session.last_auth_rejection_code == code
    assert session.access_token == ""


def test_authorized_network_failure_propagates_without_clearing(monkeypatch) -> None:
    """业务请求遇到网络异常，必须原样报 network，不能清本地令牌。"""
    cleared: list[int] = []
    monkeypatch.setattr(account_service, "_clear_stored_session",
                        lambda session=None: cleared.append(1))

    def fake_request(method, route, data=None, token="", timeout=None):
        raise AccountError("连接账号服务超时", code="network")

    monkeypatch.setattr(account_service, "_request", fake_request)
    session = AccountSession()
    session.access_token = "tok-1"

    with pytest.raises(AccountError) as info:
        session.summary()
    assert info.value.code == "network"
    assert cleared == []
    assert session.last_auth_rejection_code == ""


def test_mark_auth_rejected_updates_memory_even_if_disk_cleanup_fails(monkeypatch) -> None:
    """mark_auth_rejected 必须先清内存并通知监听者，磁盘清理失败不得阻断失效结论。"""
    session = AccountSession()
    session.access_token = "tok-1"
    events: list[tuple[str, str]] = []
    session.observe_auth_rejected(lambda code, msg: events.append((code, msg)))
    monkeypatch.setattr(account_service, "mutate_profile", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk locked")))

    msg = session.mark_auth_rejected("unauthorized")
    assert session.access_token == ""
    assert session.last_auth_rejection_code == "unauthorized"
    assert events == [("unauthorized", msg)]


def test_mark_auth_rejected_clears_disk_before_notifying_listeners(fake_env) -> None:
    """回调触发时磁盘上的 token 必须已被抹掉，防止回调内 restore() 复活旧令牌。"""
    from lvjiang.core.account import e2e

    session = AccountSession()
    session.login("wang", "pw")
    seen_during_callback: list[dict | None] = []

    def _on_rejected(_code: str, _msg: str) -> None:
        seen_during_callback.append(session.restore(fetch_summary=False))

    session.observe_auth_rejected(_on_rejected)
    session.mark_auth_rejected("unauthorized")

    assert seen_during_callback == [None]
    assert session.access_token == ""
    assert e2e.current_key() is None


def test_login_and_change_password_raise_when_persist_fails(fake_env, monkeypatch) -> None:
    """写 account.json 失败时必须显式抛 AccountError，不能内存假登录。"""
    from lvjiang.core.account import e2e

    session = AccountSession()
    monkeypatch.setattr(account_service, "mutate_profile", lambda *_a, **_kw: False)

    with pytest.raises(AccountError, match="保存失败"):
        session.login("wang", "pw")
    assert session.access_token == ""
    assert e2e.current_key() is None

    # 改密时落盘失败同样抛 AccountError
    session.access_token = "tok-1"
    with pytest.raises(AccountError, match="保存失败"):
        session.change_password("pw", "new-password-1")


def test_restore_clears_memory_when_disk_token_missing(fake_env) -> None:
    """其他进程清空磁盘 token 后，本进程 restore(fetch_summary=False) 必须同步清内存态。"""
    from lvjiang.core.account import e2e

    session = AccountSession()
    session.login("wang", "pw")
    assert session.access_token == "tok-1"
    assert e2e.current_key() is not None

    # 模拟其他进程清空磁盘上的 token
    path = account_service.account_config_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("token", None)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    assert session.restore(fetch_summary=False) is None
    assert session.access_token == ""
    assert session.e2e_key is None
    assert e2e.current_key() is None
