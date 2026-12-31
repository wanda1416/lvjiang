"""菜单栏混入类 - 菜单构建、主题切换按钮与各对话框入口

对话框一律懒加载（import 写在方法体内）：主窗口启动时没必要把场景编辑器、
图库管理、脚本编辑器这些重量级模块全部拉起来。

依赖主类提供：
    _layout_manager / _user_manager / _user_config / _hotkey_listener、
    _refresh_capture / _refresh_layout_combo / _refresh_user_combo /
    _refresh_reference_space_combo /
    _load_workflow_configs / _refresh_run_button / _refresh_pause_button /
    _main_global_hotkey_bindings / _open_batch_config、
    preview_container / btn_hide_window
"""

import sys
from collections.abc import Callable
from typing import Any, TypeVar, cast

from loguru import logger
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, Qt, QTimer, QUrl
from PyQt6.QtGui import QAction, QActionGroup, QDesktopServices, QResizeEvent
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QMenu,
    QMessageBox,
    QPushButton,
    QToolButton,
    QWidget,
)

from lvjiang.runtime.plugins import get_plugin_host

from ...core.config import load_user_config
from ...i18n import tr
from ..widgets.button_styles import exec_styled_message_box
from ..widgets.theme import THEME_SPECS, get_theme_manager, get_theme_spec
from ._host import _MainWindowMixinBase

_DialogT = TypeVar("_DialogT", bound=QDialog)


