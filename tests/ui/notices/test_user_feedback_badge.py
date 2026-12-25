"""用户侧反馈回复独立通道测试：与管理员待确认反馈通道解耦，并验证旧服务端前向兼容。"""
from __future__ import annotations

from types import SimpleNamespace

from PyQt6.QtWidgets import QMainWindow


def _make_holder(monkeypatch):
    from lvjiang.core.account import service
    from lvjiang.ui.users import account_dialog

    service.reset_session()
    monkeypatch.setattr(service, "_store_refresh_token", lambda token: None)
    monkeypatch.setattr(service, "_clear_stored_session", lambda session=None: None)
    monkeypatch.setattr(account_dialog, "readonly_instance", lambda: False)
    monkeypatch.setattr(account_dialog, "sync_paused", lambda: True)
    monkeypatch.setattr(
        account_dialog,
        "load_profile",
        lambda: {"login": "dual", "display_name": "双身份", "instance_id": "inst-1"},
    )
    monkeypatch.setattr(account_dialog, "current_instance_id", lambda: "inst-1")
    holder = account_dialog.AccountHolder()
    monkeypatch.setattr(account_dialog, "_holder", holder)
    return account_dialog, holder
def _sync_report(*, admin_new=None, admin_urgent=None, user_unread=None, user_gen=None):
    return SimpleNamespace(
        admin_new_feedback=admin_new,
        admin_urgent_feedback=admin_urgent,
        user_feedback_unread=user_unread,
        user_feedback_generation=user_gen,
        errors=[],
        rows=lambda: [],
        describe=lambda: "ok",
    )


def test_account_holder_tracks_user_and_admin_feedback_independently(qtbot, monkeypatch):
    _, holder = _make_holder(monkeypatch)
    admin_events: list[int] = []
    user_events: list[int] = []
    holder.admin_feedback_changed.connect(admin_events.append)
    holder.user_feedback_changed.connect(user_events.append)

    # 双身份同步返回：管理员待确认=2，用户未读回复=3，两条信号完全独立
    holder._finished("sync", True, _sync_report(admin_new=2, admin_urgent=0, user_unread=3))
    assert holder.admin_new_feedback == 2
    assert holder.user_feedback_unread == 3
    assert admin_events == [2]
    assert user_events == [3]

    # 管理员待确认清零，不得影响用户侧未读回复
    holder._finished("sync", True, _sync_report(admin_new=0, admin_urgent=0, user_unread=3))
    assert holder.admin_new_feedback == 0
    assert holder.user_feedback_unread == 3
    assert admin_events == [2, 0]
    assert user_events == [3]

    # 前向兼容：若旧服务端未返回 user_unread_feedback_replies（report 中为 None），不得误清已有计数
    holder._finished("sync", True, _sync_report(admin_new=1, admin_urgent=0, user_unread=None))
    assert holder.admin_new_feedback == 1
    assert holder.user_feedback_unread == 3
    assert user_events == [3]
    # 模拟在途同步开始于本机已读回写之前：旧快照不得把已清零红点写回（防诈尸）
    stale_gen = holder._user_feedback_generation
    holder.set_user_feedback_unread(0)
    assert holder.user_feedback_unread == 0
    holder._finished(
        "sync",
        True,
        _sync_report(admin_new=0, admin_urgent=0, user_unread=3, user_gen=stale_gen),
    )
    assert holder.user_feedback_unread == 0

    # 模拟本机存在匿名回执未读：sync/state 仅统计账号工单返回 0 时不得清掉匿名回执红点
    from lvjiang.core.feedback import receipts as feedback_receipts
    monkeypatch.setattr(feedback_receipts, "load_receipts", lambda: [{"id": "F-anon", "ticket": "t"}])
    holder.set_receipt_feedback_unread(1)
    assert holder.user_feedback_unread == 1
    holder._finished("sync", True, _sync_report(admin_new=0, admin_urgent=0, user_unread=0))
    assert holder.user_feedback_unread == 1
    # 关闭「我的反馈」回写正数剩余未读后，下一轮账号同步仍不得清掉匿名回执未读
    holder.set_user_feedback_unread(1)
    holder._finished("sync", True, _sync_report(admin_new=0, admin_urgent=0, user_unread=0))
    assert holder.user_feedback_unread == 1
    # 用户通过「我的反馈」看完后显式回写 0，同步清空回执未读
    holder.set_user_feedback_unread(0)
    assert holder.user_feedback_unread == 0

    # 模拟旧服务端（sync/state 正常返回但缺 user_unread_feedback_replies）：触发一次轻量兜底拉取
    fallback_calls: list[bool] = []
    monkeypatch.setattr(holder, "refresh_user_feedback_async", lambda: fallback_calls.append(True))
    holder._legacy_user_feedback_checked = False
    holder._finished("sync", True, _sync_report(admin_new=0, admin_urgent=0, user_unread=None))
    holder._finished("sync", True, _sync_report(admin_new=0, admin_urgent=0, user_unread=None))
    assert len(fallback_calls) == 1

    # 暂停同步 / 未建同步场景下登录恢复后也会自动触发一次轻量未读检查
    holder._user_feedback_checked_once = False
    holder.apply({"account": {"login": "dual", "display_name": "双身份"}, "instance_id": "inst-1"})
    qtbot.waitUntil(lambda: len(fallback_calls) == 2, timeout=3000)

    # 登出后两条计数均归零
    holder.apply(None)
    assert holder.admin_new_feedback == 0
    assert holder.user_feedback_unread == 0
    assert admin_events[-1] == 0
    assert user_events[-1] == 0


