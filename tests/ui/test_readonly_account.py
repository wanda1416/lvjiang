"""只读实例的账户页：不自动同步、不做账户操作，但可以手动「立即同步」。"""
from __future__ import annotations

from PyQt6.QtWidgets import QMainWindow

from lvjiang.core import access


def _menu_action(host, text: str):
    menu = host.menuBar().actions()[0].menu()
    return next(action for action in menu.actions() if action.text() == text)


def test_account_manager_stays_reachable_on_readonly_instance(qtbot, monkeypatch):
    """入口不禁用：只读窗口也要能点开账户页手动同步一轮。"""
    from lvjiang.ui.main.menu_ops import MenuOpsMixin

    class Host(MenuOpsMixin, QMainWindow):
        def _open_batch_config(self):
            pass

        def _check_update(self):
            pass

    monkeypatch.setattr(access, "_readonly", True)
    host = Host()
    qtbot.addWidget(host)
    host._setup_menu()

    action = _menu_action(host, "账户管理")
    assert action.isEnabled()
    assert "只读实例" in action.toolTip()


def test_account_manager_enabled_on_main_instance(qtbot, monkeypatch):
    from lvjiang.ui.main.menu_ops import MenuOpsMixin

    class Host(MenuOpsMixin, QMainWindow):
        def _open_batch_config(self):
            pass

        def _check_update(self):
            pass

    monkeypatch.setattr(access, "_readonly", False)
    host = Host()
    qtbot.addWidget(host)
    host._setup_menu()

    assert _menu_action(host, "账户管理").isEnabled()


def test_readonly_instance_never_auto_restores_login(qtbot, monkeypatch):
    """只读实例不自动登录：不碰凭据库、不起后台线程、不开节拍。"""
    from lvjiang.ui.users.account_dialog import AccountHolder

    monkeypatch.setattr(access, "_readonly", True)
    holder = AccountHolder()

    holder.restore_async()

    assert holder.done is True
    assert holder.summary is None
    assert not holder.busy
    assert not holder._sync_timer.isActive()
    assert not holder._heartbeat_timer.isActive()


def test_readonly_instance_allows_manual_restore(qtbot, monkeypatch):
    """手动打开账户页时允许一次只读恢复，否则「立即同步」拿不到会话。"""
    from lvjiang.ui.users.account_dialog import AccountHolder

    monkeypatch.setattr(access, "_readonly", True)
    holder = AccountHolder()
    started: list[str] = []
    monkeypatch.setattr(holder, "_start", lambda action, kind: started.append(kind) or True)
    monkeypatch.setattr(holder.session, "has_stored_session", lambda: True)

    holder.restore_async(manual=True)

    assert started == ["operation"]


def test_readonly_instance_refuses_account_actions(qtbot, monkeypatch):
    """登录/改密/登出/清除同步照旧禁止；同步本身不被实例类型拦。"""
    from lvjiang.ui.users.account_dialog import AccountHolder

    monkeypatch.setattr(access, "_readonly", True)
    holder = AccountHolder()

    assert holder.login_async("someone", "secret") is False
    assert holder.logout_async() is False
    assert holder.logout_all_async() is False
    assert holder.change_password_async("old", "new-secret") is False
    assert holder.initial_sync_async() is False
    assert holder.clear_sync_async("secret") is False
    assert not holder.busy
    assert not holder.syncing


def test_readonly_instance_can_run_manual_sync(qtbot, monkeypatch):
    """只读实例拿到会话后，手动同步这一轮允许启动（分钟节拍仍然不起）。"""
    from lvjiang.ui.users.account_dialog import AccountHolder

    monkeypatch.setattr(access, "_readonly", True)
    monkeypatch.setattr("lvjiang.core.sync.initial.sync_established", lambda: True)
    holder = AccountHolder()
    holder.session.access_token = "token"
    started: list[str] = []
    monkeypatch.setattr(holder, "_start", lambda action, kind: started.append(kind) or True)

    assert holder.sync_async() is True

    assert started == ["sync"]
    assert not holder._sync_timer.isActive()


