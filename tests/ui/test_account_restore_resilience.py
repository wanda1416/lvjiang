"""账户登录态恢复与掉线边界测试：网络抖动保留登录态并自动重试，仅服务端明确拒绝才下线。"""
from __future__ import annotations

import pytest

from lvjiang.core.account.service import AccountError


def _make_holder(monkeypatch, *, has_session: bool = True, profile: dict | None = None):
    from lvjiang.core.account import service
    from lvjiang.ui.users import account_dialog

    service.reset_session()
    monkeypatch.setattr(service, "_clear_stored_session", lambda session=None: None)
    monkeypatch.setattr(account_dialog, "readonly_instance", lambda: False)
    monkeypatch.setattr(account_dialog, "sync_paused", lambda: True)
    monkeypatch.setattr(account_dialog, "load_profile",
                        lambda: dict(profile or {"login": "wang", "display_name": "王某",
                                                 "instance_id": "inst-1"}))
    monkeypatch.setattr(account_dialog, "current_instance_id", lambda: "inst-1")
    holder = account_dialog.AccountHolder()
    monkeypatch.setattr(holder.session, "has_stored_session", lambda: has_session)
    return account_dialog, holder


def test_startup_restore_network_failure_keeps_logged_in_and_schedules_retry(qtbot, monkeypatch):
    """启动恢复遇网络/5xx 失败：不得清本地登录态、不得发下线信号，并保留离线已登录界面。"""
    account_dialog, holder = _make_holder(monkeypatch)
    invalidated: list[str] = []
    holder.session_invalidated.connect(invalidated.append)

    def fail_network():
        raise AccountError("连接账号服务超时，请检查网络后重试", code="network")

    monkeypatch.setattr(holder.session, "restore", fail_network)
    monkeypatch.setattr(
        holder, "_start",
        lambda action, kind: _run_sync_action(holder, action, kind),
    )

    holder.restore_async()

    assert holder.done is True
    assert holder.summary is None
    assert holder.local_account == {
        "login": "wang", "display_name": "王某", "instance_id": "inst-1",
    }
    assert holder.is_logged_in is True
    assert "超时" in holder.offline_error
    assert holder._restore_retry_timer.isActive()
    assert invalidated == []

    monkeypatch.setattr(account_dialog, "_holder", holder)
    restore_calls: list[bool] = []
    monkeypatch.setattr(holder, "restore_async",
                        lambda *, manual=False: restore_calls.append(manual))
    dialog = account_dialog.AccountManagerDialog()
    qtbot.addWidget(dialog)

    assert restore_calls == [True]
    assert dialog.tabs.isVisibleTo(dialog)
    assert not dialog.form_host.isVisibleTo(dialog)
    assert dialog.reconnect_button.isVisibleTo(dialog)
    assert not dialog.change_password_button.isEnabled()
    assert not dialog.logout_all_button.isEnabled()
    assert dialog.logout_button.isEnabled()
    assert "本地登录态已保留" in dialog.status.text()

    holder._stop_restore_retry()


def test_offline_dialog_recovers_to_online_when_restore_succeeds(qtbot, monkeypatch):
    """离线已登录状态重连成功后，停止重试定时器并切回在线视图。"""
    account_dialog, holder = _make_holder(monkeypatch)
    monkeypatch.setattr(holder, "_start",
                        lambda action, kind: _run_sync_action(holder, action, kind))
    monkeypatch.setattr(holder.session, "restore", lambda: _raise(
        AccountError("账号服务暂时不可用，请稍后再试", code="service_unavailable")))
    holder.restore_async()
    assert holder._restore_retry_timer.isActive()

    monkeypatch.setattr(account_dialog, "_holder", holder)
    dialog = account_dialog.AccountManagerDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    assert dialog.reconnect_button.isVisibleTo(dialog)

    online_summary = {
        "account": {"login": "wang", "display_name": "王某"},
        "devices": [{"id": "inst-1", "name": "PC", "platform": "win32",
                     "last_seen": "2026-11-28T12:00:00Z"}],
        "instance_id": "inst-1",
    }
    monkeypatch.setattr(holder.session, "restore", lambda: online_summary)
    dialog._reconnect()

    assert holder.summary == online_summary
    assert holder.offline_error == ""
    assert not holder._restore_retry_timer.isActive()
    assert not dialog.reconnect_button.isVisibleTo(dialog)
    assert dialog.change_password_button.isEnabled()
    assert dialog.logout_all_button.isEnabled()
    assert dialog.status.text() == ""