def test_menu_bar_shows_separate_user_and_admin_red_pills(qtbot, monkeypatch):
    from lvjiang.ui.main.menu_ops import MenuOpsMixin

    _, holder = _make_holder(monkeypatch)

    class _DummyWindow(MenuOpsMixin, QMainWindow):
        def __init__(self):
            super().__init__()
            self._my_feedback_unread = 0
            self._setup_menu()

        def __getattr__(self, name: str):
            # 菜单动作在单测里只需要可连接的回调占位
            if name.startswith(("_open_", "_on_", "_show_", "_check_", "_select_", "_request_", "_export_")):
                return lambda *_args, **_kwargs: None
            raise AttributeError(name)

    win = _DummyWindow()
    qtbot.addWidget(win)
    win.show()

    assert not win._user_feedback_button.isVisible()
    assert not win._admin_feedback_button.isVisible()

    # 同步后同时存在管理员待确认与用户未读回复：顶部两个胶囊并列独立展示
    holder._finished("sync", True, _sync_report(admin_new=4, admin_urgent=0, user_unread=2))
    assert win._admin_feedback_button.isVisible()
    assert win._user_feedback_button.isVisible()
    assert "4" in win._admin_feedback_button.text()
    assert "2" in win._user_feedback_button.text()
    assert "2" in win._my_feedback_action.text()
    assert "#dc2626" in win._user_feedback_button.styleSheet()

    # 管理员确认清零后，用户红色胶囊仍保持显示
    holder._finished("sync", True, _sync_report(admin_new=0, admin_urgent=0, user_unread=2))
    assert not win._admin_feedback_button.isVisible()
    assert win._user_feedback_button.isVisible()

    # 用户侧清零后，顶部用户胶囊隐藏且菜单项恢复无计数
    holder.set_user_feedback_unread(0)
    assert not win._user_feedback_button.isVisible()
    assert "（" not in win._my_feedback_action.text()