def test_readonly_instance_feedback_never_triggers_refresh(monkeypatch):
    """只读实例与启动期未读反馈检查绝不主动联网，避免影响主实例会话。"""
    from lvjiang.core.account import service
    from lvjiang.core.feedback import client as feedback_client

    service.reset_session()
    session = service.get_session()
    restore_calls: list[bool] = []
    monkeypatch.setattr(
        session, "restore",
        lambda *, fetch_summary=True: restore_calls.append(fetch_summary) or None,
    )

    # 1. 只读实例下 access_token() 不触发 restore
    monkeypatch.setattr(access, "_readonly", True)
    assert feedback_client.access_token() == ""
    assert restore_calls == []

    # 2. 主实例启动期未读检查（内存尚无 access_token）也不触发网络刷新
    monkeypatch.setattr(access, "_readonly", False)
    posted_tokens: list[str] = []
    monkeypatch.setattr(
        feedback_client, "_post",
        lambda route, payload, *, token, timeout, retry: (
            posted_tokens.append(token) or {"count": 0, "items": []}
        ),
    )
    feedback_client.unread_my_feedback()
    assert posted_tokens == [""]

    # 3. 内存已有 access_token 时直接复用，不触发 restore
    restore_calls.clear()
    session.access_token = "cached-acc"
    assert feedback_client.access_token() == "cached-acc"
    assert feedback_client.cached_access_token() == "cached-acc"
    assert restore_calls == []
    service.reset_session()


def test_account_status_pill_reflects_all_states(qtbot, monkeypatch):
    """主界面右上角账号状态胶囊必须清晰区分：在线 / 离线保留 / 登录失效 / 只读 / 未登录。"""
    from lvjiang.ui.main.menu_ops import MenuOpsMixin
    from lvjiang.ui.users import account_dialog

    class Host(MenuOpsMixin, QMainWindow):
        def _open_batch_config(self):
            pass

        def _check_update(self):
            pass

    holder = account_dialog.AccountHolder()
    monkeypatch.setattr(account_dialog, "_holder", holder)
    monkeypatch.setattr(access, "_readonly", False)
    host = Host()
    qtbot.addWidget(host)
    host._setup_menu()

    pill = host._account_status_button
    assert pill.objectName() == "accountStatusPillButton"

    # 1. 未登录
    assert "未登录" in pill.text()

    # 2. 只读实例（未恢复）
    monkeypatch.setattr(access, "_readonly", True)
    host._refresh_account_status_button()
    assert "只读" in pill.text()

    # 3. 主实例：在线
    monkeypatch.setattr(access, "_readonly", False)
    holder.apply({"account": {"login": "wang", "display_name": "王某"},
                  "devices": [], "instance_id": "inst-1"})
    holder._sync_timer.stop()
    holder._heartbeat_timer.stop()
    assert "王某" in pill.text()
    assert "已登录" in pill.toolTip()

    # 4. 离线（保留本地登录态）
    holder.summary = None
    holder.local_account = {"login": "wang", "display_name": "王某", "instance_id": "inst-1"}
    holder.offline_error = "连接账号服务超时"
    holder.changed.emit(None)
    assert "离线" in pill.text()
    assert "王某" in pill.text()
    assert "连接账号服务超时" in pill.toolTip()

    # 5. 登录失效（红底高亮常驻）
    holder._handle_session_invalidated("invalid_credentials", "当前登录状态已失效，请重新登录")
    assert "登录失效" in pill.text()
    assert "#be123c" in pill.styleSheet()
    assert "当前登录状态已失效" in pill.toolTip()


def test_deferred_menubar_corner_visible_after_show(qtbot, monkeypatch):
    """延后构建的右上角角标必须显式显示，否则账号胶囊与主题切换整块不可见。"""
    from PyQt6.QtCore import Qt

    from lvjiang.ui.main.menu_ops import MenuOpsMixin
    from lvjiang.ui.users import account_dialog

    class Host(MenuOpsMixin, QMainWindow):
        def _open_batch_config(self):
            pass

        def _check_update(self):
            pass

    holder = account_dialog.AccountHolder()
    monkeypatch.setattr(account_dialog, "_holder", holder)
    monkeypatch.setattr(access, "_readonly", False)
    host = Host()
    qtbot.addWidget(host)
    host.resize(1200, 700)
    host._defer_menu_corner = True
    host._setup_menu()
    host.show()

    def _corner():
        return host.menuBar().cornerWidget(Qt.Corner.TopRightCorner)

    qtbot.waitUntil(lambda: _corner() is not None, timeout=2000)
    corner = _corner()
    assert corner is not None
    qtbot.waitUntil(corner.isVisible, timeout=2000)
    assert host._account_status_button.isVisible()
    assert host._theme_button.isVisible()
    assert corner.x() > 0
