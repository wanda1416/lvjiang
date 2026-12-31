"""通用主窗口。

包含完整的基础功能：
- 用户管理、场景管理、图库管理、图像识别
- 窗口/设备扫描与定位
- 工作流加载、执行
- 运行日志面板
- 全局热键（默认 F9 开始、F10 结束、F11 暂停/恢复；按键位可在配置管理→
  热键设置里改，保存后立即生效；定位/连接后回调方生效）

插件通过 hooks 机制扩展左侧/右侧 Tab 和菜单项。
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any, cast

from loguru import logger
from PyQt6.QtCore import QEvent, QObject, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStyle,
    QStyleOptionComboBox,
    QSystemTrayIcon,
    QTabWidget,
    QTreeWidget,
    QVBoxLayout,
    QWidget,
)

from lvjiang.runtime.plugins import get_plugin_host
from lvjiang.ui.widgets.combo_box import AutoWidthComboBox

from ...core.config import load_available_envs, load_env, load_user_config
from ...core.config.users import SessionManager
from ...core.layout.manager import LayoutConfigManager
from ...core.reference_db import ReferenceDatabase
from ...core.tasks import spawn_daemon_thread
from ...core.users.document import UserConfigManager
from ...i18n import tr
from ...runtime.plugins.runtime import (
    PluginRuntimePort,
    RunEventListener,
    SubmissionRouter,
)
from ..execution.overlay import BorderOverlay
from ..widgets.button_styles import (
    apply_button_style,
    apply_execution_button_style,
)
from ..widgets.layout_helpers import fit_combo_popup_to_contents
from ..widgets.misc import TrimmedLogEdit
from .capture_ops import CaptureOpsMixin
from .execution_targets import (
    AndroidConnectionDraft,
    ExecutionTargetRegistry,
    WindowConnectionDraft,
)
from .menu_ops import MenuOpsMixin
from .run_control import (
    LOCK_REASON_PLAN,
    RunControlMixin,
)
from .startup_ops import StartupOpsMixin
from .title import compose_window_title
from .tray_ops import TrayOpsMixin
from .ui_state import UiStateMixin
from .window_ops import WindowOpsMixin, bg_capture_tip


class _LogBridge(QObject):
    """信号桥：将后台线程的日志安全转发到主线程"""
    append_log = pyqtSignal(object)


_TOP_COMBO_CHARACTER_CAPACITY = 6
_PLAN_CONTEXT_LOCK_MESSAGE = tr(
    "当前正在使用方案，如需手动调整请先切换为「自定义」")

_LOCK_MESSAGES = (
    (LOCK_REASON_PLAN, _PLAN_CONTEXT_LOCK_MESSAGE),
)


class _ContextComboBox(AutoWidthComboBox):
    """顶部上下文选择器：用户交互可按「原因」锁定。

    锁定原因可以叠加（批量运行中 + 选中了方案），任一存在即锁定，解除其中
    一个不会影响另一个——批量结束时的无条件解锁不能把方案锁一起解掉。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lock_reasons: set[str] = set()
        self.installEventFilter(self)

    def set_locked(self, reason: str, locked: bool) -> None:
        if locked:
            self._lock_reasons.add(reason)
        else:
            self._lock_reasons.discard(reason)
        is_locked = bool(self._lock_reasons)
        self.setEnabled(not is_locked)
        self.setCursor(
            Qt.CursorShape.ForbiddenCursor if is_locked
            else Qt.CursorShape.ArrowCursor
        )
        self.setToolTip(self.lock_message())

    def is_locked(self) -> bool:
        return bool(self._lock_reasons)

    def lock_message(self) -> str:
        for reason, message in _LOCK_MESSAGES:
            if reason in self._lock_reasons:
                return message
        return ""

    def eventFilter(self, watched, event):
        if watched is self and self._lock_reasons:
            if event.type() == QEvent.Type.MouseButtonPress:
                notice = getattr(self, "_lock_notice", None)
                if notice is None or not notice.isVisible():
                    notice = QMessageBox(
                        QMessageBox.Icon.Information,
                        tr("提示"),
                        self.lock_message(),
                        QMessageBox.StandardButton.Ok,
                    )
                    notice.setModal(False)
                    notice.setWindowModality(Qt.WindowModality.NonModal)
                    notice.setAttribute(
                        Qt.WidgetAttribute.WA_DeleteOnClose, True
                    )
                    self._lock_notice = notice
                    notice.finished.connect(
                        lambda _code, item=notice: setattr(
                            self, "_lock_notice", None
                        ) if self._lock_notice is item else None
                    )
                    notice.show()
                else:
                    notice.raise_()
                    notice.activateWindow()
            if event.type() in (
                QEvent.Type.MouseButtonPress,
                QEvent.Type.MouseButtonRelease,
                QEvent.Type.MouseButtonDblClick,
            ):
                return True
        return super().eventFilter(watched, event)


def _set_combo_character_capacity(
    combo: QComboBox,
    character_count: int = _TOP_COMBO_CHARACTER_CAPACITY,
    *,
    expanding: bool = False,
) -> int:
    """Fix a combo width that leaves room for N full-width Chinese characters.

    ``setMinimumContentsLength`` is based on an average Latin glyph and can still
    truncate CJK text.  Ask the active Qt style to add its frame and arrow chrome
    around an explicitly measured full-width text area instead.

    ``expanding=True`` 时该宽度只作为**下限**，控件随所在分栏一起变宽——
    左侧分栏拉宽后，长脚本名就能完整显示，而不是恒定停在下限宽度上。
    """
    metrics = combo.fontMetrics()
    content = QSize(
        metrics.horizontalAdvance("汉" * character_count),
        metrics.height(),
    )
    option = QStyleOptionComboBox()
    option.initFrom(combo)
    option.editable = combo.isEditable()
    option.frame = combo.hasFrame()
    style = combo.style()
    assert style is not None
    width = style.sizeFromContents(
        QStyle.ContentsType.CT_ComboBox,
        option,
        content,
        combo,
    ).width()
    if expanding:
        combo.setMinimumWidth(width)
        combo.setMaximumWidth(16777215)   # 撤掉可能存在的固定宽
        policy = combo.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Policy.Expanding)
        combo.setSizePolicy(policy)
    else:
        combo.setFixedWidth(width)

    def _refresh_popup_width(*_args) -> None:
        longest = max(
            (metrics.horizontalAdvance(combo.itemText(index))
             for index in range(combo.count())),
            default=0,
        )
        popup_width = style.sizeFromContents(
            QStyle.ContentsType.CT_ComboBox,
            option,
            QSize(longest, metrics.height()),
            combo,
        ).width() + 12
        view = combo.view()
        assert view is not None
        view.setMinimumWidth(max(width, popup_width))

    model = combo.model()
    assert model is not None
    model.rowsInserted.connect(_refresh_popup_width)
    model.modelReset.connect(_refresh_popup_width)
    model.dataChanged.connect(_refresh_popup_width)
    _refresh_popup_width()
    return width