def test_my_feedback_dialog_tracks_remaining_unread_on_mark_read(qtbot, monkeypatch):
    from lvjiang.ui.notices import my_feedback_dialog as mod

    monkeypatch.setattr(mod.feedback_receipts, "mark_local_read", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(mod.feedback_receipts, "ticket_for", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(mod.MyFeedbackDialog, "refresh", lambda self: None)
    monkeypatch.setattr(mod.MyFeedbackDialog, "_load_detail", lambda self: None)

    dialog = mod.MyFeedbackDialog()
    qtbot.addWidget(dialog)
    assert dialog.remaining_unread() is None

    dialog._on_loaded(
        [
            {"id": "F-1", "title": "工单1", "status": "triaged", "unread_replies": 2},
            {"id": "F-2", "title": "工单2", "status": "triaged", "unread_replies": 1},
        ],
        {"count": 3, "items": []},
    )
    assert dialog.remaining_unread() == 3
    _, holder = _make_holder(monkeypatch)
    mark_calls: list[tuple[str, str, list[str]]] = []
    monkeypatch.setattr(
        holder,
        "mark_feedback_read_async",
        lambda fid, *, ticket="", reply_ids=None: mark_calls.append((fid, ticket, list(reply_ids or []))),
    )
    dialog._mark_read({
        "feedback": {"id": "F-1"},
        "replies": [{"id": "r-1"}, {"id": "r-2"}],
    })
    assert dialog.remaining_unread() == 1
    assert mark_calls == [("F-1", "", ["r-1", "r-2"])]
    assert "未读" not in dialog._list.item(0).text()
    assert "未读" in dialog._list.item(1).text()


def test_startup_feedback_check_does_not_downgrade_synced_unread(qtbot, monkeypatch):
    from lvjiang.core.feedback import client as feedback_client
    from lvjiang.core.feedback import receipts as feedback_receipts
    from lvjiang.core.telemetry import consent
    from lvjiang.ui.main.menu_ops import MenuOpsMixin
    from lvjiang.ui.main.startup_ops import StartupOpsMixin

    _, holder = _make_holder(monkeypatch)
    monkeypatch.setattr(consent, "is_offline_mode", lambda: False)
    monkeypatch.setattr(feedback_client, "cached_access_token", lambda: "")
    monkeypatch.setattr(feedback_receipts, "receipt_payloads", lambda: [{"id": "F-r", "ticket": "t"}])
    monkeypatch.setattr(feedback_receipts, "load_receipts", lambda: [{"id": "F-r", "ticket": "t"}])
    monkeypatch.setattr(
        feedback_client,
        "unread_my_feedback",
        lambda **_kwargs: {"count": 2, "items": [{"id": "F-r", "unread_replies": 2}]},
    )

    class _DummyWindow(MenuOpsMixin, StartupOpsMixin, QMainWindow):
        def __init__(self):
            super().__init__()
            self._shutting_down = False
            self._my_feedback_unread = 0
            self._setup_menu()

        def _run_startup_task(self, fn, *, key, on_success=None, on_error=None, dedup_key=None):
            res = fn()
            if on_success is not None:
                on_success(res)

        def _start_telemetry_report_on_startup(self):
            pass

        def __getattr__(self, name: str):
            if name.startswith(("_open_", "_on_", "_show_", "_check_", "_select_", "_request_", "_export_")):
                return lambda *_args, **_kwargs: None
            raise AttributeError(name)

    win = _DummyWindow()
    qtbot.addWidget(win)
    win.show()

    # 同步先于启动反馈检查完成，已把未读写入 5
    holder._finished("sync", True, _sync_report(admin_new=0, admin_urgent=0, user_unread=5))
    assert holder.user_feedback_unread == 5
    assert "5" in win._user_feedback_button.text()
    assert "5" in win._my_feedback_action.text()

    # 启动检查随后以更小的 2 回调：不得把胶囊或菜单改回 2
    win._start_feedback_inbox_check_on_startup()
    assert holder.user_feedback_unread == 5
    assert "5" in win._user_feedback_button.text()
    assert "5" in win._my_feedback_action.text()


def test_receipt_unread_survives_logout_and_clears_when_only_account_unread_read(qtbot, monkeypatch):
    from lvjiang.core.feedback import client as feedback_client
    from lvjiang.core.feedback import receipts as feedback_receipts
    from lvjiang.core.sync import initial as sync_initial

    account_dialog, holder = _make_holder(monkeypatch)
    holder.session.access_token = "tok"

    # 场景 A：本机有已读回执，但本次未读仅来自账号工单；跨端已读后下一轮 sync(0) 必须能清零
    monkeypatch.setattr(feedback_receipts, "load_receipts", lambda: [{"id": "F-read", "ticket": "t"}])
    monkeypatch.setattr(feedback_receipts, "receipt_payloads", lambda: [{"id": "F-read", "ticket": "t"}])
    monkeypatch.setattr(
        feedback_client,
        "unread_my_feedback",
        lambda **_kwargs: {"count": 2, "items": [{"id": "F-acct", "unread_replies": 2}]},
    )
    holder.refresh_user_feedback_async()
    qtbot.waitUntil(lambda: holder.user_feedback_unread == 2, timeout=3000)
    assert holder._receipt_feedback_unread == 0
    holder._finished("sync", True, _sync_report(admin_new=0, admin_urgent=0, user_unread=0))
    assert holder.user_feedback_unread == 0

    # 场景 B：登出保留匿名回执未读，同账号已建同步重登后立即刷新未读而不等 60 秒节拍
    holder.set_receipt_feedback_unread(1)
    holder._finished("sync", True, _sync_report(admin_new=0, admin_urgent=0, user_unread=2))
    assert holder.user_feedback_unread == 2

    holder.apply(None)
    assert holder._receipt_feedback_unread == 1
    assert holder.user_feedback_unread == 1

    monkeypatch.setattr(sync_initial, "sync_established", lambda: True)
    monkeypatch.setattr(account_dialog, "sync_paused", lambda: False)
    holder._startup_sync_done = True
    refresh_calls: list[bool] = []
    monkeypatch.setattr(holder, "refresh_user_feedback_async", lambda: refresh_calls.append(True))

    holder.apply({"account": {"login": "dual", "display_name": "双身份"}, "instance_id": "inst-1"})
    qtbot.waitUntil(lambda: len(refresh_calls) == 1, timeout=3000)