class MenuOpsMixin(_MainWindowMixinBase):
    """菜单栏与对话框入口混入类"""

    _account_status_button: QPushButton | None = None
    _defer_menu_corner: bool = False
    _help_menu: Any = None
    _user_config: Any = None

    def _show_modeless_tool(
        self,
        key: str,
        factory: Callable[[], _DialogT],
        on_finished: Callable[[_DialogT], None] | None = None,
    ) -> QDialog | None:
        """原子地打开单实例非模态工具窗口；重复触发只前置现有窗口。

        Qt 窗口只能在 GUI 线程创建，因此 ``opening`` 集合在一次事件循环调用内
        就是原子防重入门闩。它在调用 factory 前写入，连构造函数间接触发同一
        菜单动作的极端情况也不会创建第二个实例。
        """
        windows = getattr(self, "_modeless_tool_windows", None)
        if windows is None:
            windows = {}
            self._modeless_tool_windows = windows
        opening = getattr(self, "_modeless_tool_opening", None)
        if opening is None:
            opening = set()
            self._modeless_tool_opening = opening
        existing = windows.get(key)
        if existing is not None and sip.isdeleted(existing):
            # 某些对话框接受 closeEvent 后会由 WA_DeleteOnClose 直接销毁，
            # 不一定经过 QDialog.finished；旧包装对象绝不能继续调用 Qt API。
            windows.pop(key, None)
            existing = None
        if existing is not None:
            if existing.isMinimized():
                existing.showNormal()
            else:
                existing.show()
            existing.raise_()
            existing.activateWindow()
            return existing
        if key in opening:
            return None

        opening.add(key)
        try:
            dialog = factory()
            dialog.setModal(False)
            dialog.setWindowModality(Qt.WindowModality.NonModal)
            # 窗管层的"永远压在宿主之上"来自**父子关系**，不是窗口类型标志：
            # 带 parent 的顶层窗口在 Windows 上是 owned window，而 owned window
            # 的 Z 序永远高于 owner，改标志位没用（这是第一版没生效的原因）。
            # 这些工具是长时间并排使用的——一边看场景区域、一边在主界面刷新
            # 截图——所以必须真的脱开父子关系，让它按点击顺序排序。
            #
            # 脱开后仍要能回到主窗口：脚本工作台要读当前用户、连接后端和设备
            # 状态。所以显式留一个宿主引用，取代原先的 self.parent()。
            dialog._owner_window = self  # type: ignore[attr-defined]
            flags = dialog.windowFlags()
            # 两参 setParent 才保留窗口标志；单参版本会把它们重置掉
            dialog.setParent(None, flags)
            dialog.setWindowFlag(Qt.WindowType.Dialog, False)
            dialog.setWindowFlag(Qt.WindowType.Window, True)
            # 没有 Qt 父对象后，生命周期靠这里的字典引用 + WA_DeleteOnClose；
            # 主窗口关闭时 _close_modeless_tools 逐个 close，顺序不变。
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            windows[key] = dialog
        finally:
            opening.discard(key)

        callback_called = False

        def forget(*_args) -> None:
            if windows.get(key) is dialog:
                windows.pop(key, None)

        def finish(*_args) -> None:
            nonlocal callback_called
            forget()
            if callback_called:
                return
            callback_called = True
            if on_finished is not None:
                on_finished(dialog)

        # 正常结束时立即释放；覆写 closeEvent 而不发 finished 的窗口由
        # 下次访问前的 sip.isdeleted 检查惰性清理。不要连接 destroyed：
        # C++ 析构期间回调 Python 在部分 PyQt6 版本中可能触发原生崩溃。
        dialog.finished.connect(finish)
        dialog.show()
        return dialog

    def _open_task_diagnostics(self):
        from ...runtime.task_diagnostics import TaskDiagnostics
        from ..task_diagnostics_dialog import TaskDiagnosticsDialog

        if getattr(self, "_task_diagnostics", None) is None:
            self._task_diagnostics = TaskDiagnostics()
        return self._show_modeless_tool(
            "task_diagnostics", lambda: TaskDiagnosticsDialog(self._task_diagnostics, self))

    def _close_modeless_tools(self) -> bool:
        """关闭全部非模态工具；任一窗口拒绝关闭时返回 False。"""
        windows = getattr(self, "_modeless_tool_windows", {})
        for key, dialog in list(windows.items()):
            if sip.isdeleted(dialog):
                if windows.get(key) is dialog:
                    windows.pop(key, None)
                continue
            if dialog.isVisible():
                dialog.close()
                if dialog.isVisible():
                    return False
        return True

    def _setup_menu(self):
        menubar = self.menuBar()
        # macOS 的原生全局菜单栏无法容纳 Qt corner widget；使用窗口内菜单栏
        # 才能保证主题按钮在所有桌面平台都位于菜单同行最右侧。
        if sys.platform == "darwin":
            menubar.setNativeMenuBar(False)

        # ── 通用 ──
        settings_menu = menubar.addMenu(tr("通用"))

        settings_mgmt = QAction(tr("配置管理"), self)
        settings_mgmt.triggered.connect(self._open_settings_manager)
        settings_menu.addAction(settings_mgmt)

        account_mgmt = QAction(tr("账户管理"), self)
        account_mgmt.triggered.connect(self._open_account_manager)
        from ...core.access import is_readonly
        if is_readonly():
            # 只读实例不自动同步（节拍与 account.json 水位只归主实例），但账户页
            # 里仍可手动「立即同步」——它是用户显式点出来的单次动作。
            from ..users.account_dialog import READONLY_SYNC_HINT
            account_mgmt.setToolTip(tr(READONLY_SYNC_HINT))
        settings_menu.addAction(account_mgmt)

        user_mgmt = QAction(tr("用户管理"), self)
        user_mgmt.triggered.connect(self._open_user_manager)
        settings_menu.addAction(user_mgmt)

        scene_editor = QAction(tr("场景管理"), self)
        scene_editor.triggered.connect(self._open_scene_editor)
        settings_menu.addAction(scene_editor)

        reference_mgr = QAction(tr("图库管理"), self)
        reference_mgr.triggered.connect(self._open_reference_manager)
        settings_menu.addAction(reference_mgr)

        map_mgr = QAction(tr("地图管理"), self)
        map_mgr.triggered.connect(self._open_map_manager)
        settings_menu.addAction(map_mgr)

        plugin_mgmt = QAction(tr("插件管理"), self)
        plugin_mgmt.triggered.connect(self._open_plugin_manager)
        settings_menu.addAction(plugin_mgmt)

        # ── 工具 ──
        tools_menu = menubar.addMenu(tr("工具"))
        if tools_menu is not None and tools_menu.menuAction() is not None:
            tools_menu.menuAction().setData("tools")

        ocr_action = QAction(tr("图像识别"), self)
        ocr_action.triggered.connect(self._open_ocr_dialog)
        tools_menu.addAction(ocr_action)

        batch_settings = QAction(tr("批量配置"), self)
        batch_settings.triggered.connect(self._open_batch_config)
        tools_menu.addAction(batch_settings)

        task_params = QAction(tr("任务参数"), self)
        task_params.triggered.connect(
            lambda: MenuOpsMixin._open_task_params(self))
        tools_menu.addAction(task_params)

        diagnostics = QAction(tr("任务诊断"), self)
        diagnostics.triggered.connect(self._open_task_diagnostics)
        tools_menu.addAction(diagnostics)

        # 键位只在 ui/menu_shortcuts 里定义一次：这里按稳定 id 登记动作，
        # 再按用户配置写回快捷键（默认值来自同一份清单）。
        self._menu_actions = {
            "account_mgmt": account_mgmt,
            "user_mgmt": user_mgmt,
            "scene_editor": scene_editor,
            "reference_mgr": reference_mgr,
            "map_mgr": map_mgr,
            "ocr": ocr_action,
            "batch_settings": batch_settings,
            "task_params": task_params,
        }

        # ── 插件菜单（一个插件一个菜单，插在帮助之前）──
        # 插件菜单会把各插件的 UI 模块整体导入，是启动路径上最大的一块同步开销。
        # 菜单栏与宿主动作先建好、窗口先显示，插件菜单等事件循环跑起来后再补。
        self._apply_menu_shortcuts(
            getattr(getattr(self, "_user_config", None), "menu_shortcuts", {}) or {})
        QTimer.singleShot(0, lambda: self._build_plugin_menus(menubar))

        # ── 帮助 ──
        help_menu = menubar.addMenu(tr("帮助"))
        # 插件菜单在事件循环启动后补建、再挪回这里之前，用引用定位插入点。
        self._help_menu = help_menu

        announcements = QAction(tr("查看公告"), self)
        announcements.triggered.connect(self._open_announcements)
        help_menu.addAction(announcements)

        check_update = QAction(tr("检查更新"), self)
        check_update.triggered.connect(self._check_update)
        help_menu.addAction(check_update)

        def update_network_access():
            from ...core.telemetry.consent import is_offline_mode
            offline = is_offline_mode()
            check_update.setEnabled(not offline)
            check_update.setToolTip(tr("离线模式下不能检查更新") if offline else "")
            self._refresh_my_feedback_menu()

        help_menu.aboutToShow.connect(update_network_access)
        update_network_access()

        docs = QAction(tr("打开文档"), self)
        docs.triggered.connect(self._open_docs)
        help_menu.addAction(docs)

        feedback = QAction(tr("反馈与建议"), self)
        feedback.triggered.connect(self._open_feedback)
        help_menu.addAction(feedback)

        self._my_feedback_action = QAction(tr("我的反馈"), self)
        self._my_feedback_action.triggered.connect(self._open_my_feedback)
        help_menu.addAction(self._my_feedback_action)
        self._my_feedback_unread = 0

        sponsor = QAction(tr("支持作者"), self)
        sponsor.triggered.connect(self._open_sponsor)
        help_menu.addAction(sponsor)

        help_menu.addSeparator()

        about = QAction(tr("关于"), self)
        about.triggered.connect(self._show_about)
        help_menu.addAction(about)

        # ── 右上角：用户反馈回复气泡 + 管理员待确认反馈气泡 + 账号状态胶囊 + 主题切换（固定在菜单栏最右侧）──
        # 角标控件会触发首次字体与 QSS 初始化，耗时不稳定；窗口先显示，再补这一行。
        if self._defer_menu_corner:
            QTimer.singleShot(0, lambda: self._build_menubar_corner(menubar))
        else:
            self._build_menubar_corner(menubar)

    def _build_menubar_corner(self, menubar) -> None:
        """构建右上角反馈角标、账号胶囊与主题按钮（可延后到窗口显示后）。"""
        if sip.isdeleted(cast(QWidget, self)) or sip.isdeleted(menubar):
            return
        corner = QWidget(menubar)
        corner_layout = QHBoxLayout(corner)
        corner_layout.setContentsMargins(0, 0, 4, 0)
        corner_layout.setSpacing(6)

        self._user_feedback_button = QPushButton(corner)
        self._user_feedback_button.setObjectName("userFeedbackBadgeButton")
        self._user_feedback_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._user_feedback_button.setFixedHeight(22)
        self._user_feedback_button.setStyleSheet(
            "QPushButton#userFeedbackBadgeButton {"
            "  background-color: #dc2626; color: #ffffff; border: none;"
            "  border-radius: 11px; padding: 0 10px; font-size: 12px; font-weight: 600;"
            "}"
            "QPushButton#userFeedbackBadgeButton:hover { background-color: #b91c1c; }"
        )
        self._user_feedback_button.clicked.connect(self._open_my_feedback)
        self._user_feedback_button.hide()
        corner_layout.addWidget(self._user_feedback_button)
        self._admin_feedback_button = QPushButton(corner)
        self._admin_feedback_button.setObjectName("adminFeedbackBadgeButton")
        self._admin_feedback_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._admin_feedback_button.setFixedHeight(22)
        self._admin_feedback_button.setStyleSheet(
            "QPushButton#adminFeedbackBadgeButton {"
            "  background-color: #be123c; color: #ffffff; border: none;"
            "  border-radius: 11px; padding: 0 10px; font-size: 12px; font-weight: 600;"
            "}"
            "QPushButton#adminFeedbackBadgeButton:hover { background-color: #9f1239; }"
        )
        self._admin_feedback_button.clicked.connect(self._open_admin_console)
        self._admin_feedback_button.hide()
        corner_layout.addWidget(self._admin_feedback_button)

        self._account_status_button = QPushButton(corner)
        self._account_status_button.setObjectName("accountStatusPillButton")
        self._account_status_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._account_status_button.setFixedHeight(22)
        self._account_status_button.clicked.connect(self._open_account_manager)
        corner_layout.addWidget(self._account_status_button)
        self._theme_button = QToolButton(corner)
        self._theme_button.setObjectName("themeToggleButton")
        self._theme_button.setAutoRaise(True)
        self._theme_button.setFixedHeight(28)
        self._theme_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)

        theme_menu = QMenu(self._theme_button)
        theme_group = QActionGroup(theme_menu)
        theme_group.setExclusive(True)
        self._theme_actions: dict[str, QAction] = {}
        for spec in THEME_SPECS:
            action = QAction(tr(spec.label), theme_menu)
            action.setCheckable(True)
            action.triggered.connect(
                lambda _checked=False, theme_key=spec.key: self._select_theme(theme_key)
            )
            theme_group.addAction(action)
            theme_menu.addAction(action)
            self._theme_actions[spec.key] = action
        self._theme_button.setMenu(theme_menu)
        self._theme_menu = theme_menu

        manager = get_theme_manager()
        manager.theme_changed.connect(self._update_theme_button)
        self._update_theme_button(manager.current, refresh_account=False)
        corner_layout.addWidget(self._theme_button)

        menubar.setCornerWidget(corner, Qt.Corner.TopRightCorner)
        # 延后构建发生在窗口 show() 之后：QMenuBar 不会自动显示新建的 corner
        # 控件，必须显式 show，否则账号胶囊与主题切换整块不可见。
        corner.show()

        try:
            from ..users.account_dialog import account_holder
            holder = account_holder()
            holder.admin_feedback_changed.connect(self._update_admin_feedback_button)
            holder.user_feedback_changed.connect(self._refresh_my_feedback_menu)
            holder.changed.connect(self._refresh_account_status_button)
            holder.session_invalidated.connect(self._refresh_account_status_button)
            self._update_admin_feedback_button(holder.admin_new_feedback)
            self._refresh_my_feedback_menu(holder.user_feedback_unread)
        except Exception:  # noqa: BLE001 — 独立单测仅建菜单时允许跳过登录态绑定
            pass
        self._refresh_account_status_button()

    def _refresh_account_status_button(self, *_args: object) -> None:
        """刷新右上角常驻账号状态胶囊（在线 / 离线保留 / 登录失效 / 只读 / 未登录）。"""
        btn = self._account_status_button
        if btn is None or sip.isdeleted(btn):
            return
        tokens = get_theme_spec(get_theme_manager().current).tokens
        try:
            from ..users.account_dialog import account_holder, readonly_instance
            holder = account_holder()
            readonly = readonly_instance()
        except Exception:  # noqa: BLE001 — 独立单测未初始化账户服务时按未登录渲染
            holder = None
            readonly = False

        def _short_name(account: dict | None) -> str:
            if not isinstance(account, dict):
                return ""
            name = str(account.get("display_name") or account.get("login") or "").strip()
            return f"{name[:11]}…" if len(name) > 12 else name

        if holder is not None and holder.session_invalid_notice:
            text = f"● {tr('登录失效')}"
            tip = tr("{reason}\n点击重新登录").format(reason=holder.session_invalid_notice)
            bg, fg, border, hover = "#be123c", "#ffffff", "none", "#9f1239"
            weight = "600"
        elif holder is not None and holder.summary is not None:
            account = holder.summary.get("account") if isinstance(holder.summary, dict) else None
            name = _short_name(account) or _short_name(holder.local_account) or tr("已登录")
            text = f"● {name}"
            full_name = ""
            if isinstance(account, dict):
                full_name = str(account.get("display_name") or account.get("login") or "")
            tip = tr("已登录：{name}\n点击打开账户管理").format(name=full_name or name)
            bg, fg, border, hover = (
                tokens.success_surface,
                tokens.success,
                f"1px solid {tokens.success}",
                tokens.surface_hover,
            )
            weight = "500"
        elif holder is not None and holder.local_account is not None:
            name = _short_name(holder.local_account) or tr("连接中")
            if holder.offline_error:
                text = f"● {tr('离线')}·{name}"
                tip = tr("{reason}\n本地登录态已保留，正在自动重试；点击打开账户管理").format(
                    reason=holder.offline_error
                )
            else:
                text = f"● {tr('连接中')}·{name}"
                tip = tr("正在恢复账号登录态…\n点击打开账户管理")
            bg, fg, border, hover = (
                tokens.warning_surface,
                tokens.warning,
                f"1px solid {tokens.warning}",
                tokens.surface_hover,
            )
            weight = "500"
        elif readonly:
            text = f"● {tr('只读')}"
            tip = tr("只读实例不会自动登录或同步；点击打开账户管理")
            bg, fg, border, hover = (
                tokens.surface_alt,
                tokens.text_muted,
                f"1px solid {tokens.border}",
                tokens.surface_hover,
            )
            weight = "500"
        else:
            text = f"● {tr('未登录')}"
            tip = tr("当前未登录账号；点击登录或同步配置")
            bg, fg, border, hover = (
                tokens.surface_alt,
                tokens.text_muted,
                f"1px solid {tokens.border}",
                tokens.surface_hover,
            )
            weight = "500"

        btn.setText(text)
        btn.setToolTip(tip)
        btn.setAccessibleName(tip)
        btn.setStyleSheet(
            "QPushButton#accountStatusPillButton {"
            f"  background-color: {bg}; color: {fg}; border: {border};"
            f"  border-radius: 11px; padding: 0 9px; font-size: 12px; font-weight: {weight};"
            "}"
            "QPushButton#accountStatusPillButton:hover {"
            f"  background-color: {hover};"
            "}"
        )
        self._relayout_menubar_corner(btn)

    def _relayout_menubar_corner(self, widget: QWidget) -> None:
        """在不收缩菜单栏宽度的前提下，按新尺寸右对齐重排右上角 corner 控件。"""
        widget.adjustSize()
        corner = widget.parentWidget()
        if corner is not None and not sip.isdeleted(corner):
            corner.adjustSize()
        menubar = self.menuBar()
        if menubar is None or sip.isdeleted(menubar):
            return
        # 绝不能调 menubar.adjustSize()：它会瞬间把菜单栏缩到 sizeHint() 宽度，
        # 导致右上角胶囊闪到「帮助」旁边，下一帧再被 QMainWindow 布局弹回最右侧。
        menubar.updateGeometry()
        QCoreApplication.sendEvent(
            menubar, QResizeEvent(menubar.size(), menubar.size())
        )

    def _update_admin_feedback_button(self, count: int) -> None:
        btn = getattr(self, "_admin_feedback_button", None)
        if btn is None or sip.isdeleted(btn):
            return
        if count > 0:
            new_text = tr("待确认反馈 ({count})").format(count=count)
            urgent = 0
            try:
                from ..users.account_dialog import account_holder
                urgent = int(getattr(account_holder(), "admin_urgent_feedback", 0) or 0)
            except Exception:  # noqa: BLE001 — 气泡文案读取加急数失败时仍显示主计数
                urgent = 0
            if urgent > 0:
                new_tip = tr(
                    "控制台有 {count} 条待你确认的反馈，其中 {urgent} 条无法定位（加急）。点击打开网页管理控制台"
                ).format(count=count, urgent=urgent)
            else:
                new_tip = tr("控制台有 {count} 条待你确认的反馈，点击打开网页管理控制台").format(count=count)
            if not btn.isHidden() and btn.text() == new_text and btn.toolTip() == new_tip:
                return
            btn.setText(new_text)
            btn.setToolTip(new_tip)
            btn.show()
        else:
            if btn.isHidden():
                return
            btn.hide()
        self._relayout_menubar_corner(btn)

    def _update_user_feedback_button(self, count: int) -> None:
        btn = self.__dict__.get("_user_feedback_button")
        if btn is None or sip.isdeleted(btn):
            return
        if count > 0:
            new_text = tr("反馈回复 ({count})").format(count=count)
            new_tip = tr("你有 {count} 条未读反馈回复，点击打开「我的反馈」").format(count=count)
            if not btn.isHidden() and btn.text() == new_text and btn.toolTip() == new_tip:
                return
            btn.setText(new_text)
            btn.setToolTip(new_tip)
            btn.show()
        else:
            if btn.isHidden():
                return
            btn.hide()
        self._relayout_menubar_corner(btn)

    def _open_admin_console(self) -> None:
        QDesktopServices.openUrl(QUrl("https://lvjiang.wyxj.net/#/console"))

    def _update_theme_button(self, theme: str, *, refresh_account: bool = True) -> None:
        """更新右上角主题按钮文本、下拉勾选态与辅助说明。"""
        btn = getattr(self, "_theme_button", None)
        if btn is None or sip.isdeleted(btn):
            return
        spec = get_theme_spec(theme)
        label = tr(spec.label)
        btn.setText(f"{spec.icon} {label}")
        tip = tr("切换界面主题（当前：{name}）").format(name=label)
        btn.setToolTip(tip)
        btn.setAccessibleName(tip)
        action = getattr(self, "_theme_actions", {}).get(spec.key)
        if action is not None and not sip.isdeleted(action):
            action.setChecked(True)
        if refresh_account:
            self._refresh_account_status_button()
        self._relayout_menubar_corner(btn)

    def _select_theme(self, theme: str) -> None:
        normalized = get_theme_manager().apply(theme)
        from ...core.config import save_settings

        save_settings({"theme": normalized})

    # ─── 对话框 ──────────────────────────────────────────────

    def register_menu_action(
        self,
        item_id: str,
        action: QAction,
        *,
        default_shortcut: str = "",
        group: str = "工具",
        label: str = "",
    ) -> None:
        """供插件登记可配置快捷键的宿主菜单动作（能力 ``menu_shortcuts`` v1）。"""
        from ...core.config.menu_shortcuts import ZONE_CORE_MENU, MenuItem
        from ..menu_shortcuts import register_menu_item

        register_menu_item(
            MenuItem(
                item_id=item_id,
                owner=ZONE_CORE_MENU,
                default=default_shortcut,
                group=group,
                label=label or action.text(),
            )
        )
        if hasattr(self, "_menu_actions") and isinstance(self._menu_actions, dict):
            self._menu_actions[item_id] = action

    def _open_ocr_dialog(self):
        from ..ocr import OCRDialog
        dialog = OCRDialog(self, refresh_callback=self._refresh_capture)
        dialog.exec()

    def _open_task_params(self):
        """打开「全部用户 × 全部日常任务」的参数与跳过声明编辑器。"""
        from ..settings.task_params_dialog import TaskParamsDialog
        self._show_modeless_tool(
            "task_params", lambda: TaskParamsDialog(self))

    def register_task_history_opener(self, opener) -> None:
        """供 ``task_history`` 插件注册跨插件打开任务历史窗口的回调（能力 ``execution_history`` v1）。"""
        self._task_history_opener = opener

    def _open_task_history(self, task_run_id: str = "") -> bool:
        """委托已注册的任务历史插件打开查询窗口；未加载插件时返回 ``False``。"""
        opener = self._task_history_opener if hasattr(self, "_task_history_opener") else None
        if not callable(opener):
            return False
        return bool(opener(task_run_id=task_run_id))

    def _open_scene_editor(self):
        from ..scene_editor import SceneEditorDialog
        self._show_modeless_tool(
            "scene_editor",
            lambda: SceneEditorDialog(
                layout_manager=self._layout_manager,
                initial_layout_key=str(
                    self.layout_combo.currentData() or ""),
                refresh_callback=self._refresh_capture,
                parent=self,
            ),
            # 场景管理只会新增、删除或重命名布局条目；它内部正在查看哪个布局
            # 不能覆盖主页面（尤其是方案锁定后）的活动选择。
            lambda _dialog: self._refresh_layout_combo(
                preferred_key=str(self.layout_combo.currentData() or "")),
        )

    def _open_map_manager(self):
        from ..map_manager import MapManagerDialog

        def open_scene_editor(scene_key: str) -> None:
            # 坐标标定只有场景编辑器一个入口；打开后定位到该地图的 HUD 场景。
            self._open_scene_editor()
            editor = self._modeless_tool_windows.get("scene_editor")
            if editor is not None and hasattr(editor, "_select_scene"):
                editor._select_scene(scene_key)

        self._show_modeless_tool(
            "map_manager",
            lambda: MapManagerDialog(
                parent=self,
                screenshot_callback=self._refresh_capture,
                layout_manager=self._layout_manager,
                open_scene_editor=open_scene_editor,
            ),
        )

    def _open_reference_manager(self):
        from ..reference import ReferenceManagerDialog

        def finished(dialog: ReferenceManagerDialog) -> None:
            # 管理器内仍保留空间选择；关闭后同步可能新增/删除/激活的空间。
            self._refresh_reference_space_combo()
            if dialog.data_changed:
                # 工作流引擎按运行生命周期持有 reference 服务；下次运行会加载新数据。
                self.statusBar().showMessage(tr("图库已刷新"), 3000)

        self._show_modeless_tool(
            "reference_manager",
            lambda: ReferenceManagerDialog(
                parent=self,
                screenshot_callback=self._refresh_capture,
            ),
            finished,
        )

    def _show_about(self):
        from ..notices.about_dialog import AboutDialog
        dialog = AboutDialog(self)
        dialog.exec()

    def _open_announcements(self):
        """打开公告中心：先显示缓存，并在窗口内异步获取最新内容。"""
        from ...core.updates.announcement import (
            load_cached_manifest,
            mark_notice_version,
        )
        from ..notices.announcement_dialog import AnnouncementDialog

        dialog = AnnouncementDialog(load_cached_manifest(), parent=self)
        dialog.refresh()
        dialog.exec()
        # 帮助入口中用户已经实际看过当前窗口内容，关闭后记录其版本。
        if dialog.manifest is not None:
            mark_notice_version(dialog.manifest.notice_version)

    def _check_update(self):
        """直接检查更新（帮助菜单 → 检查更新）"""
        from PyQt6.QtWidgets import QMessageBox

        from ...core.telemetry.consent import is_offline_mode
        from ...core.updates.release import (
            fetch_latest_release,
            get_version,
            is_newer_version,
        )
        from ..notices.update_dialog import UpdateDialog
        if is_offline_mode():
            QMessageBox.information(self, tr("检查更新"), tr("当前为离线模式，请关闭离线模式后检查更新"))
            return
        scope = self._get_ui_async_scope()
        if scope.has_active("menu:update"):
            return

        def on_finished(release):
            if getattr(self, "_shutting_down", False):
                return
            current_version = get_version()

            if is_newer_version(release.version, current_version):
                UpdateDialog(release, self).exec()
            else:
                box = QMessageBox(
                    QMessageBox.Icon.Information,
                    tr("已是最新版本"),
                    tr("当前版本 v{current} 已是最新版本").format(current=current_version),
                    QMessageBox.StandardButton.Ok,
                    self,
                )
                exec_styled_message_box(box)

        def on_error(exc: Exception):
            if getattr(self, "_shutting_down", False):
                return
            box = QMessageBox(
                QMessageBox.Icon.Warning,
                tr("检查更新失败"),
                str(exc),
                QMessageBox.StandardButton.Ok,
                cast(QWidget, self),
            )
            exec_styled_message_box(box)

        scope.run(
            fetch_latest_release,
            on_success=on_finished,
            on_error=on_error,
            key="menu:update",
            lane="network",
            dedup_key="update:latest",
        )
    def _open_docs(self):
        """打开 GitHub 文档"""
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        from ...core.updates.release import GITHUB_REPO
        QDesktopServices.openUrl(QUrl(f"https://github.com/{GITHUB_REPO}/blob/master/docs/60-guide/README.md"))

    def _refresh_my_feedback_menu(self, count: int | None = None) -> None:
        if count is not None:
            self._my_feedback_unread = max(0, int(count))
        unread = int(getattr(self, "_my_feedback_unread", 0) or 0)
        action = getattr(self, "_my_feedback_action", None)
        if action is not None:
            if unread:
                action.setText(tr("我的反馈（{n}）").format(n=unread))
            else:
                action.setText(tr("我的反馈"))
        self._update_user_feedback_button(unread)

    def _open_my_feedback(self, *args, attach_session=None, focus_id: str = "", diagnostics=None):
        """打开独立的「我的反馈」对话框，不并入提交反馈窗口。"""
        from ..notices.my_feedback_dialog import MyFeedbackDialog
        service = diagnostics if diagnostics is not None else getattr(self, "_task_diagnostics", None)
        dialog = MyFeedbackDialog(
            self,
            attach_session=attach_session,
            focus_id=focus_id,
            diagnostics=service,
        )
        dialog.exec()
        remaining = dialog.remaining_unread()
        if remaining is not None:
            self._refresh_my_feedback_menu(remaining)
            try:
                from ..users.account_dialog import account_holder
                account_holder().set_user_feedback_unread(
                    remaining,
                    receipt_unread=dialog.remaining_receipt_unread(),
                )
            except Exception:  # noqa: BLE001 — 独立单测未初始化账户服务时允许跳过回写
                pass

    def _open_feedback(self, *args, preselect_session=None, diagnostics=None, task_run_id=""):
        """打开反馈规范与反馈渠道对话框。"""
        from ..notices.feedback_dialog import FeedbackDialog
        service = diagnostics if diagnostics is not None else getattr(
            self, "_task_diagnostics", None
        )
        dialog = FeedbackDialog(
            self,
            diagnostics=service,
            preselect_session=preselect_session,
            task_run_id=task_run_id,
        )
        dialog.exec()

    def _open_sponsor(self):
        """打开赞助对话框：微信 / 支付宝收款码与站点赞助页入口。"""
        from ..notices.sponsor_dialog import SponsorDialog
        dialog = SponsorDialog(self)
        dialog.exec()

    def _open_account_manager(self):
        """账户管理：登录、注销、改密码、同步与账号信息；与游戏用户管理无关。

        只读实例也开这个页：能看账户、能手动「立即同步」，只把账户操作禁掉
        （禁用原因由对话框自己写明，不再弹一句「请在主实例操作」把人挡在门外）。
        """
        from ..users.account_dialog import AccountManagerDialog
        AccountManagerDialog(self).exec()

    def _open_user_manager(self):
        from ..users.user_manager_dialog import UserManagerDialog
        dialog = UserManagerDialog(
            self._user_manager,
            self,
            screenshot_callback=self._refresh_capture,
        )
        user_info_tab = getattr(self, "_user_info_tab", None)
        if user_info_tab is not None:
            dialog.avatar_changed.connect(
                lambda _username, _filename: user_info_tab._refresh_current_user())
        dialog.exec()
        self._refresh_user_combo()

    def _open_plugin_manager(self) -> None:
        from ..plugins_dialog import PluginManagerDialog

        dialog = PluginManagerDialog(cast(QWidget, self))
        dialog.restart_requested.connect(self._on_settings_restart_requested)
        dialog.exec()

    def _open_settings_manager(self):
        from ..settings.dialog import SettingsDialog
        dialog = SettingsDialog(self)
        dialog.hotkeys_saved.connect(self._apply_hotkey_settings)
        dialog.menu_shortcuts_saved.connect(self._apply_menu_shortcuts)
        dialog.font_sizes_saved.connect(self._apply_font_size_settings)
        dialog.android_apps_saved.connect(self._apply_android_app_settings)
        # 方案增删改后立刻重建顶部下拉，不用等下次启动
        dialog.plans_saved.connect(self._refresh_plan_combo)
        dialog.restart_requested.connect(self._on_settings_restart_requested)
        dialog.remote_config_sync_requested.connect(self._request_remote_config_sync)
        if dialog.exec():
            # 保存后重新加载配置；已创建的输入后端延迟参数在下次创建时生效
            active_hotkeys = self._user_config.hotkeys
            self._user_config = load_user_config()
            # 热键在点击保存时已独立切换；其他配置重载不得
            # 覆盖切换失败时仍可用的运行期键位。
            self._user_config.hotkeys = active_hotkeys
            self._android_connection_draft.capture_method = (
                self._user_config.android_capture_method)
            self._android_connection_draft.device_execution = (
                self._user_config.android_input_method == "device_gesture")
            if self._backend == "adb":
                self._refresh_connection_draft_ui("adb")
            self.statusBar().showMessage(tr("配置已保存"), 3000)

    def _on_settings_restart_requested(self) -> None:
        from PyQt6.QtCore import QTimer

        QTimer.singleShot(0, self._restart_application)

    def _request_remote_config_sync(self) -> None:
        """激活码或在线配置开关刚变化：立刻补一轮下载，装进配置仍在下次启动。"""
        from ...core.access import is_readonly

        if is_readonly():
            return
        from ...core.config.remote import request_background_sync

        request_background_sync()

    def _restart_application(self) -> None:
        """经由主窗口正常关闭清理后原地重启；若被运行中任务阻止则取消重启标记。"""
        from ...core.restart import (
            cancel_application_restart,
            request_application_restart,
        )

        request_application_restart()
        self.close()
        if self.isVisible():
            cancel_application_restart()

    def _apply_android_app_settings(self, values: dict) -> None:
        """安卓应用注册表保存后立即替换运行期快照，无需重启程序。"""
        from ...core.config import parse_android_apps

        apps = parse_android_apps(values)
        self._user_config.android_apps = apps
        # 正在持有的引擎也可能稍后才执行 app 指令；同步替换并清除绑定旧
        # 注册表的控制器。新建引擎则会直接使用上面的最新 UserConfig。
        manager = getattr(self, "_run_manager", None)
        engines = (
            [run.engine for run in manager.all_runs() if run.engine is not None]
            if manager is not None else [])
        if not engines:
            engine = getattr(self, "_current_engine", None)
            engines = [engine] if engine is not None else []
        for engine in engines:
            engine._android_apps = dict(apps)
            engine._android_app_controller = None
            engine._app_controller = None

    def _apply_font_size_settings(self, values: dict) -> None:
        """保存字体设置后立即应用到两个用户页面。"""
        from ...core.config import FontSizeConfig

        font_sizes = FontSizeConfig(**values)
        self._user_config.font_sizes = font_sizes
        profile_tab = getattr(self, "_profile_tab", None)
        if profile_tab is not None:
            profile_tab.apply_content_font_size(font_sizes.user_overview)
        user_info_tab = getattr(self, "_user_info_tab", None)
        if user_info_tab is not None:
            user_info_tab.apply_content_font_size(font_sizes.user_info)

    def _build_plugin_menus(self, menubar) -> None:
        """把插件菜单补进菜单栏（事件循环启动后调用，避免拖慢窗口显示）。

        每个 builder 单独占一个事件循环轮次：窗口先能响应，菜单再逐个补齐。
        """
        if sip.isdeleted(cast(QWidget, self)) or sip.isdeleted(menubar):
            return
        queue = list(get_plugin_host().menu_builders())

        def build_next() -> None:
            if sip.isdeleted(cast(QWidget, self)) or sip.isdeleted(menubar):
                return
            if queue:
                builder = queue.pop(0)
                try:
                    builder(self, menubar)
                except Exception:  # noqa: BLE001
                    logger.exception("menu builder 执行失败")
                QTimer.singleShot(0, build_next)
                return
            self._finish_plugin_menus(menubar)

        build_next()

    def _finish_plugin_menus(self, menubar) -> None:
        """插件菜单全部到位后恢复顺序并应用快捷键。"""
        # 插件菜单是晚到的，先统一挪回「帮助」之前，保持菜单顺序稳定。
        help_menu = self._help_menu
        if help_menu is not None and not sip.isdeleted(help_menu):
            help_action = help_menu.menuAction()
            actions = list(menubar.actions())
            if help_action in actions:
                trailing = actions[actions.index(help_action) + 1:]
                for action in trailing:
                    menubar.removeAction(action)
                for action in trailing:
                    menubar.insertAction(help_action, action)
        # 插件 menu_builders 可能通过 register_menu_action 登记快捷键条目，
        # 统一在插件菜单构建完成后一次性应用用户覆盖与默认快捷键。
        self._apply_menu_shortcuts(
            getattr(self._user_config, "menu_shortcuts", {}) or {})

    def _apply_menu_shortcuts(self, overrides: dict[str, str]) -> None:
        """把键位写到已登记的菜单动作上；保存后即时生效，无需重启。"""
        from ..menu_shortcuts import apply_shortcuts

        apply_shortcuts(getattr(self, "_menu_actions", {}), overrides or {})

    def _apply_hotkey_settings(self, values: dict) -> None:
        """保存热键后重建全局注册并刷新相关界面文案。"""
        from ...core.config import HotkeyConfig

        hotkeys = HotkeyConfig(**values)
        if hotkeys == self._user_config.hotkeys:
            return
        from ...core.access import is_readonly
        if is_readonly():
            self._user_config.hotkeys = hotkeys
            self._refresh_run_button()
            self._refresh_pause_button()
            return

        old_hotkeys = self._user_config.hotkeys
        old_listener = self._hotkey_listener

        # 先起新的一套，失败时旧通道仍可用，不会把当前进程留在无全局热键的
        # 半切换状态。pynput 的启动会连 X（Linux 上 X 不可用时 Xlib 的阻塞
        # connect 会一直挂住），所以它走后台线程，GUI 线程只负责切换状态。
        self._user_config.hotkeys = hotkeys
        try:
            native_ok = self._register_native_hotkeys()
        except Exception as exc:
            self._user_config.hotkeys = old_hotkeys
            logger.error(f"热键立即生效失败: {exc}")
            QMessageBox.warning(
                cast(QWidget, self), tr("热键设置"),
                tr("新热键已保存，但当前进程重建全局监听失败；"
                   "本次运行继续使用原热键，重启后将重试新设置。"))
            return

        if not native_ok:
            self._start_pynput_listener_async(old_listener=old_listener, notify=True)
            return

        self._hotkey_listener = None
        self._global_hotkeys_active = True
        self._stop_listener_safely(old_listener)
        self._refresh_run_button()
        self._refresh_pause_button()
        status_bar = self.statusBar()
        assert status_bar is not None
        status_bar.showMessage(tr("热键已更新并立即生效"), 3000)

    def _on_toggle_preview(self, checked: bool):
        self._preview_enabled = checked
        self.preview_container.setVisible(checked)
        self.btn_hide_window.setText(
            tr("隐藏预览") if checked else tr("显示预览"))
        if checked:
            # 展开时只显示目标已有缓存；需要最新画面由“刷新”按钮显式触发。
            self._refresh_active_target_ui()