def _create_workflow_note_label() -> QLabel:
    """创建脚本说明标签；按左侧 Tab 可用宽度自动换行。"""
    label = QLabel()
    label.setObjectName("workflowNote")
    label.setWordWrap(True)
    label.setAlignment(
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
    label.setTextInteractionFlags(
        Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setStyleSheet("padding: 2px 4px;")
    label.setVisible(False)
    return label

class MainWindow(
    WindowOpsMixin,
    RunControlMixin,
    CaptureOpsMixin,
    TrayOpsMixin,
    StartupOpsMixin,
    MenuOpsMixin,
    UiStateMixin,
    QMainWindow,
):
    """通用主窗口。

    从全局注册表读取扩展点，由插件在启动时注入：
    ``left_tab_builders`` / ``right_tab_builders`` / ``menu_builders``。
    插件页面通过宿主 API（active_user_name / is_running / request_stop /
    append_log / run_workflow_implementation）与信号（automation_state_changed /
    user_changed）与主窗口交互，不直接触碰私有属性。
    """

    # 全局热键信号
    f9_pressed = pyqtSignal()
    f10_pressed = pyqtSignal()
    pause_pressed = pyqtSignal()
    # 最小化/唤回请求：热键回调跑在 pynput 监听线程，只能发信号，
    # 由主线程的槽去切换窗口可见性。
    toggle_window_requested = pyqtSignal()
    _pause_acknowledged = pyqtSignal(str)
    _batch_tab_placeholder: Any = None
    _profile_placeholder: Any = None
    _user_info_placeholder: Any = None
    # 内置懒加载占位页沿用真实页类名作为稳定 key，兼容已保存的 interface.json。
    _PAGE_KEY_BATCH = "BatchTab"
    _PAGE_KEY_PROFILE = "ProfileTab"
    _PAGE_KEY_USER_INFO = "UserInfoTab"
    _scrcpy_frame_ready = pyqtSignal(str, object)
    # pynput 监听器在后台线程启动；(新监听器, 被替换的旧监听器)，None 表示未就绪。
    _hotkey_listener_ready = pyqtSignal(object, object)
    # 宿主信号：自动化状态（含暂停中/结束中过渡态）与用户切换
    automation_state_changed = pyqtSignal(str)
    run_instance_state_changed = pyqtSignal(str, str, str)
    run_progress_updated = pyqtSignal(str, object)
    concurrency_changed = pyqtSignal(int)
    user_changed = pyqtSignal(str)
    # app 业务事件统一走带命名空间的 AppEvent 信封。
    app_event = pyqtSignal(object)

    def __init__(self) -> None:
        super().__init__()
        # 构造期间禁止重绘，防止 adjustSize / resize 等操作
        # 在 show() 之前触发 DWM 短暂渲染出一帧小窗口
        self.setUpdatesEnabled(False)

        # 标题
        title = compose_window_title()
        self.setWindowTitle(title)
        self.setMinimumSize(1000, 700)

        # ── 状态属性 ──
        self._target_window = None
        self._scanned_windows = []
        self._execution_targets = ExecutionTargetRegistry()
        from ...core.license import has_feature
        from ...runtime.execution import ExecutionGate
        from .execution_runs import ExecutionRunManager
        self._run_manager = ExecutionRunManager(
            lv1_check=lambda: has_feature("lv1"),
            parallel_enabled=True,
        )
        self._execution_gate = ExecutionGate(
            parallel_enabled=True,
            lv1_check=lambda: has_feature("lv1"),
        )
        self._current_run_context = None
        self._pause_event = None
        self._candidate_backend = "windows"
        self._running_target_id = None
        self._running_target_snapshot = None
        self._device = None
        self._device_ready = False
        self._stop_requested = False
        self._current_worker = None
        self._overlay = BorderOverlay()
        self._red_box_flash_timer = QTimer(self)
        self._red_box_flash_timer.setSingleShot(True)
        self._red_box_flash_timer.timeout.connect(self._hide_red_box_after_locate)
        self._capture = None
        self._last_capture = None
        self._close_cleanup_started = False
        self._shutting_down = False
        self._modeless_tool_windows = {}
        self._modeless_tool_opening = set()
        self._task_diagnostics = None
        self._update_checker = None
        self._workflow_configs = []
        self._workflow_env = ""
        self._displayed_script_id = ""
        self._custom_context = None
        self._effective_param_form: Any = None
        self._global_param_form: Any = None
        self._param_save_timer = None
        self._target_columns_resizing = False
        self._device_worker = None
        self._device_thread = None
        self._device_connect_seq = 0
        self._latest_connect_seq_by_target: dict[str, int] = {}
        self._candidate_connect_worker = None
        self._adb_target_device_refs: dict[str, Any] = {}
        self._connection_recovery_dialogs: dict[str, Any] = {}
        self._target_recovery_state_by_target: dict[str, Any] = {}
        self._channel_banner_text_by_target: dict[str, str] = {}
        self._stream_recheck_bridges_by_target: dict[str, Any] = {}

        # ── 管理器 ──
        self._user_manager = UserConfigManager()
        self._session_manager = SessionManager()
        self._layout_manager = LayoutConfigManager()
        self._reference_db = ReferenceDatabase()
        self._user_config = load_user_config()
        self._window_connection_draft = WindowConnectionDraft(
            background_input=self._user_config.desktop_background_input,
            background_capture=self._user_config.desktop_background_capture,
        )
        self._android_connection_draft = AndroidConnectionDraft(
            capture_method=self._user_config.android_capture_method,
            device_execution=(
                self._user_config.android_input_method == "device_gesture"),
        )
        self._backend = None
        self._cleanup_callbacks: list = []  # 插件注册的关闭时清理回调
        self._close_guards: list = []  # 插件注册的关闭前确认守卫
        self._plugin_states: dict[str, dict[str, Any]] = {}
        # 插件的统一投递路由器与运行事件监听器；宿主只做转发，不解析内部结构。
        self._submission_router: SubmissionRouter | None = None
        self._run_event_listeners: list[RunEventListener] = []
        # 左侧批量页早于右侧日志页构建；脚本配置告警可能在此期间产生。
        from .run_logs import RunLogEvent
        self._log_buffer: list[RunLogEvent] = []
        self._log_min_level = 20
        # 预览默认关闭。解码线程只在用户展开预览后才向 UI 投递帧，避免隐藏的
        # 视频流占满事件队列，拖慢执行目标和左侧任务视图切换。
        self._preview_enabled = False
        self._preview_frame_emit_at: dict[str, float] = {}

        # ── OCR / 输入 ──
        from ...core.ocr.engine import OCREngine
        self._ocr = OCREngine()
        # 非 Windows 时返回 None（无桌面投屏后端，仅支持 ADB 模式）
        from ...core.platforms import create_desktop_input
        self._win_input = create_desktop_input(input_sim=self._user_config.input_sim)
        self._input = self._win_input
        self._workflow_configs: list[dict[str, Any]] = []

        # ── 构建 UI ──
        # 右上角角标延后到窗口显示后构建：它触发首次字体与 QSS 初始化，耗时不稳定。
        self._defer_menu_corner = True
        self._setup_menu()
        self._setup_ui()
        self._init_plugin_lifecycle()
        self._build_tray_icon()
        self.run_progress_updated.connect(  # type: ignore[call-arg]
            self._on_run_progress_updated, Qt.ConnectionType.QueuedConnection,
        )
        self._progress_tick_timer = QTimer(self)
        self._progress_tick_timer.setInterval(1000)
        self._progress_tick_timer.timeout.connect(self._on_progress_tick)
        # 启动即后台恢复账号登录态并预取数据；账户管理对话框因此开箱即已登录。
        # 只读实例由 restore_async 内部直接跳过（不碰凭据库、不联网）。
        from ..users.account_dialog import account_holder, ensure_account_restored
        account_holder().session_invalidated.connect(self._on_account_session_invalidated)
        ensure_account_restored()
        if not self._user_manager.list_users():
            bar = self.statusBar()
            if bar is not None:
                from ...core.access import is_readonly
                bar.showMessage(tr(
                    "尚未创建用户：请在「用户管理」中创建用户"
                    if is_readonly() else
                    "尚未创建用户：请在「账户管理」登录同步，或在「用户管理」中创建用户"))
        self._refresh_run_button()
        self._refresh_user_combo()
        self._refresh_layout_combo()
        # 必须排在布局之后：恢复选中方案要往已填充的布局下拉里选值。
        self._refresh_plan_combo()
        self._load_workflow_configs()
        self._restore_daily_config()

        # ── 全局热键（默认 F9-F11；回调内按后端就绪门控，定位/连接后方生效）──
        self.f9_pressed.connect(self._on_f9_start)
        self.f10_pressed.connect(self._request_stop)
        self.pause_pressed.connect(self._on_pause_resume)
        self.toggle_window_requested.connect(self._toggle_window_visibility)
        self._pause_acknowledged.connect(self._on_pause_acknowledged)
        self._scrcpy_frame_ready.connect(self._on_scrcpy_frame_ui)
        # 启动全局热键（内部先安装 pynput 防护补丁）；
        # macOS 未授权、或系统热键注册失败且 pynput 也不可用时降级为窗口内热键
        # （keyPressEvent 使用当前配置）。_global_hotkeys_active 记录"全局通道
        # 是否真的在工作"，窗口内兜底绝不能与它同时响应同一次按键。
        self._global_hotkeys_active = False
        self._hotkey_listener: Any = None
        self._hotkey_notify_pending = False
        self._hotkeys_off = False
        self._hotkey_listener_ready.connect(self._on_hotkey_listener_ready)
        self._start_main_global_hotkeys()

        logger.info("主窗口已初始化")

    def _on_account_session_invalidated(self, message: str) -> None:
        bar = self.statusBar()
        if bar is not None and message:
            bar.showMessage(message, 15_000)

    def _main_global_hotkey_bindings(self, *, include_toggle: bool = False):
        """pynput 兜底绑定表：只在系统热键不可用时使用。

        按键位从「配置管理 → 热键设置」读取（默认 F9/F10/F11，窗口切换 F8）。
        """
        from ...core.platforms import hotkey_pynput_token
        hk = self._user_config.hotkeys
        bindings = {
            hotkey_pynput_token(hk.start): self._on_global_f9,
            hotkey_pynput_token(hk.stop): self._on_global_f10,
            hotkey_pynput_token(hk.pause): self._on_global_pause,
        }
        if include_toggle:
            bindings[hotkey_pynput_token(hk.toggle_window)] = \
                self._on_global_toggle_window
        return bindings

    def _on_global_toggle_window(self):
        """pynput 降级回调：监听线程里只发信号，由主线程切换窗口。"""
        self.toggle_window_requested.emit()

    def _on_native_toggle_window(self):
        """系统热键回调：WM_HOTKEY 在 GUI 线程分发，可直接切换窗口。"""
        self._toggle_window_visibility()

    def _native_hotkey_specs(self) -> list[tuple[str, Callable[[], None]]]:
        """系统热键要承载的动作。四个动作一视同仁地交给 OS 投递。"""
        hk = self._user_config.hotkeys
        return [
            (hk.start, self._on_global_f9),
            (hk.stop, self._on_global_f10),
            (hk.pause, self._on_global_pause),
            (hk.toggle_window, self._on_native_toggle_window),
        ]

    def _register_native_hotkeys(self) -> bool:
        """把全部全局热键注册成系统热键；任一条失败就整组退回 pynput。

        为什么不再只把窗口切换键交给系统：允许给热键加 Alt/Ctrl/Shift 之后，
        pynput 的「按下集合恰好等于目标集合」判定在 Windows 上会被系统菜单
        模式吞掉 release 事件，表现为第一次能触发、之后永久无响应（见
        :mod:`core.desktop.hotkey_native`）。统一走 ``RegisterHotKey`` 后修饰
        键组合也可靠；注册不上时整组降级，不会留下半死的手势。
        """
        from .hotkey_native import NativeHotkeyManager

        manager = getattr(self, "_native_hotkeys", None)
        if manager is None:
            manager = NativeHotkeyManager()
            self._native_hotkeys = manager
        try:
            from PyQt6.QtWidgets import QApplication
            app = QApplication.instance()
            if app is None or not manager.install(app, int(self.winId())):
                return False
            manager.unregister_all()
            for hotkey, callback in self._native_hotkey_specs():
                if not manager.register(
                        manager.allocate_id(), hotkey, callback):
                    logger.warning(
                        f"系统热键 {hotkey} 注册失败（大概率被其他程序占用），"
                        "整组回退到 pynput 绑定")
                    manager.unregister_all()
                    return False
            self._toggle_window_hotkey = self._user_config.hotkeys.toggle_window
            return True
        except Exception as exc:  # noqa: BLE001 - 失败要能降级，不能中断启动
            logger.warning(f"系统热键启用失败，回退到 pynput 绑定: {exc}")
            return False

    def _toggle_window_visibility(self):
        """最小化到状态栏 / 唤回主界面，同一热键双向切换。

        窗口被外界最小化到任务栏时 isVisible() 仍为真，必须再看 isMinimized()，
        否则按热键会去“最小化”一个本来就最小化的窗口。
        """
        if self.isVisible() and not self.isMinimized():
            self._minimize_to_tray()
        else:
            self._restore_from_tray()

    def _start_main_global_hotkeys(self) -> None:
        """主实例注册全局热键；只读实例完全不创建全局监听器。

        系统热键能承载全部动作时不再启动 pynput 监听——两套同时生效会让同一次
        按键触发两次（例如暂停/恢复互相抵消）。

        pynput 的 import 在 Linux 上就会建立 X 连接（``keyboard/_xorg.py`` 导入时
        初始化 Display），X 不可用时 Xlib 的阻塞 connect 会把调用线程一直挂住。
        这条降级路径若留在 GUI 线程，启动就会停在主窗口初始化：实测 Xwayland
        队列满（新连接 EAGAIN）时 60 秒都到不了「主窗口已初始化」。所以 pynput
        的启动交给后台线程，结果经 ``_hotkey_listener_ready`` 回到 GUI 线程，
        再决定是否让窗口内热键让位。
        """
        from ...core.access import is_readonly
        if is_readonly():
            logger.info("只读实例不注册全局热键")
            return
        if self._register_native_hotkeys():
            self._global_hotkeys_active = True
            return
        self._start_pynput_listener_async(old_listener=None, notify=False)

    def _start_pynput_listener_async(self, *, old_listener, notify: bool) -> None:
        """在后台线程启动 pynput 监听器；就绪或失败后由 GUI 线程接管。

        ``old_listener`` 是热键改绑时要替换掉的旧监听器：先起新的、成功后再停
        旧的，失败时旧通道继续工作。``notify`` 为真时在切换成功后刷新按钮状态
        并提示「热键已更新」。
        """
        bindings = self._main_global_hotkey_bindings(include_toggle=True)
        self._hotkey_notify_pending = self._hotkey_notify_pending or notify
        # 启动 pynput 钩子可能卡在系统调用里；这是 fire-and-forget 任务，不该拖住进程退出。
        spawn_daemon_thread(
            lambda: self._run_pynput_start(bindings, old_listener),
            name="hotkey-start",
        )

    def _run_pynput_start(self, bindings, old_listener) -> None:
        """后台线程：只做会阻塞的启动动作，不碰任何 Qt 控件状态。"""
        from ...core.platforms import start_global_hotkeys
        try:
            listener = start_global_hotkeys(bindings)
        except Exception as exc:  # noqa: BLE001 - 启动失败按窗口内热键继续
            logger.warning(f"全局热键启动失败，使用窗口内热键: {exc}")
            listener = None
        try:
            self._hotkey_listener_ready.emit(listener, old_listener)
        except RuntimeError:
            # 窗口已被 Qt 销毁时直接卸载晚到的监听器，避免钩子滞留进程。
            self._stop_listener_safely(listener)

    def _on_hotkey_listener_ready(self, listener, old_listener) -> None:
        """GUI 线程：接管新监听器（或保持原状），并同步通道状态。"""
        notify, self._hotkey_notify_pending = self._hotkey_notify_pending, False
        if self._hotkeys_off:
            # 启动途中就开始退出：晚到的监听器必须立刻注销，否则钩子留在进程里。
            self._stop_listener_safely(listener)
            return
        if listener is None:
            if old_listener is not None:
                logger.warning("新全局热键未生效，继续使用原热键")
                status_bar = self.statusBar()
                if status_bar is not None:
                    status_bar.showMessage(
                        tr("新热键已保存，但当前进程重建全局监听失败；"
                           "本次运行继续使用原热键，重启后将重试新设置。"), 8000)
            return
        self._hotkey_listener = listener
        self._global_hotkeys_active = True
        logger.debug("全局热键通道已启用")
        if old_listener is not None and old_listener is not listener:
            self._stop_listener_safely(old_listener)
        if notify:
            self._refresh_run_button()
            self._refresh_pause_button()
            status_bar = self.statusBar()
            if status_bar is not None:
                status_bar.showMessage(tr("热键已更新并立即生效"), 3000)

    @staticmethod
    def _stop_listener_safely(listener) -> None:
        """停一个 pynput 监听器并等钩子卸载；None 与异常都只记日志。"""
        if listener is None:
            return
        try:
            listener.stop()
            listener.join(3.0)
            if listener.is_alive():
                logger.warning("热键监听线程 3 秒内未退出，钩子可能未卸载")
        except Exception as exc:  # noqa: BLE001 - 退出/切换路径不该被异常中断
            logger.warning(f"热键监听停止失败: {exc}")

    # ─── 热键回调 ────────────────────────────────────────────

    def _on_global_f9(self):
        if not self._backend_ready():
            return
        self.f9_pressed.emit()

    def _on_global_f10(self):
        # 运行中的停止请求不依赖后端仍然可用；断连/窗口消失恰恰是最需要
        # F10 立即退出的场景。空闲时仍保留 ready 门控以免误触。
        if not self._running and not self._backend_ready():
            return
        self.f10_pressed.emit()

    def _on_global_pause(self):
        """全局暂停热键：暂停/恢复。"""
        if not self._backend_ready():
            return
        self.pause_pressed.emit()

    def _on_f9_start(self):
        """F9 启动入口（全局热键 / 窗口按键共用）"""
        if not self._running:
            self._on_start()

    # ─── UI 构建 ─────────────────────────────────────────────

    def _setup_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)

        # === 顶部：用户 + 方案 + 图库 + 环境 + 布局 ===
        # 方案是后三者的具名组合：选中方案即锁定并填充它们。
        top_row = QHBoxLayout()
        top_row.addWidget(QLabel(tr("用户")))
        self.user_combo = AutoWidthComboBox()
        self.user_combo.setMinimumWidth(150)
        self.user_combo.currentIndexChanged.connect(self._on_user_changed)
        top_row.addWidget(self.user_combo)
        top_row.addSpacing(20)
        top_row.addWidget(QLabel(tr("方案")))
        self.plan_combo = _ContextComboBox()
        _set_combo_character_capacity(self.plan_combo)
        self.plan_combo.currentIndexChanged.connect(self._on_plan_changed)
        top_row.addWidget(self.plan_combo)
        top_row.addSpacing(20)
        top_row.addWidget(QLabel(tr("图库")))
        self.reference_space_combo = _ContextComboBox()
        _set_combo_character_capacity(self.reference_space_combo)
        # ReferenceDatabase 构造时已经 load，启动构建不重复解析当前图库。
        for key in self._reference_db.get_spaces():
            self.reference_space_combo.addItem(
                self._reference_db.space_label(key), key)
        index = self.reference_space_combo.findData(
            self._reference_db.get_active_space())
        if index >= 0:
            self.reference_space_combo.setCurrentIndex(index)
        self.reference_space_combo.currentIndexChanged.connect(
            self._on_reference_space_changed)
        top_row.addWidget(self.reference_space_combo)
        top_row.addSpacing(20)
        top_row.addWidget(QLabel(tr("环境")))
        self._env_combo = _ContextComboBox()
        _set_combo_character_capacity(self._env_combo)
        for key, display in load_available_envs():
            self._env_combo.addItem(display, key)
        current_env = load_env()
        idx = self._env_combo.findData(current_env)
        if idx >= 0:
            self._env_combo.setCurrentIndex(idx)
        self._env_combo.currentIndexChanged.connect(self._on_env_changed)
        top_row.addWidget(self._env_combo)
        # 环境说明按钮
        env_tips_btn = QPushButton("?")
        env_tips_btn.setFixedSize(20, 20)
        _env_tip_text = (
            tr("目标环境决定导航策略和输入方式（指游戏运行的环境，非本机系统）：") + "\n"
            "• " + tr("桌面（desktop）：PC 游戏窗口，使用窗口投屏 + 鼠标点击") + "\n"
            "• " + tr("安卓（android）：手机或模拟器，使用 ADB 截图 + 触摸输入") + "\n\n"
            + tr("【重要】PC 端使用模拟器（如 MuMu、雷电）必须选择「安卓」，") + "\n"
            + tr("否则导航流程会因输入方式不匹配而失败。") + "\n\n"
            + tr("【模拟器画面比例】如果目标模拟器没有 20:9 的画面比例预设，") + "\n"
            + tr("可采用自定义设置 2000:900（等效 20:9）。")
        )
        env_tips_btn.setToolTip(_env_tip_text)
        env_tips_btn.clicked.connect(
            lambda: QMessageBox.information(self, tr("目标环境说明"), _env_tip_text))
        env_tips_btn.setStyleSheet(
            "QPushButton{border:1px solid palette(mid);border-radius:10px;"
            "color:palette(text);font-weight:bold;font-size:12px;}"
            "QPushButton:hover{background:palette(midlight);}"
        )
        top_row.addWidget(env_tips_btn)
        top_row.addSpacing(20)
        top_row.addWidget(QLabel(tr("布局")))
        self.layout_combo = _ContextComboBox()
        _set_combo_character_capacity(self.layout_combo)
        self.layout_combo.currentIndexChanged.connect(self._on_layout_changed)
        top_row.addWidget(self.layout_combo)
        # 布局描述标签（显示布局的 desc 字段）
        self.layout_desc_label = QLabel()
        self.layout_desc_label.setStyleSheet("color: palette(mid);")
        top_row.addWidget(self.layout_desc_label)
        top_row.addStretch()
        self.btn_toggle_connection_console = QPushButton(tr("隐藏连接控制台"))
        apply_button_style(self.btn_toggle_connection_console, variant="neutral")
        self.btn_toggle_connection_console.clicked.connect(
            self._on_toggle_connection_console)
        top_row.addWidget(self.btn_toggle_connection_console)
        # 最小化到状态栏：单屏玩家看不到任务栏时靠托盘图标颜色判断运行状态。
        # 平时不显示托盘图标（不想常驻），点这个按钮才临时出现。
        self.btn_minimize_to_tray = QPushButton(tr("最小化到状态栏"))
        apply_button_style(self.btn_minimize_to_tray, variant="neutral")
        self.btn_minimize_to_tray.clicked.connect(self._minimize_to_tray)
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.btn_minimize_to_tray.setVisible(False)
        top_row.addWidget(self.btn_minimize_to_tray)
        main_layout.addLayout(top_row)

        # === ADB 断连警告条（单行，默认隐藏）===
        # 主窗口字段投影当前执行设备的事件；每台设备各自持有独立事件。
        self._adb_resume_event = threading.Event()
        self._adb_resume_event.set()  # 初始为已恢复，不阻塞
        self._adb_banner = QFrame()
        self._adb_banner.setStyleSheet("background-color: #be123c;")
        self._adb_banner.setVisible(False)
        _bl = QHBoxLayout(self._adb_banner)
        _bl.setContentsMargins(8, 2, 8, 2)
        self._adb_banner_label = QLabel()
        self._adb_banner_label.setStyleSheet("color: white; font-weight: bold;")
        _bl.addWidget(self._adb_banner_label, stretch=1)
        self._adb_banner_btn = QPushButton(tr("重新检查"))
        self._adb_banner_btn.setStyleSheet(
            "background-color: white; color: #be123c; font-weight: bold; "
            "padding: 2px 12px; border: none; font-size: 12px;"
        )
        _bl.addWidget(self._adb_banner_btn)
        main_layout.addWidget(self._adb_banner)

        # === 连接目标 / 执行目标 ===
        self.connection_console = QWidget()
        connection_console_layout = QVBoxLayout(self.connection_console)
        connection_console_layout.setContentsMargins(0, 0, 0, 0)
        connection_console_layout.setSpacing(4)

        window_group = QGroupBox()
        self.window_group = window_group
        window_main_layout = QVBoxLayout(window_group)

        connection_row = QHBoxLayout()
        connection_row.setSpacing(10)

        self.execution_target_list = QTreeWidget()
        self.execution_target_list.setHeaderLabels(
            [tr("目标"), tr("状态"), tr("目标大小"), tr("连接信息"), ""])
        self.execution_target_list.setRootIsDecorated(False)
        self.execution_target_list.setHeaderHidden(True)
        self.execution_target_list.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        target_header = self.execution_target_list.header()
        target_header.setStretchLastSection(False)
        for column in range(4):
            target_header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
        target_header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        self.execution_target_list.setColumnWidth(
            4, self.execution_target_list.fontMetrics().horizontalAdvance("×") + 32)
        target_header.geometriesChanged.connect(self._resize_execution_target_columns)
        self.execution_target_list.currentItemChanged.connect(
            self._on_execution_target_selected)
        self.execution_target_list.itemClicked.connect(
            self._on_execution_target_item_clicked)
        self.execution_target_list.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self.execution_target_list.customContextMenuRequested.connect(
            self._on_execution_target_context_menu)
        connection_row.addWidget(self.execution_target_list, stretch=7)

        connection_controls = QWidget()
        controls_layout = QVBoxLayout(connection_controls)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.setSpacing(4)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)

        self.btn_hide_window = QPushButton(tr("显示预览"))
        self.btn_hide_window.setFixedWidth(90)
        self.btn_hide_window.setCheckable(True)
        self.btn_hide_window.setChecked(False)
        self.btn_hide_window.clicked.connect(self._on_toggle_preview)
        action_row.addWidget(self.btn_hide_window)

        self.btn_toggle_target_header = QPushButton(tr("显示标题"))
        self.btn_toggle_target_header.setFixedWidth(90)
        self.btn_toggle_target_header.clicked.connect(self._on_toggle_target_header)
        action_row.addWidget(self.btn_toggle_target_header)

        action_row.addStretch()

        self.btn_scan_window = QPushButton(tr("扫描窗口"))
        self.btn_scan_window.setFixedWidth(90)
        self.btn_scan_window.clicked.connect(self._on_scan_window)
        from ...core.platforms import DESKTOP_BACKEND_AVAILABLE
        if not DESKTOP_BACKEND_AVAILABLE:
            # 非 Windows 仅支持 ADB 模式，隐藏窗口投屏入口
            self.btn_scan_window.setVisible(False)
        action_row.addWidget(self.btn_scan_window)

        self.btn_scan_device = QPushButton(tr("扫描设备"))
        self.btn_scan_device.setFixedWidth(90)
        self.btn_scan_device.clicked.connect(self._on_scan_devices)
        action_row.addWidget(self.btn_scan_device)

        action_row.addSpacing(16)

        self.btn_locate = QPushButton(tr("连接"))
        self.btn_locate.setFixedWidth(90)
        self.btn_locate.setEnabled(False)
        self.btn_locate.clicked.connect(self._on_locate_window)
        action_row.addWidget(self.btn_locate)
        controls_layout.addLayout(action_row)

        self.window_combo = AutoWidthComboBox(
            width_mode="popup", minimum_width=180)
        self.window_combo.currentIndexChanged.connect(self._on_window_selected)
        selection_row = QHBoxLayout()
        selection_row.setContentsMargins(0, 0, 0, 0)
        selection_row.addWidget(self.window_combo, stretch=1)

        apply_button_style(
            self.btn_hide_window,
            self.btn_toggle_target_header,
            self.btn_scan_window,
            self.btn_scan_device,
            self.btn_locate,
            variant="neutral",
        )

        settings_container = QWidget()
        settings_container.setFixedHeight(
            self.btn_locate.sizeHint().height())
        settings_row = QHBoxLayout(settings_container)
        settings_row.setContentsMargins(0, 0, 0, 0)
        settings_row.setSpacing(4)

        option_slot_1 = QWidget()
        option_slot_1.setFixedWidth(108)
        option_slot_1_layout = QHBoxLayout(option_slot_1)
        option_slot_1_layout.setContentsMargins(0, 0, 0, 0)
        # 槽宽按状态列固定，而复选框只需要四字标题的宽度：左侧先占一块余量，
        # 复选框才不会被拉伸去填满整槽、把文字顶在槽左边。
        option_slot_1_layout.addStretch()

        option_slot_2 = QWidget()
        option_slot_2.setFixedWidth(120)
        option_slot_2_layout = QHBoxLayout(option_slot_2)
        option_slot_2_layout.setContentsMargins(0, 0, 0, 0)
        option_slot_2_layout.addStretch()

        option_slot_3 = QWidget()
        option_slot_3.setFixedWidth(140)
        option_slot_3_layout = QHBoxLayout(option_slot_3)
        option_slot_3_layout.setContentsMargins(0, 0, 0, 0)

        # 红框标定：默认只在定位成功后短暂显示，勾选后持续显示；
        # 勾选状态仅在本次运行期间有效。
        self.chk_red_box = QCheckBox(tr("红框标定"))
        self.chk_red_box.setVisible(False)
        self.chk_red_box.setChecked(False)
        self.chk_red_box.setToolTip(tr("连接成功后红框显示 1 秒；勾选后持续显示至断连，仅本次运行期间生效"))
        self.chk_red_box.stateChanged.connect(self._on_red_box_changed)
        option_slot_3_layout.addWidget(self.chk_red_box)

        # 两类目标的连接选项都按「输入方式 · 截图方式」排：槽 1 永远是怎么操作，
        # 槽 2 永远是怎么取画面。状态信息列用同样的顺序，复选框与那一列就能直接
        # 对读，不必在脑子里换一次序。
        self.chk_bg_mode = QCheckBox(tr("后台输入"))
        self.chk_bg_mode.setVisible(False)
        self.chk_bg_mode.stateChanged.connect(self._on_bg_mode_changed)
        option_slot_1_layout.addWidget(self.chk_bg_mode)

        # 设备端执行只替代 adb shell input，不接管截图方式；连接时生效
        self.chk_agent = QCheckBox(tr("端侧执行"))
        self.chk_agent.setVisible(False)
        self.chk_agent.setToolTip(tr("需安装律匠 App 并开启无障碍服务；仅改变执行通道，不改变截图方式；不可达时回退 ADB shell input"))
        self.chk_agent.stateChanged.connect(self._on_agent_mode_changed)
        option_slot_1_layout.addWidget(self.chk_agent)

        # Beta 截图通道：WGC 与部分脚本的识别/时序假设还没磨合好，不受理不可用
        # 反馈这件事写在提示里（见 bg_capture_tip），标题保持四字与其他项对齐
        self.chk_bg_capture = QCheckBox(tr("后台截图"))
        self.chk_bg_capture.setVisible(False)
        self.chk_bg_capture.setChecked(False)
        self.chk_bg_capture.setToolTip(bg_capture_tip())
        self.chk_bg_capture.stateChanged.connect(self._on_bg_capture_changed)
        option_slot_2_layout.addWidget(self.chk_bg_capture)

        self.chk_scrcpy = QCheckBox(tr("流式截图"))
        self.chk_scrcpy.setVisible(False)
        self.chk_scrcpy.setToolTip(tr(
            "持续从投屏流取帧；不勾选则每次请求单独截一帧（单帧截图）"))
        self.chk_scrcpy.stateChanged.connect(self._on_capture_method_changed)
        option_slot_2_layout.addWidget(self.chk_scrcpy)

        settings_row.addWidget(option_slot_1)
        settings_row.addWidget(option_slot_2)
        # 红框标定已由目标右键菜单控制，不占候选区的可见空间。
        option_slot_3.setParent(connection_controls)
        option_slot_3.hide()
        selection_row.addWidget(settings_container)
        controls_layout.addLayout(selection_row)
        controls_layout.addStretch()

        # 默认紧凑展示约三行目标；多出的目标滚动查看，也可拖动下边界扩展。
        self.execution_target_list.setMinimumHeight(max(
            controls_layout.sizeHint().height(),
            3 * (self.execution_target_list.fontMetrics().height() + 4)
            + 2 * self.execution_target_list.frameWidth(),
        ))
        connection_row.addWidget(connection_controls, stretch=6)
        window_main_layout.addLayout(connection_row)

        self._apply_backend_ui(self._backend)
        connection_console_layout.addWidget(window_group)

        # === 截屏预览区（左：实时画面 / 右：采集控制面板）===
        self.preview_container = QWidget()
        self.preview_container.setFixedHeight(320)
        preview_layout = QHBoxLayout(self.preview_container)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.setSpacing(6)

        self.preview_label = QLabel(tr("连接窗口后自动截屏"))
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setStyleSheet("background-color: #1c1c22; color: #9b968c; font-size: 14px;")
        preview_layout.addWidget(self.preview_label, stretch=1)

        preview_layout.addWidget(self._build_capture_panel())

        self.preview_container.setVisible(False)
        connection_console_layout.addWidget(self.preview_container)

        # === 中部：左右分栏 ===
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # 顶部调度模式条 + 左侧 Tab
        left_panel = QWidget()
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(4)

        from ..execution.progress_widget import TaskProgressWidget
        self._task_progress_strip = TaskProgressWidget()
        left_layout.addWidget(self._task_progress_strip, 0)

        self._left_tabs = QTabWidget()
        self._left_tabs.setMinimumWidth(240)
        self._build_left_tabs()
        left_layout.addWidget(self._left_tabs, 1)
        splitter.addWidget(left_panel)

        # 右侧 Tab（与左侧结构一致，直接添加 QTabWidget）
        self.tabs = QTabWidget()
        self._build_right_tabs()

        # 右侧面板：Tab + 告警区域
        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(4)
        right_layout.addWidget(self.tabs, stretch=1)

        # 告警面板（在 Tab 下方）
        from ..execution.alert_panel import AlertPanel
        self._alert_panel = AlertPanel(right_panel)
        right_layout.addWidget(self._alert_panel)

        splitter.addWidget(right_panel)

        # 初始比例：左 1/3、右 2/3
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([333, 667])
        self._main_splitter = splitter
        self._connection_splitter = QSplitter(Qt.Orientation.Vertical)
        self._connection_splitter.setChildrenCollapsible(False)
        self._connection_splitter.addWidget(self.connection_console)
        self._connection_splitter.addWidget(splitter)
        self._connection_splitter.setStretchFactor(0, 0)
        self._connection_splitter.setStretchFactor(1, 1)
        self._connection_splitter.setSizes([
            self.connection_console.minimumSizeHint().height(), 1000,
        ])
        main_layout.addWidget(self._connection_splitter, stretch=1)

        # === 底部状态栏 ===
        hk = self._user_config.hotkeys
        self.statusBar().showMessage(self._hotkey_status(
            tr("就绪"), (hk.start, tr("开始")),
            (hk.pause, tr("暂停")), (hk.stop, tr("停止"))))
        self.adjustSize()
        self.setMinimumHeight(self.height())
        self._restore_ui_state()
        self._setup_log_redirect()

    def _on_toggle_target_header(self) -> None:
        """仅切换目标表头，保持控制台高度与连接状态不变。"""
        show_header = self.execution_target_list.isHeaderHidden()
        self.execution_target_list.setHeaderHidden(not show_header)
        self.btn_toggle_target_header.setText(
            tr("隐藏标题") if show_header else tr("显示标题"))

    def _on_toggle_connection_console(self) -> None:
        """收起或展开连接控制台，不改变任何连接与预览状态。"""
        show_console = self.connection_console.isHidden()
        self.connection_console.setVisible(show_console)
        self.btn_toggle_connection_console.setText(
            tr("隐藏连接控制台") if show_console else tr("显示连接控制台"))

    def _build_left_tabs(self):
        """构建左侧 Tab（通用：日常），再追加插件注入的 Tab。"""
        # ── Tab 1: 日常 ──
        daily_scroll = QScrollArea()
        daily_scroll.setFrameShape(QFrame.Shape.NoFrame)
        daily_scroll.setWidgetResizable(True)
        daily_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        daily_panel = QWidget()
        daily_layout = QVBoxLayout(daily_panel)
        daily_layout.setContentsMargins(8, 8, 8, 8)
        daily_layout.setSpacing(8)

        # 开始/停止 + 暂停/恢复按钮（第一行）
        btn_layout = QHBoxLayout()
        btn_layout.setContentsMargins(0, 0, 0, 0)
        btn_layout.setSpacing(8)
        self.btn_run_workflow = QPushButton(self._hotkey_label(
            tr("开始执行"), self._user_config.hotkeys.start))
        # Explicitly discard clicked(bool); the access wrapper accepts *args.
        self.btn_run_workflow.clicked.connect(lambda: self._on_run_workflow())
        apply_execution_button_style(self.btn_run_workflow, "run")
        btn_layout.addWidget(self.btn_run_workflow, 1)

        self.btn_pause_resume = QPushButton(tr("暂停"))
        self.btn_pause_resume.clicked.connect(self._on_pause_resume)
        self.btn_pause_resume.setEnabled(False)  # 初始禁用
        apply_execution_button_style(self.btn_pause_resume, "disabled")
        btn_layout.addWidget(self.btn_pause_resume, 1)
        daily_layout.addLayout(btn_layout)

        from ..execution.feedback import ExecutionFeedback
        self._daily_start_feedback = ExecutionFeedback()
        daily_layout.addWidget(self._daily_start_feedback)

        from ..execution.user_selector import ExecutionUserSelector
        self._daily_execution_user_selector = ExecutionUserSelector(
            self._user_manager)
        self._daily_execution_user_selector.resolved_user_changed.connect(
            self._on_daily_execution_user_changed
        )
        daily_layout.addWidget(self._daily_execution_user_selector)

        wf_group = QGroupBox(tr("脚本"))
        wf_layout = QVBoxLayout(wf_group)
        from ..widgets.combo_box import ComboWidthMode
        wf_actions = QHBoxLayout()
        wf_actions.setSpacing(max(8, self.fontMetrics().horizontalAdvance("测")))
        self.workflow_group_combo = AutoWidthComboBox(width_mode=ComboWidthMode.POPUP)
        self.workflow_group_combo.setMinimumHeight(34)
        self.workflow_group_combo.setToolTip(tr("展示分组，仅筛选脚本列表"))
        self.workflow_group_combo.addItem(tr("全部分组"), None)
        self.workflow_group_combo.currentIndexChanged.connect(self._on_workflow_group_changed)
        wf_actions.addWidget(self.workflow_group_combo, 1)
        self.btn_refresh_workflows = QPushButton(tr("刷新"))
        self.btn_refresh_workflows.setMinimumHeight(34)
        self.btn_refresh_workflows.clicked.connect(self._on_refresh_workflows)
        wf_actions.addWidget(self.btn_refresh_workflows)
        self.btn_load_workflow = QPushButton(tr("加载"))
        self.btn_load_workflow.setMinimumHeight(34)
        self.btn_load_workflow.clicked.connect(self._on_load_workflow)
        apply_button_style(self.btn_refresh_workflows, self.btn_load_workflow, variant="neutral")
        for button in (self.btn_refresh_workflows, self.btn_load_workflow):
            button.ensurePolished()
        action_width = max(
            button.sizeHint().width() + button.fontMetrics().horizontalAdvance("测测")
            for button in (self.btn_refresh_workflows, self.btn_load_workflow)
        )
        for button in (self.btn_refresh_workflows, self.btn_load_workflow):
            button.setMinimumWidth(action_width)
        wf_actions.addWidget(self.btn_load_workflow)
        wf_layout.addLayout(wf_actions)

        self.workflow_combo = AutoWidthComboBox()
        self.workflow_combo.setFixedHeight(34)
        # 脚本名可以很长，下拉框随左侧分栏一起变宽
        _set_combo_character_capacity(
            self.workflow_combo, 10, expanding=True)
        self.workflow_combo.currentIndexChanged.connect(self._on_workflow_combo_changed)
        wf_layout.addWidget(self.workflow_combo)
        daily_layout.addWidget(wf_group)

        # 元数据出错的 .wf 不会注册成脚本；不提示的话用户看到的现象就是
        # "脚本没了"，只能翻日志。
        self._ignored_scripts_warning = QLabel()
        self._ignored_scripts_warning.setObjectName("ignored_scripts_warning")
        self._ignored_scripts_warning.setWordWrap(True)
        self._ignored_scripts_warning.setProperty("status", "warning")
        self._ignored_scripts_warning.setVisible(False)
        daily_layout.addWidget(self._ignored_scripts_warning)

        self._independent_params_checkbox = QCheckBox(
            tr("使用独立参数"))
        self._independent_params_checkbox.setObjectName(
            "user_independent_params")
        self._independent_params_checkbox.setVisible(False)
        self._independent_params_checkbox.toggled.connect(
            self._on_independent_params_toggled)
        # 恢复默认参数：清掉保存过的参数，让面板回到 .wf 里的预置值。
        # 只在参数确实偏离预置值时可点，避免按了没有反应。
        self._reset_params_button = QPushButton(tr("恢复默认参数"))
        self._reset_params_button.setObjectName("reset_task_params")
        self._reset_params_button.setVisible(False)
        self._reset_params_button.clicked.connect(self._on_reset_task_params)
        apply_button_style(self._reset_params_button, variant="neutral")
        params_scope_row = QHBoxLayout()
        params_scope_row.setContentsMargins(0, 0, 0, 0)
        params_scope_row.setSpacing(8)
        params_scope_row.addWidget(self._independent_params_checkbox)
        params_scope_row.addStretch(1)
        params_scope_row.addWidget(self._reset_params_button)
        daily_layout.addLayout(params_scope_row)

        self._workflow_note_label = _create_workflow_note_label()
        daily_layout.addWidget(self._workflow_note_label)

        # 生效参数面板：共享时它就是全局参数，独立时是该用户的合并生效值。
        self._param_panel = QGroupBox(tr("参数设置"))
        self._param_panel_layout = QVBoxLayout(self._param_panel)
        self._param_panel_layout.setContentsMargins(10, 8, 10, 8)
        self._param_panel.setVisible(False)
        daily_layout.addWidget(self._param_panel)

        # 全局参数对照面板：只在勾选「使用独立参数」时出现，始终写全局配置。
        self._global_param_panel = QGroupBox(tr("参数设置（全局参数）"))
        self._global_param_panel_layout = QVBoxLayout(self._global_param_panel)
        self._global_param_panel_layout.setContentsMargins(10, 8, 10, 8)
        self._global_param_panel.setVisible(False)
        daily_layout.addWidget(self._global_param_panel)

        daily_layout.addStretch()
        daily_scroll.setWidget(daily_panel)
        self._left_tabs.addTab(daily_scroll, tr("日常"))

        # ── Tab 2: 批量 ──
        # 批量页控件多、构建慢，默认页是「日常」，首次切到「批量」时才真正构建。
        self._batch_tab: Any = None
        self._batch_tab_placeholder = self._deferred_page_placeholder(self._PAGE_KEY_BATCH)
        self._left_tabs.addTab(self._batch_tab_placeholder, tr("批量"))
        self._left_tabs.currentChanged.connect(self._maybe_build_batch_tab)

        # ── 插件注入的左侧 Tab（按 -reg 顺序追加）──
        self._add_plugin_tabs(self._left_tabs, "left_tab_builders")

        # 连接 Tab 切换信号，保存当前页签
        self._left_tabs.currentChanged.connect(self._save_tab_indices)

    def _build_right_tabs(self):
        """构建内置右侧 Tab，再按注册顺序追加插件 Tab。"""
        # 日志面板容器：日志文本 + 底部级别过滤栏
        log_container = QWidget()
        log_layout = QVBoxLayout(log_container)
        log_layout.setContentsMargins(0, 0, 0, 0)
        log_layout.setSpacing(2)

        self.log_text = TrimmedLogEdit()
        self.log_text.setStyleSheet("font-family: Consolas, monospace; font-size: 12px;")
        log_layout.addWidget(self.log_text, 1)
        for event in self._log_buffer:
            if event.level >= self._log_min_level:
                self.log_text.append(event.display_text())

        # 底部级别过滤栏
        filter_bar = QHBoxLayout()
        filter_bar.setContentsMargins(4, 0, 4, 2)
        self._btn_clear_log = QPushButton(tr("清理日志"))
        self._btn_clear_log.setToolTip(tr("清空当前窗口的全部日志，包括被级别筛选隐藏的日志"))
        apply_button_style(self._btn_clear_log, variant="neutral")
        self._btn_clear_log.clicked.connect(self._clear_log)
        filter_bar.addStretch()
        self._log_scope_combo = AutoWidthComboBox()
        self._log_scope_combo.addItem(tr("全部任务"), "all")
        self._log_scope_combo.addItem(tr("当前目标"), "target")
        self._log_scope_combo.currentIndexChanged.connect(
            self._redraw_log_events)
        fit_combo_popup_to_contents(self._log_scope_combo)
        filter_bar.addWidget(self._log_scope_combo)
        filter_bar.addWidget(QLabel(tr("日志级别")))
        self._log_level_combo = AutoWidthComboBox()
        self._log_level_combo.addItem("DEBUG", 10)
        self._log_level_combo.addItem("INFO", 20)
        self._log_level_combo.addItem("WARNING", 30)
        self._log_level_combo.addItem("ERROR", 40)
        self._log_level_combo.setCurrentIndex(1)  # 默认 INFO，与 _log_min_level=20 一致
        self._log_level_combo.setToolTip(tr("切换日志显示级别：低于选中级别的日志将被隐藏"))
        self._log_level_combo.currentIndexChanged.connect(self._on_log_level_changed)
        # 关着的下拉框按最短项排版，弹出来时 WARNING 这种长项会被截掉；
        # 只放宽弹出列表，关着的宽度不变。
        fit_combo_popup_to_contents(self._log_level_combo)
        filter_bar.addWidget(self._log_level_combo)
        filter_bar.addWidget(self._btn_clear_log)
        log_layout.addLayout(filter_bar)

        self.tabs.addTab(log_container, tr("运行日志"))

        # Profile 是主引擎共享的用户档案能力，不由任何插件注入。
        from ...core.profile.triggers import (
            get_or_create_script_runner,
            stop_script_runner,
        )
        from ..profile.engine import get_or_create_engine, stop_engine

        profile_engine = get_or_create_engine(self._user_manager)
        if not profile_engine.isRunning():
            profile_engine.start()
            self.register_cleanup(stop_engine)
        get_or_create_script_runner(self._user_manager.users_dir)
        self.register_cleanup(stop_script_runner)

        # 用户总览/信息页控件多，默认停在「运行日志」，首次切到该页时才构建。
        self._profile_tab: Any = None
        self._user_info_tab: Any = None
        self._profile_placeholder = self._deferred_page_placeholder(self._PAGE_KEY_PROFILE)
        self._user_info_placeholder = self._deferred_page_placeholder(self._PAGE_KEY_USER_INFO)
        self.tabs.addTab(self._profile_placeholder, tr("用户总览"))
        self.tabs.addTab(self._user_info_placeholder, tr("用户信息"))
        self.tabs.currentChanged.connect(self._maybe_build_profile_tabs)

        # ── 插件注入的右侧 Tab（按 -reg 顺序追加）──
        self._add_plugin_tabs(self.tabs, "right_tab_builders")

        # 连接 Tab 切换信号，保存当前页签
        self.tabs.currentChanged.connect(self._save_tab_indices)

    def _deferred_page_placeholder(self, page_key: str = "") -> QLabel:
        """延迟构建页的占位页：真实内容构建前先显示这句。"""
        placeholder = QLabel(tr("正在加载…"))
        placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        placeholder.setStyleSheet("color: palette(mid);")
        if page_key:
            cast(Any, placeholder).ui_page_key = page_key
        return placeholder

    def _replace_deferred_page(
        self, tabs: QTabWidget, placeholder, widget, label: str,
    ) -> None:
        """把占位页原位换成真实内容：页签顺序与当前选中项都保持不变。"""
        position = tabs.indexOf(placeholder)
        if position < 0:
            return
        was_current = tabs.currentWidget() is placeholder
        tabs.blockSignals(True)
        try:
            tabs.removeTab(position)
            tabs.insertTab(position, widget, label)
        finally:
            tabs.blockSignals(False)
        if was_current:
            tabs.setCurrentIndex(position)

    def _maybe_build_batch_tab(self, index: int) -> None:
        placeholder = self._batch_tab_placeholder
        if placeholder is None:
            return
        if cast(QTabWidget, self._left_tabs).widget(index) is placeholder:
            self._ensure_batch_tab()

    def _ensure_batch_tab(self):
        """批量页首次打开或批量流程需要时构建。"""
        if self._batch_tab is not None:
            return self._batch_tab
        from ..batch import BatchTab

        self._batch_tab = BatchTab(host=self)
        self._batch_tab.ui_page_key = self._PAGE_KEY_BATCH
        self._replace_deferred_page(
            self._left_tabs, self._batch_tab_placeholder, self._batch_tab, tr("批量"))
        self._batch_tab_placeholder = None
        return self._batch_tab

    def _maybe_build_profile_tabs(self, index: int) -> None:
        widget = self.tabs.widget(index)
        if widget is self._profile_placeholder:
            self._ensure_profile_tab()
        elif widget is self._user_info_placeholder:
            self._ensure_user_info_tab()

    def _ensure_profile_tab(self):
        """用户总览首次打开时才构建；字号按当前配置补一次。"""
        if self._profile_tab is not None:
            return self._profile_tab
        from ..profile import ProfileTab

        self._profile_tab = ProfileTab(self)
        self._profile_tab.ui_page_key = self._PAGE_KEY_PROFILE
        self._replace_deferred_page(
            self.tabs, self._profile_placeholder, self._profile_tab, tr("用户总览"))
        self._profile_placeholder = None
        self._profile_tab.apply_content_font_size(
            load_user_config().font_sizes.user_overview)
        return self._profile_tab

    def _ensure_user_info_tab(self):
        if self._user_info_tab is not None:
            return self._user_info_tab
        from ..profile import UserInfoTab

        self._user_info_tab = UserInfoTab(self)
        self._user_info_tab.ui_page_key = self._PAGE_KEY_USER_INFO
        self._replace_deferred_page(
            self.tabs, self._user_info_placeholder, self._user_info_tab, tr("用户信息"))
        self._user_info_placeholder = None
        self._user_info_tab.apply_content_font_size(
            load_user_config().font_sizes.user_info)
        return self._user_info_tab

    def _add_plugin_tabs(self, tab_widget: QTabWidget, registry_key: str):
        """消费宿主中的插件 Tab 贡献；单个失败只记日志不中断。

        builder 允许返回 ``None``：插件在自身条件不满足时可静默跳过建页签，
        宿主不再添加空页签。
        """
        added = set(getattr(tab_widget, "_plugin_tab_builders", ()))
        host = get_plugin_host()
        typed_tabs = (
            host.left_tabs()
            if registry_key == "left_tab_builders"
            else host.right_tabs()
        )
        pending = getattr(tab_widget, "_deferred_plugin_tabs", None)
        if pending is None:
            pending = {}
            tab_widget._deferred_plugin_tabs = pending  # type: ignore[attr-defined]
            tab_widget.currentChanged.connect(self._materialize_plugin_tab_at)
        for tab in typed_tabs:
            if tab.builder in added:
                continue
            # 插件页签先放占位页，首次切到它时才导入插件 UI 模块并构建内容：
            # 这些导入与控件构建是启动路径上最大的一块同步开销，窗口先显示。
            placeholder = self._deferred_page_placeholder()
            if tab.id:
                cast(Any, placeholder).ui_page_key = tab.id
            tab_widget.addTab(placeholder, tr(tab.label))
            pending[placeholder] = tab
            added.add(tab.builder)
        tab_widget._plugin_tab_builders = added  # type: ignore[attr-defined]

    def _materialize_plugin_tab_at(self, index: int) -> None:
        """当前页签是插件占位页时，现场构建真正的内容。"""
        tab_widget = self.sender()
        if isinstance(tab_widget, QTabWidget):
            self._materialize_plugin_tab(tab_widget, tab_widget.widget(index))

    def _materialize_plugin_tab(self, tab_widget: QTabWidget, placeholder) -> None:
        pending = getattr(tab_widget, "_deferred_plugin_tabs", None)
        if not pending or placeholder not in pending:
            return
        tab = pending.pop(placeholder)
        host = get_plugin_host()
        try:
            widget = tab.builder(self)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "[plugin] 插件 {} 的 Tab「{}」(id={}) 构建失败",
                tab.plugin_id or "unknown",
                tab.label,
                tab.id or "-",
            )
            if tab.plugin_id:
                host.record_failure(
                    tab.plugin_id,
                    tab.plugin_id,
                    "ui_tab",
                    f"Tab {tab.id or tab.label}: {exc}",
                )
            widget = None
        position = tab_widget.indexOf(placeholder)
        if position < 0:
            return
        if widget is None:
            tab_widget.removeTab(position)
            return
        if tab.id and not getattr(widget, "ui_page_key", ""):
            widget.ui_page_key = tab.id
        was_current = tab_widget.currentWidget() is placeholder
        tab_widget.blockSignals(True)
        try:
            tab_widget.removeTab(position)
            tab_widget.insertTab(position, widget, tr(tab.label))
        finally:
            tab_widget.blockSignals(False)
        if was_current:
            tab_widget.setCurrentIndex(position)

    # ─── 宿主 API（供插件页面使用）──────────────────────

    def plugin_state(self, plugin_id: str) -> dict[str, Any]:
        """返回指定插件在当前主窗口上的隔离状态字典。"""
        return self._plugin_states.setdefault(plugin_id, {})

    def _init_plugin_lifecycle(self) -> None:
        host = get_plugin_host()
        for guard in host.window_close_guards():
            self.register_close_guard(guard)
        for cleanup in host.window_cleanup_callbacks():
            self.register_cleanup(cleanup)
        for callback in host.window_ready_callbacks():
            try:
                callback(self)
            except Exception:  # noqa: BLE001
                logger.exception("插件 window_ready 回调执行失败")

    def register_cleanup(self, callback) -> None:
        """注册关闭时清理回调（插件在初始化时调用）"""
        self._cleanup_callbacks.append(callback)

    def register_close_guard(self, callback) -> None:
        """注册关闭前确认守卫；返回 (title, message) 时关闭窗口会弹二次确认。"""
        self._close_guards.append(callback)

    def _collect_close_guard_prompt(self) -> tuple[str, str] | None:
        for guard in self._close_guards:
            try:
                result = guard()
            except Exception:  # noqa: BLE001 - 守卫异常不得阻断关闭
                logger.exception("关闭前守卫检查失败")
                continue
            if isinstance(result, tuple) and len(result) == 2:
                title, message = result
                if title and message:
                    return str(title), str(message)
        return None

    @property
    def user_manager(self) -> "UserConfigManager":
        """用户配置管理器（只读）"""
        return self._user_manager

    @property
    def session_manager(self) -> "SessionManager":
        """会话数据管理器（只读）"""
        return self._session_manager

    @property
    def alert_panel(self):
        """告警面板（供插件推送告警）"""
        return self._alert_panel

    def active_user_name(self) -> str:
        """当前激活用户名（无用户时返回空串）"""
        return self._user_manager.get_active_user_name() or ""

    @property
    def plugin_runtime(self) -> PluginRuntimePort:
        """插件运行入口；目标草稿与任务状态仍由宿主唯一维护。"""
        from .plugin_runtime import PluginRuntime
        if not hasattr(self, "_plugin_runtime"):
            self._plugin_runtime = PluginRuntime(self)
        return self._plugin_runtime

    def notify_submission_router_changed(self) -> None:
        """插件切换投递路由器后，统一刷新日常与批量入口的按钮语义。"""
        self._refresh_run_button()
        batch_tab = getattr(self, "_batch_tab", None)
        if batch_tab is not None:
            batch_tab._refresh_start_feedback()

    @property
    def is_running(self) -> bool:
        """当前查看的执行目标是否有自动化在运行。"""
        return self._running

    @property
    def is_any_running(self) -> bool:
        """进程内是否仍有任意执行目标在运行。"""
        return self._run_manager.is_any_running()

    def run_for_target(self, target_id: str):
        """返回执行目标当前占用的运行实例。"""
        return self._run_manager.run_for_target(target_id)

    def request_stop(self):
        """请求停止当前自动化（等价 F10）"""
        self._request_stop()

    def request_pause_resume(self):
        """切换暂停/恢复（等价当前配置的暂停热键）"""
        self._on_pause_resume()

    def append_log(self, text: str):
        """向运行日志面板追加一行消息"""
        self._log_append(text)

    def _log_append(self, value):
        """带级别检测的日志追加：缓冲全部，按当前级别过滤显示"""
        from .run_logs import RunLogEvent
        if isinstance(value, RunLogEvent):
            event = value
        else:
            # UI 直写的消息补时间戳/级别前缀，与 loguru sink 输出同格式，
            # 两种来源在面板里混排不再断裂
            event = RunLogEvent.ui_message(str(value))
        self._log_buffer.append(event)
        if (event.level >= self._log_min_level
                and MainWindow._log_event_visible(self, event)
                and hasattr(self, "log_text")):
            self.log_text.append(event.display_text())

    def _log_event_visible(self, event) -> bool:
        scope = (self._log_scope_combo.currentData()
                 if hasattr(self, "_log_scope_combo") else "all")
        if scope != "target":
            return True
        target_id = self._execution_targets.active_target_id
        return bool(target_id and event.target_id == target_id)

    def _redraw_log_events(self) -> None:
        if not hasattr(self, "log_text"):
            return
        self.log_text.replace_lines(
            event.display_text()
            for event in self._log_buffer
            if (event.level >= self._log_min_level
                and MainWindow._log_event_visible(self, event)))

    def _on_log_level_changed(self):
        """日志级别切换：更新阈值，重建显示"""
        self._log_min_level = self._log_level_combo.currentData()
        MainWindow._redraw_log_events(self)

    def _clear_log(self):
        """清空本窗口日志记录及可见文本，避免切换级别时重新出现。"""
        self._log_buffer.clear()
        self.log_text.clear()

    def _setup_log_redirect(self):
        self._log_bridge = _LogBridge(self)
        self._log_bridge.append_log.connect(self._log_append)

        class QtSink:
            def __init__(self, bridge):
                self._bridge = bridge
            def write(self, message):
                from .run_logs import RunLogEvent
                record = message.record
                extra = record["extra"]
                self._bridge.append_log.emit(RunLogEvent(
                    level=int(record["level"].no),
                    text=str(message).strip(),
                    task_run_id=str(extra.get("task_run_id") or ""),
                    target_id=str(extra.get("target_id") or ""),
                    target_label=str(extra.get("target_label") or ""),
                ))

        sink = QtSink(self._log_bridge)
        logger.add(sink, level="DEBUG", format="{time:HH:mm:ss} | {level:<7} | {message}")

    # ─── 投递路由 ─────────────────────────────────────────

    def execution_start_action_label(self) -> str:
        router = getattr(self, "_submission_router", None)
        if router is not None and router.is_intercepting():
            return router.start_action_label()
        return tr("开始执行")

    def _find_workflow_config(self, task_id: str) -> dict[str, Any] | None:
        """按脚本 ID 解析工作流配置（先查主窗口已加载列表，缺失时回退全量发现）。"""
        if not task_id:
            return None
        for cfg in self._workflow_configs:
            if cfg.get("id") == task_id:
                return cfg
        from ...workflows.discovery import discover_scripts

        for cfg in discover_scripts():
            if cfg.get("id") == task_id:
                return cfg
        return None

    # ─── 统一执行提交入口（08.1 ExecutionRequest） ──────────

    def submit_execution(self, req: Any) -> bool:
        """GUI 侧唯一自动化执行提交入口，按 ``ExecutionRequest.kind`` 分派。"""
        if req.target_id and self._execution_targets.active_target_id != req.target_id:
            target = self._execution_targets.get(req.target_id)
            if target is None:
                logger.error(f"执行目标不存在: {req.target_id}")
                self._last_start_denial = "target_unavailable"
                return False
            self._capture_launch_draft(self._execution_targets.active_target_id)
            self._execution_targets.select(req.target_id)
            self._restore_active_target_view()

        if req.kind == "hook":
            if self._running:
                self._last_start_denial = "busy"
                return False
            from ...runtime.execution import RunOwner
            self._on_run_workflow_hook(
                hook_wf=str(req.hook_wf or ""),
                username=str(req.username or ""),
                variables=dict(req.params_override or {}),
                label=str(req.label or ""),
                owner=RunOwner.from_request(req),
                unattended=bool(req.unattended),
                exclusive_attrs=tuple(getattr(req, "exclusive_attrs", ()) or ()),
            )
            return bool(self._running)

        if req.kind == "task":
            if self._running:
                # 后台派发不能复用按钮的"运行中即停止"语义，也不能假装成功。
                self._last_start_denial = "busy"
                return False
            from ...runtime.execution import RunOwner
            flow_cfg = req.flow_config
            if flow_cfg is None and req.task_id:
                flow_cfg = self._find_workflow_config(req.task_id)
            self._on_run_workflow(
                flow_config=flow_cfg,
                execution_username=req.username or None,
                parameter_overrides=dict(req.params_override) if req.params_override else None,
                owner=RunOwner.from_request(req),
                unattended=bool(req.unattended),
                lifecycle=req.lifecycle,
                exclusive_attrs=tuple(getattr(req, "exclusive_attrs", ()) or ()),
            )
            return bool(self._running)

        if req.kind == "batch":
            if req.batch_spec is None:
                raise ValueError("kind='batch' 的 ExecutionRequest 缺少 batch_spec")
            from ...runtime.execution import RunOwner
            return self.run_batch(
                req.batch_spec,
                prechecked_device_busy=bool(req.prechecked_device_busy),
                owner=RunOwner.from_request(req),
            )

        if req.kind == "implementation":
            self.run_workflow_implementation(
                req.impl_name,
                req.label or req.impl_name,
                req.configure,
                execution_username=req.username or None,
                history_params=req.history_params,
            )
            return bool(self._running)

        raise ValueError(f"不支持的 ExecutionRequest.kind: {req.kind}")

    def submit_execution_ex(self, req: Any) -> tuple[bool, str]:
        """执行提交并返回 ``(是否成功, 拒绝类别)``；类别用于调度器的忙时重试。"""
        self._last_start_denial = ""
        try:
            ok = self.submit_execution(req)
        except Exception:
            self._last_start_denial = ""
            raise
        return bool(ok), self._last_start_denial

    # ─── 批处理执行 ───────────────────────────────────────

    def run_batch(
        self, spec, *, prechecked_device_busy: bool = False,
        owner: Any = None,
    ) -> bool:
        """启动批量执行，返回是否成功

        spec: 批量页已经冻结好的 `BatchRunSpec`——配置组定义与本次运行草稿在
        点「开始」的那一刻合成的不可变计划。这里**不再**读 `batch.json` 或活动
        配置组：那样拼出来的数据可能和页面上看到的不是同一份。
        """
        try:
            self._save_displayed_params()
        except (OSError, RuntimeError) as exc:
            from ..execution.feedback import report_start_failure
            message = tr("参数保存失败，本次批量未启动：{error}").format(error=exc)
            self._log_append(message)
            report_start_failure(self, message, "batch")
            return False
        scripts = list(spec.scripts)
        if not self._backend_ready():
            if self._active_execution_target() is None:
                self._log_append(tr("[错误] 请先连接并选择执行目标"))
            elif self._backend == "adb":
                self._log_append(tr("[错误] 请先连接设备"))
            else:
                self._log_append(tr("[错误] 请先连接窗口"))
            return False

        from ...workflows.discovery import script_supports_env
        run_env = self._selected_run_env()
        unsupported = [
            script.name for script in scripts
            if not script_supports_env({"env": script.env or []}, run_env)
        ]
        if unsupported:
            self._log_append(
                tr("[错误] 当前环境不支持以下脚本：") + "、".join(unsupported))
            return False

        # 批量运行不绑定某一个用户名；条目级跨目标互斥仍由 BatchWorker
        # 获取用户执行锁，并按既有语义记录跳过原因后继续。
        if not self._begin_automation(
            tr("批量执行"), username="", execution_scope="batch",
            check_device_busy=not prechecked_device_busy,
            owner=owner,
        ):
            return False

        run_context = self._current_run_context
        assert run_context is not None
        stop_check = run_context.stop_event.is_set
        # 批量：弹窗里的「停止任务」只结束当前这一条（task_stop_event），
        # 整批停止仍走 stop_event（F10 / 主停止按钮）。标记先于 ui_callback 创建。
        run_context.metadata["batch"] = True

        def task_stop_check() -> bool:
            return (
                run_context.stop_event.is_set()
                or run_context.task_stop_event.is_set()
            )

        task_stop_clear = run_context.task_stop_event.clear

        layout_name = self.layout_combo.currentData()
        layout = self._layout_manager.load_layout(layout_name)
        if not layout:
            self._log_append(f"[错误] 无法加载布局: {layout_name}")
            self._end_automation(tr("批量执行"))
            return False

        target_snapshot = self._running_target_snapshot
        assert target_snapshot is not None
        from ...runtime.execution import resolve_window_offset
        window_left, window_top = resolve_window_offset(
            target_snapshot.kind, target_snapshot.window, target_snapshot.input_ctrl,
        )

        from ..batch import BatchContext, BatchWorker

        def rebind_batch_window(
            window: dict, target_id: str = run_context.target_id,
        ) -> None:
            self._on_target_window_rebound(target_id, window)

        ctx = BatchContext(
            capture=target_snapshot.capture,
            ocr=run_context.ocr,
            input_ctrl=target_snapshot.input_ctrl,
            layout=layout,
            diagnostics=(self._task_diagnostics.launch_request()
                         if getattr(self, "_task_diagnostics", None) is not None else None),
            target_id=target_snapshot.id,
            target_kind=target_snapshot.kind,
            target_label=target_snapshot.display_name,
            task_run_id=run_context.task_run_id,
            input_kind=target_snapshot.input_kind,
            layout_name=str(layout_name or ""),
            run_env=run_env,
            input_sim=deepcopy(self._user_config.input_sim),
            delay_params=deepcopy(self._user_config.delay_params),
            android_apps=deepcopy(self._user_config.android_apps),
            android_device=target_snapshot.device,
            window_left=window_left,
            window_top=window_top,
            pause_event=getattr(self, '_pause_event', None),
            ui_callback=self._create_ui_callback(run_context),
            window_rebind_hook=rebind_batch_window,
            user_conflict_describer=self._describe_running_user,
            active_clock=run_context.active_clock,
        )

        worker = BatchWorker(
            spec=spec,
            ctx=ctx,
            session_manager=self._session_manager,
            stop_check=stop_check,
            task_stop_check=task_stop_check,
            task_stop_clear=task_stop_clear,
        )
        run_context.worker = worker
        run_context.metadata["batch_worker"] = worker
        batch_tab = self._batch_tab or self._ensure_batch_tab()
        batch_tab.bind_run(run_context.task_run_id)
        batch_tab.apply_run_task_plan(
            run_context.task_run_id, worker.task_plan_snapshot())

        # 信号连接：进度 → batch_tab，日志 → log_text
        # （批量层显式传递用户，不再联动主页面用户下拉）
        #
        # 接收者是 lambda，不是 QObject 槽：AutoConnection 会走「直连」，于是
        # update_run_progress 在批量工作线程里直接改 QTableWidget——进度更新可能
        # 丢失或乱序，表现为新一轮的格子还挂着上一轮的结果。显式排队投递到 GUI
        # 线程，与 apps/yysls 里后台任务的做法一致。
        worker.progress.connect(  # type: ignore[call-arg]  # PyQt6 存根未声明 type 参数
            lambda round_number, run_idx, label, script_id, status,
            run_id=run_context.task_run_id, tab=batch_tab:
            tab.update_run_progress(
                run_id, round_number, run_idx, label, script_id, status),
            Qt.ConnectionType.QueuedConnection)
        worker.progress_detail.connect(  # type: ignore[call-arg]
            lambda round_number, run_idx, label, script_id, status, reason,
            run_id=run_context.task_run_id, tab=batch_tab:
            tab.update_run_progress_detail(
                run_id, round_number, run_idx, label, script_id, status, reason),
            Qt.ConnectionType.QueuedConnection)
        worker.task_progress.connect(  # type: ignore[call-arg]
            lambda round_number, run_idx, script_id, script_name, view,
            run_id=run_context.task_run_id:
            self._on_batch_task_progress(
                run_id, round_number, run_idx, script_id, script_name, view),
            Qt.ConnectionType.QueuedConnection)
        if not self._progress_tick_timer.isActive():
            self._progress_tick_timer.start()
        worker.selected_task_plan.connect(  # type: ignore[call-arg]
            lambda run_idx, plan, run_id=run_context.task_run_id, tab=batch_tab:
            tab.apply_run_selected_unit_plan(run_id, run_idx, plan),
            Qt.ConnectionType.QueuedConnection)
        from .run_logs import RunLogEvent
        worker.log.connect(  # type: ignore[call-arg]  # PyQt6 存根未声明 type 参数
            lambda text, context=run_context: self._log_append(
                RunLogEvent.from_text(
                    str(text), task_run_id=context.task_run_id,
                    target_id=context.target_id,
                    target_label=context.target_snapshot.display_name,
                )
            ),
            Qt.ConnectionType.QueuedConnection,
        )
        # finished_all 在 run() 尚未退出时发出；此时释放最后一个 QThread
        # 引用可能让 Qt 直接终止进程。等线程真正结束后再解锁界面。
        worker.finished.connect(
            lambda run_id=run_context.task_run_id:
            self._on_batch_worker_finished(run_id)
        )

        self._current_worker = worker  # type: ignore[assignment]
        worker.start()
        return True

    def _on_batch_worker_finished(self, task_run_id: str = "") -> None:
        """批量线程完全退出后恢复界面并释放线程引用。"""
        manager = getattr(self, "_run_manager", None)
        run_context = manager.run(task_run_id) if manager is not None else None
        worker = (
            run_context.worker if run_context is not None
            else getattr(self, "_current_worker", None)
        )
        if worker is None:
            logger.error(f"批量完成时找不到运行实例: {task_run_id}")
            return
        worker.wait()
        batch_tab = self._batch_tab or self._ensure_batch_tab()
        if run_context is None:
            batch_tab.on_batch_finished({})
            self._end_automation(tr("批量执行"))
        else:
            terminal_status = str(getattr(worker, "_terminal_status", "") or "")
            if terminal_status in {"failed", "channel_fault"}:
                run_context.metadata["terminal_state"] = "failed"
            elif terminal_status == "interrupted":
                run_context.metadata["terminal_state"] = "interrupted"
            elif terminal_status == "completed":
                run_context.metadata["terminal_state"] = "completed"
            batch_tab.finish_run(task_run_id)
            self._end_automation(tr("批量执行"), run_context=run_context)

    def _open_batch_config(self):
        """工具菜单 → 批量配置：打开配置对话框"""
        from ..batch import BatchConfigDialog
        dlg = BatchConfigDialog(self._user_manager, self)
        dlg.saved.connect((self._batch_tab or self._ensure_batch_tab()).refresh_config)
        dlg.exec()

    # ─── 快捷键 + 关闭 ───────────────────────────────────────

    def keyPressEvent(self, event: QKeyEvent):  # type: ignore[override]
        """窗口内兜底：只在全局通道不可用时接管热键。

        按键位跟随「热键设置」，且要按修饰键比对——配置允许 ``Ctrl+F9`` 这类
        组合，只比主键会让带修饰键的配置在降级路径上永远不触发。
        """
        if not getattr(self, "_global_hotkeys_active", False):
            hk = self._user_config.hotkeys
            if self._hotkey_matches(event, hk.start):
                self._on_f9_start()
                return
            if self._hotkey_matches(event, hk.pause):
                self._on_pause_resume()
                return
            if self._hotkey_matches(event, hk.stop):
                self._request_stop()
                return
        super().keyPressEvent(event)

    @staticmethod
    def _hotkey_matches(event: QKeyEvent, binding: str) -> bool:
        """事件是否正好命中该配置（主键 + 修饰键都要对上）。"""
        parts = [p for p in str(binding or "").replace(" ", "").split("+") if p]
        if not parts:
            return False
        key = parts[-1].upper()
        if event.key() != getattr(Qt.Key, f"Key_{key}", None):
            return False
        modifiers = event.modifiers()
        wanted = (
            any(p.lower() in ("ctrl", "control") for p in parts[:-1]),
            any(p.lower() == "alt" for p in parts[:-1]),
            any(p.lower() == "shift" for p in parts[:-1]),
        )
        actual = (
            bool(modifiers & Qt.KeyboardModifier.ControlModifier),
            bool(modifiers & Qt.KeyboardModifier.AltModifier),
            bool(modifiers & Qt.KeyboardModifier.ShiftModifier),
        )
        return wanted == actual

    @staticmethod
    def _hotkey_label(label: str, key: str) -> str:
        from ..execution.hotkeys import hotkey_label
        return hotkey_label(label, key)

    @staticmethod
    def _hotkey_status(base: str, *items: tuple[str, str]) -> str:
        from ..execution.hotkeys import hotkey_status
        return hotkey_status(base, *items)

    def closeEvent(self, event):
        # QApplication 退出或重复 close() 可能再次投递关闭事件。资源清理只
        # 允许执行一次，尤其不能重复卸载热键、销毁 overlay 或关闭采集后端。
        if self._close_cleanup_started:
            super().closeEvent(event)
            return

        active_runs = self._run_manager.all_runs()
        if active_runs:
            reply = QMessageBox.question(
                self, tr("工作流运行中"),
                tr("当前有 {count} 个工作流正在运行，关闭程序将停止任务并等待安全退出。\n"
                   "确定要退出吗？").format(count=len(active_runs)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        else:
            guard_prompt = self._collect_close_guard_prompt()
            if guard_prompt is not None:
                title, message = guard_prompt
                reply = QMessageBox.question(
                    self, title, message,
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    event.ignore()
                    return
        # 非模态工具可能有未保存内容；让各窗口执行自己的关闭保护。任一窗口
        # 拒绝关闭时，主窗口也保持打开，且此时尚未请求停止运行中的工作流。
        if not self._close_modeless_tools():
            event.ignore()
            return
        if active_runs:
            runs = self._run_manager.request_stop_all()
            for run in runs:
                helper = run.ui_helper
                if helper is not None:
                    helper.close_active_dialog()
            if self._running:
                self._request_stop(stop_confirmed=True)
            unfinished = self._wait_for_run_workers(timeout_ms=10_000)
            if unfinished:
                labels = "、".join(
                    f"{run.name}（{run.target_snapshot.display_name}）"
                    for run in unfinished
                )
                QMessageBox.warning(
                    self, tr("任务仍在停止"),
                    tr("以下任务尚未安全结束，暂不关闭程序：\n{tasks}\n\n"
                       "请稍后再次关闭；如任务无法结束，可从系统中强制结束律匠。")
                    .format(tasks=labels),
                )
                event.ignore()
                return
        self._close_cleanup_started = True
        # 关闭期间不再新起启动期网络线程：公告失败会立刻把链推进到版本检查，
        # 收线之后又冒出运行中的 QThread，窗口销毁时 Qt 会 qFatal 打断进程。
        self._shutting_down = True
        # 先于等待后台线程：检查若在 wait() 里结束，结果不会再排进关闭后的事件队列。
        self._run_close_step("释放界面异步作用域", self._dispose_ui_async_scope)
        if self._tray_icon is not None:
            self._tray_icon.hide()
        # 每一步都单独兜底：只读实例保存脚本参数会抛 AccessDeniedError，
        # 以前它会从 closeEvent 直接冒出去，把后面的后台停止、录屏转正和
        # 连接释放全部跳过，退出变成一个没有收尾的半关闭。
        # 全局热键最先停：stop() 只投递停止信号不等线程结束，必须 join
        # 等钩子线程完成 UnhookWindowsHookEx；越早停，后续清理期间钩子
        # 回调踩空（退出时 TypeError 噪声乃至 access violation）的窗口越小
        self._run_close_step("停止全局热键", self._stop_hotkey_listener)
        self._run_close_step("保存脚本参数", self._save_displayed_params)
        # 退出时不能把分组筛选产生的默认展示项当成用户主动选择。
        self._run_close_step(
            "保存日常配置",
            lambda: self._save_daily_config(save_workflow=False))
        self._run_close_step("保存界面状态", self._save_ui_state)
        # 插件清理回调（如 ProfileEngine 停止、脚本运行器停止）
        self._run_close_step("停止插件后台任务", self._run_cleanup_callbacks)
        # 录屏进行中/待保存时自动转正保存，不丢数据
        self._run_close_step(
            "保存录屏", lambda: self._abort_screen_record(tr("关闭程序")))
        self._run_close_step("释放设备连接", self._dispose_execution_targets)
        self._run_close_step("停止红框提示", self._red_box_flash_timer.stop)
        self._run_close_step("销毁遮罩", self._overlay.destroy)
        # 收线放在最后：前面各步可能触发新的后台工作，这里是窗口销毁前
        # 最后一次保证「没有还在运行的 QThread」。销毁仍运行的线程包装器会让
        # Qt 直接 qFatal，退出变成进程崩溃。
        self._run_close_step("停止后台线程", self._stop_running_qthreads)
        try:
            super().closeEvent(event)
        except Exception as exc:
            logger.opt(exception=exc).warning(
                f"关闭清理步骤「提交关闭事件」失败: {exc}")
        logger.info("关闭清理完成")

    @staticmethod
    def _run_close_step(label: str, action: Callable[[], None]) -> None:
        """执行一步关闭清理，任何一步失败都不能阻断后面的清理。

        以前参数保存在这里裸调用：只读实例或任务占用时抛 RuntimeError
        子类，异常从 closeEvent 冒出去，后台线程停止、录屏转正和连接释放
        全部被跳过。失败只记 warning 并继续下一步。
        """
        try:
            action()
        except Exception as exc:  # noqa: BLE001 - 关闭链必须继续
            logger.opt(exception=exc).warning(
                f"关闭清理步骤「{label}」失败: {exc}")
            return
        logger.debug(f"关闭清理：{label} 完成")

    def _stop_hotkey_listener(self) -> None:
        """停全局热键并等待钩子卸载，避免清理期间回调踩空。

        置 ``_hotkeys_off`` 后，仍在后台线程里启动的监听器一到就绪就会被立刻
        注销，不会在退出过程中悄悄装上钩子。
        """
        self._hotkeys_off = True
        native = getattr(self, "_native_hotkeys", None)
        if native is not None:
            native.unregister_all()
        listener, self._hotkey_listener = self._hotkey_listener, None
        self._stop_listener_safely(listener)

    def _dispose_ui_async_scope(self) -> None:
        """释放主窗口异步作用域，丢弃所有尚未回调的启动/菜单网络任务。"""
        scope = getattr(self, "_ui_async_scope", None)
        if scope is not None:
            scope.dispose()

    def _stop_running_qthreads(self, *, timeout_ms: int = 3000) -> None:
        """关闭前停掉仍在运行的 QThread。

        Qt 在销毁仍运行的 QThread 包装器时会直接打印
        「QThread: Destroyed while thread '' is still running」，随后进程可能
        异常退出（无收尾、无崩溃栈）。本方法先通过 ``shutdown_ui_async`` 收线
        ``core.tasks`` 后台池，再对仍残留的 ``QThread``（如 ``ProfileEngine``、
        ``_DeviceWorker``、``WorkflowWorker``、``BatchWorker``）执行
        requestInterruption + quit，超时后退化为 terminate，保证关闭流程结束时
        没有存活的 QThread 被析构。
        """
        from PyQt6.QtCore import QThread
        from PyQt6.QtWidgets import QApplication

        from ..async_ops import shutdown_ui_async

        shutdown_ui_async(wait=False)

        # 设备扫描/连接循环靠取消标记退出，先置位再等线程结束。
        for worker in (
            getattr(self, "_device_worker", None),
            *tuple(getattr(self, "_retired_device_worker_set", ())),
        ):
            cancel = getattr(worker, "cancel", None)
            if callable(cancel):
                cancel()

        threads = list(self.findChildren(QThread))
        # 设备线程（含已退居后台的 retired 线程）创建时没有 parent，findChildren 看不到，单独补上。
        for device_thread in (
            getattr(self, "_device_thread", None),
            *tuple(getattr(self, "_retired_device_thread_set", ())),
        ):
            if device_thread is not None and device_thread not in threads:
                threads.append(device_thread)
        # 独立对话框/二维码刷新等后台线程会挂在 QApplication 下，主窗口退出时一并收尾。
        app = QApplication.instance()
        if app is not None:
            for app_thread in app.findChildren(
                QThread, options=Qt.FindChildOption.FindDirectChildrenOnly
            ):
                if app_thread not in threads:
                    threads.append(app_thread)

        for thread in threads:
            if not thread.isRunning():
                continue
            thread.requestInterruption()
            thread.quit()
            if thread.wait(timeout_ms):
                continue
            logger.warning(
                f"关闭时后台线程 {type(thread).__name__} 未在 {timeout_ms} ms "
                "内结束，强制终止"
            )
            thread.terminate()
            thread.wait(1000)

    def _run_cleanup_callbacks(self) -> None:
        """执行插件注册的关闭回调，单个失败不影响其余回调。"""
        for callback in self._cleanup_callbacks:
            try:
                callback()
            except Exception as exc:  # noqa: BLE001 - 其它插件仍需清理
                logger.warning(f"插件清理回调失败: {exc}")

    def _dispose_execution_targets(self) -> None:
        """释放全部执行目标独占的截图与代理资源。"""
        for target in list(self._execution_targets.all()):
            self._execution_targets.remove(target.id)
            self._dispose_execution_target(target)

    def _wait_for_run_workers(self, *, timeout_ms: int) -> tuple:
        """限时等待全部已登记 QThread；超时返回仍未结束的运行上下文。"""
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
        while True:
            unfinished = self._run_manager.unfinished_workers()
            if not unfinished:
                return ()
            remaining_ms = int(max(0.0, deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                return unfinished
            # 分片等待，避免一个线程独占整个退出预算，也让多个实例都获得
            # 响应停止请求的时间。finished 槽会在返回事件循环后统一收尾。
            slice_ms = max(1, min(100, remaining_ms))
            for run in unfinished:
                worker = run.worker
                if worker is not None:
                    worker.wait(slice_ms)