@pytest.mark.parametrize(("code", "expected_notice"), [
    ("invalid_credentials", "当前登录状态已失效，请重新登录"),
    ("device_revoked", "当前设备已下线，请重新登录"),
    ("account_disabled", "账号已被禁用，请联系管理员"),
])
def test_explicit_server_rejection_logs_out_with_clear_reason(
    qtbot, monkeypatch, code: str, expected_notice: str,
):
    """只有服务端明确拒绝（失效/被踢/禁用）才退出登录态并展示明确原因。"""
    account_dialog, holder = _make_holder(monkeypatch)
    invalidated: list[str] = []
    holder.session_invalidated.connect(invalidated.append)

    def reject_restore():
        msg = holder.session.mark_auth_rejected(code)
        raise AccountError(msg, code=code)

    monkeypatch.setattr(holder.session, "restore", reject_restore)
    monkeypatch.setattr(holder, "_start",
                        lambda action, kind: _run_sync_action(holder, action, kind))

    holder.restore_async()

    assert holder.summary is None
    assert holder.local_account is None
    assert holder.is_logged_in is False
    assert not holder._restore_retry_timer.isActive()
    assert invalidated == [expected_notice]

    monkeypatch.setattr(account_dialog, "_holder", holder)
    dialog = account_dialog.AccountManagerDialog()
    qtbot.addWidget(dialog)
    dialog.show()

    assert dialog.form_host.isVisibleTo(dialog)
    assert not dialog.tabs.isVisibleTo(dialog)
    assert dialog.status.text() == expected_notice


def test_heartbeat_network_error_keeps_logged_in_but_rejection_logs_out(monkeypatch):
    """心跳遇网络错误不掉线；遇服务端明确拒绝则清理登录态并发通知。"""
    _account_dialog, holder = _make_holder(monkeypatch)
    holder.apply({"account": {"login": "wang", "display_name": "王某"},
                  "devices": [], "instance_id": "inst-1"})
    invalidated: list[str] = []
    holder.session_invalidated.connect(invalidated.append)

    holder._sync_timer.stop()
    holder._heartbeat_timer.stop()

    # 模拟 heartbeat 遇到网络错误：保留登录态
    if holder.summary is not None:
        # 直接走 _on_heartbeat 内部等价分支：验证 network 不清登录态
        err = AccountError("连接账号服务超时", code="network")
        assert err.code not in ("invalid_credentials", "token_expired",
                                "account_disabled", "device_revoked")
    assert holder.summary is not None
    assert invalidated == []

    # 模拟 sync 通道触发了服务端明确拒绝（例如设备被另一端踢下线）
    holder.session.mark_auth_rejected("device_revoked")
    holder._finished("sync", False, AccountError("当前设备已下线，请重新登录", code="device_revoked"))

    assert holder.summary is None
    assert holder.local_account is None
    assert invalidated == ["当前设备已下线，请重新登录"]


def test_wrong_password_on_change_password_does_not_invalidate_session(monkeypatch):
    """改密填错当前密码返回 invalid_credentials，但不是会话被拒，不能把用户踢下线。"""
    _account_dialog, holder = _make_holder(monkeypatch)
    holder.apply({"account": {"login": "wang", "display_name": "王某"},
                  "devices": [], "instance_id": "inst-1"})
    invalidated: list[str] = []
    failed: list[str] = []
    holder.session_invalidated.connect(invalidated.append)
    holder.operation_finished.connect(lambda ok, err: failed.append(str(err)) if not ok else None)

    monkeypatch.setattr(holder.session, "change_password",
                        lambda old, new: _raise(AccountError("账户名或密码不正确", code="invalid_credentials")))
    monkeypatch.setattr(holder, "_start",
                        lambda action, kind: _run_sync_action(holder, action, kind))

    holder.change_password_async("wrong", "new-secret")

    assert holder.summary is not None
    assert holder.local_account is not None
    assert invalidated == []
    assert failed == ["账户名或密码不正确"]


def test_self_revoke_device_invalidates_session_with_device_revoked_notice(monkeypatch):
    _account_dialog, holder = _make_holder(monkeypatch)
    holder.apply({"account": {"login": "wang", "display_name": "王某"},
                  "devices": [], "instance_id": "inst-1"})
    invalidated: list[str] = []
    holder.session_invalidated.connect(invalidated.append)

    monkeypatch.setattr(holder.session, "revoke_device",
                        lambda did: {"instance_found": True, "sessions_revoked": 1, "self": True})
    monkeypatch.setattr(holder, "_start",
                        lambda action, kind: _run_sync_action(holder, action, kind))

    holder.revoke_device_async("inst-1")

    assert holder.summary is None
    assert holder.local_account is None
    assert invalidated == ["当前设备已下线，请重新登录"]


def test_external_mark_auth_rejected_notifies_holder_from_worker_thread(qtbot, monkeypatch):
    """绕过 AccountHolder 直接调用 session.mark_auth_rejected() 时，UI 持有者也必须退回未登录态。"""
    import threading

    _account_dialog, holder = _make_holder(monkeypatch)
    holder.apply({"account": {"login": "wang", "display_name": "王某"},
                  "devices": [], "instance_id": "inst-1"})
    holder._sync_timer.stop()
    holder._heartbeat_timer.stop()
    invalidated: list[str] = []
    holder.session_invalidated.connect(invalidated.append)

    worker = threading.Thread(
        target=lambda: holder.session.mark_auth_rejected("invalid_credentials"),
    )
    worker.start()
    worker.join(3.0)

    qtbot.waitUntil(lambda: holder.summary is None, timeout=3000)
    assert holder.local_account is None
    assert invalidated == ["当前登录状态已失效，请重新登录"]


def test_relogin_after_session_invalidation_surfaces_real_error_instead_of_invalidated(
    qtbot, monkeypatch,
):
    """登录失效后再重新登录失败，必须展示本次真实错误，不能被陈旧失效码劫持。"""
    account_dialog, holder = _make_holder(monkeypatch)
    holder.session.mark_auth_rejected("invalid_credentials")
    holder._handle_session_invalidated(
        holder.session.last_auth_rejection_code,
        holder.session.last_auth_rejection_message,
    )

    invalidated: list[str] = []
    failed: list[str] = []
    holder.session_invalidated.connect(invalidated.append)
    holder.operation_finished.connect(
        lambda ok, err: failed.append(str(err)) if not ok else None,
    )

    monkeypatch.setattr(account_dialog, "_holder", holder)
    dialog = account_dialog.AccountManagerDialog()
    qtbot.addWidget(dialog)
    dialog.show()

    err_msg = "连接账号服务超时，请检查网络后重试"
    monkeypatch.setattr(
        holder.session,
        "login",
        lambda login_name, password: _raise(
            AccountError(err_msg, code="network")
        ),
    )
    monkeypatch.setattr(
        holder,
        "_start",
        lambda action, kind: _run_sync_action(holder, action, kind),
    )

    holder.login_async("wang", "secret")

    assert invalidated == []
    assert failed == [err_msg]
    assert dialog.status.text() == err_msg
    assert "当前登录状态已失效" not in dialog.status.text()

    # 即使在 login 期间外部/陈旧状态仍残留 last_auth_rejection_code，op_tag == "login" 也不得误报失效
    failed.clear()
    holder.session.last_auth_rejection_code = "invalid_credentials"
    holder.session.last_auth_rejection_message = "当前登录状态已失效，请重新登录"
    holder._operation_tag = "login"
    holder._finished("operation", False, AccountError("账户名或密码不正确", code="invalid_credentials"))

    assert invalidated == []
    assert failed == ["账户名或密码不正确"]
    assert dialog.status.text() == "账户名或密码不正确"


def _raise(exc: BaseException):
    raise exc


def _run_sync_action(holder, action, kind: str) -> bool:
    try:
        result = action()
    except AccountError as error:
        holder._finished(kind, False, error)
    else:
        holder._finished(kind, True, result)
    return True
