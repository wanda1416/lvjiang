"""配置管理对话框（多 Tab）

基础设置（常规、字体、热键）、高级设置、应用注册、执行参数（输入、等待）、方案设置、
AI 设置、功能激活、网络与隐私。
基础设置/高级设置/字体/热键写 session.json（settings 节点）；应用注册、输入参数、等待参数和
方案设置的环境列表写 app.yaml（apps / input_simulation / delay_params / envs，
system ← local 合并），保存后以配置文件为准覆盖代码默认值。方案本身写 session.json
的 plans 节点——它是机器级运行态，与用户无关。热键保存后立即重建全局监听并生效。
"""

from typing import Any

from PyQt6.QtCore import Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QCursor, QDesktopServices
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStyle,
    QTabWidget,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from lvjiang.ui.widgets.combo_box import AutoWidthComboBox, ComboWidthMode

from ...core.config import (
    load_available_envs,
    load_user_config,
    save_app_config,
    save_settings,
)
from ...core.reserved_names import ensure_name_not_reserved
from ...i18n import tr, tr_in, tr_label
from ..widgets.button_styles import (
    apply_button_style,
    apply_compact_tool_button_style,
    exec_styled_message_box,
)
from ..widgets.theme import current_tokens

# 引擎级点击参数（InputBackend 自动生效，不暴露 key）：(字段名, 显示标签, 用途说明)
# 二元组范围用 min~max 两个输入框，用途说明通过行尾「?」按钮点击查看
_RANGE_FIELDS = [
    ("before_click_wait", tr("点击前延迟(秒)"), tr("每次点击前的随机等待，模拟人类反应时间")),
    ("after_click_wait", tr("点击后延迟(秒)"), tr("每次点击后的随机等待")),
    ("mouse_move_duration", tr("鼠标移动时长(秒)"), tr("鼠标/触控移动到目标位置的耗时")),
]

# 等待参数不可占用的保留 key（InputSimConfig 引擎级固定字段）
_RESERVED_KEYS = {name for name, *_ in _RANGE_FIELDS} | {
    "click_random_offset", "region_jitter_ratio", "clamp_out_of_bounds",
}

# 热键设置：HotkeyConfig 字段名 → 显示标签
_HOTKEY_FIELDS = [
    ("start", tr("开始执行")),
    ("pause", tr("暂停 / 恢复")),
    ("stop", tr("停止 / 结束")),
    ("record", tr("脚本录制")),
    ("toggle_window", tr("最小化 / 恢复窗口")),
]
_HOTKEY_LABELS = dict(_HOTKEY_FIELDS)
# 主键只开放 F8~F12：F1~F4 归菜单、F5~F7 归插件，这两段留给窗口内快捷键，
# 系统热键若占用裸键，窗口里的 QAction 就永远收不到。
_HOTKEY_CHOICES = [f"F{i}" for i in range(8, 13)]
#: 修饰键（值, 显示名）；值为空表示"不选修饰键"。
_MODIFIER_CHOICES = [
    ("", "无"),
    ("Alt", "Alt"),
    ("Ctrl", "Ctrl"),
    ("Shift", "Shift"),
]
# 菜单快捷键候选：只在本区间内选（F1~F4 / Alt+F1~F4 / Alt+字母）。
_MENU_SHORTCUT_CHOICES = (
    [f"F{i}" for i in range(1, 5)]
    + [f"Alt+F{i}" for i in range(1, 5)]
    + [f"Alt+{letter}" for letter in "BCDEFGHIJKLMNOPQRSTUVWXYZ"]
)

# 数值输入框统一定宽，避免被布局拉满整行
_SPIN_WIDTH = 90
# 热键行的两个下拉定宽：闭合框不随最长候选撑开，候选只在展开列表里体现。
_HOTKEY_MODIFIER_WIDTH = 76
_HOTKEY_KEY_WIDTH = 76
_MENU_SHORTCUT_WIDTH = 110


class _ActivationWorker(QThread):
    completed = pyqtSignal(object)

    def __init__(self, code: str, parent):
        super().__init__(parent)
        self.code = code

    def run(self):
        from ...core.license import Entitlement, try_activate
        try:
            result = try_activate(self.code)
        except Exception:
            result = Entitlement(reason="激活未完成，请重试；原认证保留")
        self.completed.emit(result)


def _radio_row(*buttons: QRadioButton) -> QWidget:
    """把一组单选横排成 QFormLayout 的一个 field"""
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    for button in buttons:
        layout.addWidget(button)
    layout.addStretch()
    return row


def _align_radio_columns(*rows: list[QRadioButton]) -> None:
    """让各行的第二个单选纵向对齐。

    每行第一个单选的文字长短不一（「前台输入 (SendInput)」比
    「ADB shell input 指令执行」短），HBoxLayout 紧挨着排，第二个单选的起始位置
    就各行各样。把第一列按最宽的那个撑成等宽，第二列自然成列。

    按 sizeHint 算而不是写死像素：这些文案要过 i18n，英文下宽度完全不同。
    """
    first_column = [row[0] for row in rows if row]
    if not first_column:
        return
    width = max(button.sizeHint().width() for button in first_column)
    for button in first_column:
        button.setMinimumWidth(width)


def _form_divider() -> QFrame:
    """功能分组之间的分隔线"""
    line = QFrame()
    line.setFrameShape(QFrame.Shape.HLine)
    line.setFrameShadow(QFrame.Shadow.Sunken)
    return line


class SettingsDialog(QDialog):
    """配置管理：按职责分块的设置页。"""

    hotkeys_saved = pyqtSignal(dict)
    menu_shortcuts_saved = pyqtSignal(dict)
    font_sizes_saved = pyqtSignal(dict)
    android_apps_saved = pyqtSignal(dict)
    plans_saved = pyqtSignal()
    restart_requested = pyqtSignal()
    #: 激活成功或刚打开在线配置开关：立刻补一轮后台下载（安装仍在下次启动）
    remote_config_sync_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("配置管理"))
        self.setMinimumSize(820, 560)
        self.resize(940, 720)
        self._config = load_user_config()
        # 构建方案页时可能会把旧版空值/失效值归一化为表单实际显示值，
        # 此时底部保存按钮尚未创建；先独立记录脏状态，等按钮创建后同步。
        self._dirty = False
        # 手势重试三项单独对照打开时的值。勾上再取消会回到原样，不能因为信号响过
        # 就一直算未保存；其它设置仍按「动过即脏」记在 _form_dirty 里。
        self._form_dirty = False
        self._saved_gesture_edit: tuple | None = None
        self._bypass_close_guard = False
        self._range_spins: dict[str, tuple[QDoubleSpinBox, QDoubleSpinBox]] = {}
        self._custom_rows: list[dict] = []
        self._setup_ui()
        self._connect_dirty_signals()

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        self._tabs = QTabWidget()
        self._tabs.addTab(self._build_grouped_tab([
            (tr("常规设置"), self._build_basic_tab()),
            (tr("总览设置"), self._build_font_tab()),
            (tr("热键设置"), self._build_hotkey_tab()),
        ]), tr("基础设置"))
        self._tabs.addTab(self._build_grouped_tab([
            (tr("Android 连接设置"), self._build_recovery_tab()),
        ]), tr("高级设置"))
        self._tabs.addTab(self._build_android_tab(), tr("应用注册"))
        self._tabs.addTab(self._build_grouped_tab([
            (tr("输入参数"), self._build_input_tab()),
            (tr("等待参数"), self._build_wait_tab()),
        ]), tr("执行参数"))
        self._tabs.addTab(self._build_plan_tab(), tr("方案设置"))
        from .ai import AISettingsPage
        self._ai_page = AISettingsPage(self)
        self._ai_tab_index = self._tabs.addTab(self._ai_page, tr("AI 设置"))
        self.finished.connect(self._ai_page.cancel_test)
        self._tabs.addTab(self._build_license_tab(), tr("功能激活"))
        self._privacy_tab_index = self._tabs.addTab(
            self._build_privacy_tab(), tr("网络与隐私"))
        layout.addWidget(self._tabs)

        # ── 底部按钮：保存（左）与关闭（右）隔开，语义不同 ──
        # 保存默认置灰，参数发生变更后启用；保存后不关闭对话框，可继续修改
        btn_row = QHBoxLayout()
        self._save_btn = QPushButton(tr("保存"))
        self._save_btn.setEnabled(self._dirty)
        self._save_btn.clicked.connect(self._on_save)
        btn_row.addWidget(self._save_btn)
        # 语言词表在启动时加载，改语言要重启才全局生效。提示紧贴保存按钮右侧，
        # 文字用**目标语言**查表（tr_in），否则用户看到的是自己刚换掉的那种语言。
        self._restart_hint = QLabel()
        self._restart_hint.setProperty("status", "warning")
        # 关闭自动换行：换行标签的最小宽度极小，横向布局里的 stretch 会把它压成
        # 两行——这行字本来就短，单行才不打断「保存 / 关闭」这一排的对齐。
        self._restart_hint.setWordWrap(False)
        self._restart_hint.setVisible(False)
        btn_row.addWidget(self._restart_hint)
        btn_row.addStretch()
        self._close_btn = QPushButton(tr("关闭"))
        self._close_btn.clicked.connect(self._on_close_clicked)
        btn_row.addWidget(self._close_btn)
        apply_button_style(self._save_btn)
        apply_button_style(self._close_btn, variant="neutral")
        layout.addLayout(btn_row)
        self._tabs.currentChanged.connect(self._refresh_save_button_visibility)
        self._refresh_save_button_visibility(self._tabs.currentIndex())

    @staticmethod
    def _build_grouped_tab(sections: list[tuple[str, QWidget]]) -> QScrollArea:
        """组合既有设置表单；滚动承接小屏幕与可增长的参数列表。"""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        layout = QVBoxLayout(content)
        for title, section in sections:
            section_layout = section.layout()
            if section_layout is not None:
                section_layout.setContentsMargins(0, 0, 0, 0)
                last = section_layout.itemAt(section_layout.count() - 1)
                if last is not None and last.spacerItem() is not None:
                    section_layout.takeAt(section_layout.count() - 1)
            group = QGroupBox(title)
            group_layout = QVBoxLayout(group)
            group_layout.addWidget(section)
            layout.addWidget(group)
        layout.addStretch()
        scroll.setWidget(content)
        return scroll

    # ─── 脏状态跟踪 ──────────────────────────────────

    def _mark_dirty(self, *_args):
        """任意参数变更后启用保存按钮"""
        self._form_dirty = True
        self._refresh_dirty()

    def _gesture_edit_state(self) -> tuple:
        return (
            self._gesture_retry_cb.isChecked(),
            self._gesture_retry_count.value(),
            self._gesture_retry_interval.text(),
        )

    def _remember_gesture_edit_state(self) -> None:
        self._saved_gesture_edit = self._gesture_edit_state()

    def _sync_gesture_dirty(self, *_args) -> None:
        """手势重试三项回到打开或上次保存的值时，不再单独算作未保存。"""
        self._refresh_dirty()

    def _refresh_dirty(self) -> None:
        saved = self._saved_gesture_edit
        gesture_dirty = saved is not None and self._gesture_edit_state() != saved
        self._dirty = self._form_dirty or gesture_dirty
        if hasattr(self, "_save_btn"):
            self._save_btn.setEnabled(self._dirty)

    def _has_unsaved_changes(self) -> bool:
        ai_page = getattr(self, "_ai_page", None)
        ai_dirty = bool(ai_page is not None and ai_page.is_dirty())
        return bool(getattr(self, "_dirty", False)) or ai_dirty

    def _confirm_close_with_unsaved(self) -> bool:
        """存在未保存修改时提示用户选择保存、放弃或取消关闭。"""
        if not self._has_unsaved_changes():
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(tr("未保存的修改"))
        box.setText(tr("当前有尚未保存的配置修改，关闭前是否保存？"))
        box.setStandardButtons(
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel
        )
        box.setDefaultButton(QMessageBox.StandardButton.Save)
        choice = exec_styled_message_box(box)
        if choice == QMessageBox.StandardButton.Cancel:
            return False
        if choice == QMessageBox.StandardButton.Save:
            if self._dirty and not self._on_save():
                return False
            ai_page = getattr(self, "_ai_page", None)
            if ai_page is not None and ai_page.is_dirty() and not ai_page.save():
                return False
            return True
        self._dirty = False
        return True

    def _on_close_clicked(self) -> None:
        if not self._confirm_close_with_unsaved():
            return
        self._bypass_close_guard = True
        self.accept()

    def reject(self) -> None:
        if not getattr(self, "_bypass_close_guard", False) and not self._confirm_close_with_unsaved():
            return
        self._bypass_close_guard = True
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt
        if not getattr(self, "_bypass_close_guard", False) and not self._confirm_close_with_unsaved():
            event.ignore()
            return
        self._bypass_close_guard = True
        super().closeEvent(event)

    def _refresh_save_button_visibility(self, index: int) -> None:
        """独立保存的 AI 页和即时保存的隐私页隐藏全局保存按钮。"""
        self._save_btn.setVisible(index not in {self._privacy_tab_index, self._ai_tab_index})
        self._update_restart_hint()

    def _update_restart_hint(self) -> None:
        """保存的语言与进程当前语言不一致时，用该语言提示重启生效。

        语言词表在启动时加载，保存后整个过程仍在旧语言下运行，所以这里必须按
        目标语言查表；一旦用户改回当前语言，提示立刻收起。提示跟着保存按钮
        显示——按钮被隐藏的页签上不该留下孤立的一行字。
        """
        from ...i18n import current_language

        target = self._lang_combo.currentData()
        if not target or target == current_language():
            self._restart_hint.clear()
            self._restart_hint.setVisible(False)
            return
        self._restart_hint.setText(tr_in("重启应用后生效", target))
        self._restart_hint.setVisible(not self._save_btn.isHidden())

    def _connect_dirty_signals(self):
        """UI 构建完成后统一连接变更信号（避免初始赋值触发）"""
        self._lang_combo.currentIndexChanged.connect(self._mark_dirty)
        self._capture_stream_radio.toggled.connect(self._mark_dirty)
        self._capture_static_radio.toggled.connect(self._mark_dirty)
        self._android_input_adb_radio.toggled.connect(self._mark_dirty)
        self._android_input_agent_radio.toggled.connect(self._mark_dirty)
        self._input_bg_radio.toggled.connect(self._mark_dirty)
        self._input_fg_radio.toggled.connect(self._mark_dirty)
        self._desktop_capture_fg_radio.toggled.connect(self._mark_dirty)
        self._desktop_capture_bg_radio.toggled.connect(self._mark_dirty)
        self._title_edit.textChanged.connect(self._mark_dirty)
        for entry in self._android_app_rows:
            self._connect_android_app_row_dirty(entry)
        self._offset_spin.valueChanged.connect(self._mark_dirty)
        self._jitter_spin.valueChanged.connect(self._mark_dirty)
        self._clamp_oob_cb.toggled.connect(self._mark_dirty)
        self._adb_fallback_cb.toggled.connect(self._mark_dirty)
        self._auto_start_shizuku_cb.toggled.connect(self._mark_dirty)
        self._remember_gesture_edit_state()
        self._gesture_retry_cb.toggled.connect(self._sync_gesture_dirty)
        self._gesture_retry_count.valueChanged.connect(self._sync_gesture_dirty)
        self._gesture_retry_interval.textChanged.connect(self._sync_gesture_dirty)
        for spin in self._recovery_spins.values():
            spin.valueChanged.connect(self._mark_dirty)
        for lo_spin, hi_spin in self._range_spins.values():
            lo_spin.valueChanged.connect(self._mark_dirty)
            hi_spin.valueChanged.connect(self._mark_dirty)
        for entry in self._custom_rows:
            self._connect_row_dirty(entry)
        for entry in self._env_rows:
            self._connect_env_row_dirty(entry)
        for modifier_combo, key_combo in self._hotkey_combos.values():
            modifier_combo.currentIndexChanged.connect(self._mark_dirty)
            key_combo.currentIndexChanged.connect(self._mark_dirty)
        for combo in self._menu_shortcut_combos.values():
            combo.currentIndexChanged.connect(self._mark_dirty)
        self._overview_font_spin.valueChanged.connect(self._mark_dirty)
        self._user_info_font_spin.valueChanged.connect(self._mark_dirty)

    def _connect_row_dirty(self, entry: dict):
        """连接单行等待参数的变更信号"""
        entry["key"].textChanged.connect(self._mark_dirty)
        entry["label"].textChanged.connect(self._mark_dirty)
        entry["lo"].valueChanged.connect(self._mark_dirty)
        entry["hi"].valueChanged.connect(self._mark_dirty)

    def _build_recovery_tab(self) -> QWidget:
        tab = QWidget()
        form = QFormLayout(tab)
        policy = self._config.android_recovery
        self._adb_fallback_cb = QCheckBox(tr("代理不可用时允许降级为 ADB 输入"))
        self._adb_fallback_cb.setChecked(policy.allow_adb_fallback)
        self._adb_fallback_cb.setToolTip(tr(
            "多指和并发手势不降级。动作是否已执行不确定时，不自动重复输入。"))
        form.addRow(self._adb_fallback_cb)
        self._auto_start_shizuku_cb = QCheckBox(tr("连接端侧执行时自动启动 Shizuku 服务"))
        self._auto_start_shizuku_cb.setChecked(policy.auto_start_shizuku)
        self._auto_start_shizuku_cb.setToolTip(tr(
            "手机重启后 Shizuku 服务进程会死亡，需要重启游戏的任务依赖它。"
            "开启后在连接端侧执行时自动检测并启动一次（仅在未运行时启动）。"))
        form.addRow(self._auto_start_shizuku_cb)
        self._recovery_form = form
        self._recovery_spins: dict[str, QSpinBox | QDoubleSpinBox] = {}
        wait_tip = tr(
            "次数用完后等人处理：选是重新检查，选否停止对应任务；"
            "关掉提示不会停止任务，顶部横幅会一直保留。")
        for name, label in (("stream_attempts", tr("建立流式传输尝试次数")),
                            ("agent_attempts", tr("代理重连次数")),
                            ("adb_attempts", tr("ADB 重连次数"))):
            spin = QSpinBox()
            spin.setRange(1, 10)
            spin.setValue(getattr(policy, name))
            spin.setFixedWidth(_SPIN_WIDTH)
            if name == "stream_attempts":
                spin.setToolTip(tr(
                    "首次建立视频流和断连后自动恢复视频流共用这个次数；"
                    "耗尽后等待人工处理，不会自动放弃任务。") + " " + wait_tip)
            else:
                spin.setToolTip(wait_tip)
            self._recovery_spins[name] = spin
            form.addRow(label, spin)
        interval = QDoubleSpinBox()
        interval.setRange(0.0, 30.0)
        interval.setDecimals(1)
        interval.setValue(policy.retry_interval)
        interval.setFixedWidth(_SPIN_WIDTH)
        self._recovery_spins["retry_interval"] = interval
        form.addRow(tr("重试间隔（秒）"), interval)
        adb_port = QSpinBox()
        adb_port.setRange(1024, 65535)
        adb_port.setValue(policy.adb_server_port)
        adb_port.setFixedWidth(_SPIN_WIDTH)
        adb_port.setToolTip(tr(
            "默认 5037（标准 ADB 端口）。若本机装有手机助手（如 vivo 办公套件）"
            "频繁重启 5037 导致掉线，可改为其他端口（如 5038）独立运行 ADB 服务；"
            "修改后重新扫描或连接设备生效。"))
        self._recovery_spins["adb_server_port"] = adb_port
        form.addRow(tr("ADB 服务端口"), adb_port)
        self._gesture_retry_cb = QCheckBox(tr("允许手势被打断后重试"))
        self._gesture_retry_cb.setChecked(policy.gesture_cancel_retry)
        self._gesture_retry_cb.setToolTip(tr(
            "短点击被系统取消后再点这么多次。间隔填等待参数名（如 step_interval）或秒数。"))
        form.addRow(self._gesture_retry_cb)
        self._gesture_retry_count = QSpinBox()
        self._gesture_retry_count.setRange(1, 10)
        self._gesture_retry_count.setValue(policy.gesture_cancel_attempts)
        self._gesture_retry_count.setFixedWidth(_SPIN_WIDTH)
        self._gesture_retry_interval = QLineEdit(policy.gesture_cancel_interval)
        self._gesture_retry_interval.setPlaceholderText(tr("step_interval 或秒数"))
        sample = self._gesture_retry_interval.fontMetrics().horizontalAdvance("step_interval")
        # style() 在控件还没接上 QApplication 风格时可能为 None；此时按无边框宽度估。
        style = self._gesture_retry_interval.style()
        frame = 0 if style is None else style.pixelMetric(
            QStyle.PixelMetric.PM_DefaultFrameWidth)
        self._gesture_retry_interval.setFixedWidth(sample * 2 + frame * 2)
        self._gesture_retry_interval.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        count_row = form.rowCount()
        form.addRow(tr("打断重试次数"), self._gesture_retry_count)
        interval_row = form.rowCount()
        form.addRow(tr("打断重试间隔"), self._gesture_retry_interval)
        self._gesture_retry_rows = (count_row, interval_row)
        self._gesture_retry_cb.toggled.connect(self._apply_gesture_retry_visibility)
        self._apply_gesture_retry_visibility(self._gesture_retry_cb.isChecked())
        return tab

    def _apply_gesture_retry_visibility(self, visible: bool) -> None:
        """取消勾选只隐藏次数和间隔，控件里已经填写的值留着。"""
        for row in self._gesture_retry_rows:
            self._recovery_form.setRowVisible(row, visible)

    # ─── Tab1 基础设置 ─────────────────────────────────────

    def _build_basic_tab(self) -> QWidget:
        """基础配置：语言 / 窗口（PC）/ 安卓，三组之间用分隔线断开。

        同类选项用同一种控件：窗口输入与安卓那两组都是二选一，统一成单选按钮，
        免得同一页里一处下拉、一处单选。
        """
        tab = QWidget()
        form = QFormLayout(tab)

        # ── 语言 ──
        from ...i18n import available_languages, current_language
        self._lang_combo = AutoWidthComboBox()
        for lang in available_languages():
            self._lang_combo.addItem(
                f"{lang['name']} ({lang['code']})", lang["code"])
        # 回填**已保存**的语言，而不是进程当前语言：改过语言但还没重启时两者不同，
        # 按 current_language() 回填会让待生效的选择在下次打开设置时被悄悄改回去。
        idx = self._lang_combo.findData(self._config.language)
        if idx < 0:
            idx = self._lang_combo.findData(current_language())
        if idx >= 0:
            self._lang_combo.setCurrentIndex(idx)
        form.addRow(tr("界面语言") + ":", self._lang_combo)

        form.addRow(_form_divider())

        # ── 窗口（PC 投屏）──
        # 前台在前、后台在后，和下面「窗口截图」的两项一一对应，扫一眼就能看出
        # 「前台输入 + 前台截图」「后台输入 + 后台截图」这两种常规搭配
        self._input_group = QButtonGroup(self)
        self._input_fg_radio = QRadioButton(tr("前台输入 (SendInput)"))
        self._input_bg_radio = QRadioButton(tr("后台输入 (PostMessage)"))
        self._input_group.addButton(self._input_fg_radio)
        self._input_group.addButton(self._input_bg_radio)
        self._input_bg_radio.setChecked(self._config.desktop_background_input)
        self._input_fg_radio.setChecked(
            not self._config.desktop_background_input)
        form.addRow(tr_label('窗口输入'), _radio_row(
            self._input_fg_radio, self._input_bg_radio))

        self._desktop_capture_group = QButtonGroup(self)
        self._desktop_capture_fg_radio = QRadioButton(tr("前台截图 (mss)"))
        self._desktop_capture_bg_radio = QRadioButton(tr("后台截图 (WGC，Beta)"))
        self._desktop_capture_group.addButton(self._desktop_capture_fg_radio)
        self._desktop_capture_group.addButton(self._desktop_capture_bg_radio)
        self._desktop_capture_bg_radio.setChecked(
            self._config.desktop_background_capture)
        self._desktop_capture_fg_radio.setChecked(
            not self._config.desktop_background_capture)
        # 细则只挂悬浮提示，不铺在页面上——和「设备端执行」同一处理
        self._desktop_capture_tip = tr(
            "实验功能：很多脚本暂时无法在该模式下跑通，不受理该功能的不可用反馈。"
            "后台截图让游戏窗口被别的窗口盖住时也能截图，代价是比前台截图略慢；"
            "它要求窗口输入同时为后台输入，窗口最小化时两者都拿不到画面。"
            "这里设的是默认值：主界面只有勾选「后台模式」后才会按它自动勾上"
            "「后台截图」，本次运行内仍可随时改。")
        self._desktop_capture_bg_radio.setToolTip(self._desktop_capture_tip)
        desktop_capture_row = _radio_row(
            self._desktop_capture_fg_radio, self._desktop_capture_bg_radio)
        desktop_capture_row.setToolTip(self._desktop_capture_tip)
        form.addRow(tr_label('窗口截图'), desktop_capture_row)

        self._title_edit = QLineEdit(self._config.desktop_window_title)
        self._title_edit.setPlaceholderText(tr("空串不自动定位窗口"))
        form.addRow(tr_label('窗口标题'), self._title_edit)

        form.addRow(_form_divider())

        # ── 安卓 ──
        self._android_input_group = QButtonGroup(self)
        self._android_input_adb_radio = QRadioButton(tr("ADB shell input 指令执行"))
        self._android_input_agent_radio = QRadioButton(
            tr("端侧执行（需安装律匠 App）"))
        self._android_input_group.addButton(self._android_input_adb_radio)
        self._android_input_group.addButton(self._android_input_agent_radio)
        self._android_input_adb_radio.setChecked(
            self._config.android_input_method == "adb")
        self._android_input_agent_radio.setChecked(
            self._config.android_input_method == "device_gesture")
        agent_tip = tr(
            "实验功能：手机需安装律匠 App 并开启无障碍服务；"
            "仅改变点击和滑动的执行通道，不改变截图方式。连接失败时回退 ADB shell input。")
        self._android_input_agent_radio.setToolTip(agent_tip)
        android_input_row = _radio_row(
            self._android_input_adb_radio, self._android_input_agent_radio)
        android_input_row.setToolTip(agent_tip)
        form.addRow(tr_label('安卓输入'), android_input_row)

        self._capture_group = QButtonGroup(self)
        self._capture_stream_radio = QRadioButton(tr("Scrcpy 流式截图"))
        self._capture_static_radio = QRadioButton(tr("ADB screencap 单帧截图"))
        self._capture_group.addButton(self._capture_stream_radio)
        self._capture_group.addButton(self._capture_static_radio)
        self._capture_stream_radio.setChecked(
            self._config.android_capture_method == "scrcpy")
        self._capture_static_radio.setChecked(
            self._config.android_capture_method == "screencap")
        form.addRow(tr_label('安卓截图'), _radio_row(
            self._capture_stream_radio, self._capture_static_radio))

        # 四行的第二个单选纵向对齐（后台输入 / 后台截图 / 端侧执行 / 单帧截图）
        _align_radio_columns(
            [self._input_fg_radio, self._input_bg_radio],
            [self._desktop_capture_fg_radio, self._desktop_capture_bg_radio],
            [self._android_input_adb_radio, self._android_input_agent_radio],
            [self._capture_stream_radio, self._capture_static_radio],
        )

        return tab

    # ─── 应用注册（ADB / PC）──────────────────────────────

    def _build_android_tab(self) -> QWidget:
        tab = QWidget()
        vbox = QVBoxLayout(tab)

        add_row = QHBoxLayout()
        add_btn = QPushButton(tr("添加应用"))
        add_btn.clicked.connect(self._on_add_android_app_row)
        apply_button_style(add_btn)
        add_row.addWidget(add_btn)
        add_row.addStretch()
        vbox.addLayout(add_row)

        caption = QLabel(tr(
            "每个应用可同时绑定 Android 与 Windows。运行时按当前实际连接目标选择绑定，"
            "与工作流环境无关；连接后可用对应的「获取连接信息」自动回填。"
        ))
        caption.setWordWrap(True)
        vbox.addWidget(caption)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        cards = QWidget()
        self._android_app_grid = QVBoxLayout(cards)
        self._android_app_grid.setContentsMargins(0, 0, 0, 0)
        scroll.setWidget(cards)
        vbox.addWidget(scroll, 1)

        self._android_app_rows: list[dict] = []
        self._android_app_grid.addStretch()
        for name, app in self._config.android_apps.items():
            self._add_android_app_row(
                name=name,
                package=app.package,
                activity=app.activity,
                orientation=app.orientation,
                executable=app.executable,
                window_title=app.window_title,
                saved=True,
            )
        return tab

    def _on_add_android_app_row(self) -> None:
        entry = self._add_android_app_row()
        self._connect_android_app_row_dirty(entry)
        self._mark_dirty()

    def _add_android_app_row(
        self, name: str = "", package: str = "", activity: str = "",
        orientation: str = "any", executable: str = "", window_title: str = "",
        saved: bool = False,
    ) -> dict:
        card = QGroupBox(tr("应用"))
        card_layout = QVBoxLayout(card)

        header = QHBoxLayout()
        header.addWidget(QLabel(tr_label('应用名')))
        name_edit = QLineEdit(name)
        name_edit.setPlaceholderText(tr("如 game"))
        header.addWidget(name_edit, 1)
        detect_btn = QPushButton(tr("获取信息"))
        header.addWidget(detect_btn)
        delete_btn = QPushButton(tr("删除应用"))
        header.addWidget(delete_btn)
        card_layout.addLayout(header)

        android_group = QGroupBox("Android / ADB")
        android_form = QFormLayout(android_group)
        package_edit = QLineEdit(package)
        package_edit.setPlaceholderText(tr("如 com.example.game"))
        android_form.addRow(tr_label('包名'), package_edit)
        activity_edit = QLineEdit(activity)
        activity_edit.setPlaceholderText(tr("留空自动解析 Launcher"))
        android_form.addRow(tr_label('Activity'), activity_edit)
        orientation_combo = AutoWidthComboBox()
        orientation_combo.addItem(tr("不限"), "any")
        orientation_combo.addItem(tr("横屏"), "landscape")
        orientation_combo.addItem(tr("竖屏"), "portrait")
        index = orientation_combo.findData(orientation)
        orientation_combo.setCurrentIndex(index if index >= 0 else 0)
        android_form.addRow(tr_label('期望方向'), orientation_combo)
        card_layout.addWidget(android_group)

        windows_group = QGroupBox("Windows")
        windows_form = QFormLayout(windows_group)
        executable_edit = QLineEdit(executable)
        executable_edit.setPlaceholderText(tr("首次窗口定位后可自动获取"))
        windows_form.addRow(tr_label('可执行文件'), executable_edit)
        window_title_edit = QLineEdit(window_title)
        window_title_edit.setPlaceholderText(tr("用于重启后重新发现窗口"))
        windows_form.addRow(tr_label('窗口标题'), window_title_edit)
        card_layout.addWidget(windows_group)

        entry = {
            "name": name_edit, "package": package_edit,
            "activity": activity_edit, "orientation": orientation_combo,
            "executable": executable_edit, "window_title": window_title_edit,
            "card": card,
            "saved": saved,
        }
        delete_btn.clicked.connect(lambda: self._remove_android_app_row(entry))
        apply_button_style(delete_btn, variant="danger")
        detect_btn.clicked.connect(lambda: self._apply_connected_app_info(entry))
        apply_button_style(detect_btn, variant="neutral")
        self._android_app_rows.append(entry)
        self._android_app_grid.insertWidget(
            max(0, self._android_app_grid.count() - 1), card)
        return entry

    def _connect_android_app_row_dirty(self, entry: dict) -> None:
        entry["name"].textChanged.connect(self._mark_dirty)
        entry["package"].textChanged.connect(self._mark_dirty)
        entry["activity"].textChanged.connect(self._mark_dirty)
        entry["orientation"].currentIndexChanged.connect(self._mark_dirty)
        entry["executable"].textChanged.connect(self._mark_dirty)
        entry["window_title"].textChanged.connect(self._mark_dirty)

    def _apply_connected_app_info(self, entry: dict) -> None:
        from ...core.app_controller import get_active_connected_app_info

        info = get_active_connected_app_info()
        if info is None:
            QMessageBox.information(
                self,
                tr("获取连接信息"),
                tr("尚无对应类型的连接信息，请先在主窗口连接设备或定位窗口。"),
            )
            return
        platform = info.get("platform")
        if platform == "android":
            if not info.get("package"):
                QMessageBox.warning(
                    self, tr("获取连接信息"), tr("未识别到设备当前前台应用。"))
                return
            entry["package"].setText(info["package"])
            entry["activity"].setText(info.get("activity", ""))
            index = entry["orientation"].findData(info.get("orientation", "any"))
            entry["orientation"].setCurrentIndex(max(0, index))
        else:
            if not info.get("executable"):
                QMessageBox.warning(
                    self, tr("获取连接信息"), tr("无法读取所连接窗口的可执行文件。"))
                return
            entry["executable"].setText(info["executable"])
            entry["window_title"].setText(info.get("window_title", ""))
        self._mark_dirty()

    def _remove_android_app_row(self, entry: dict) -> None:
        self._android_app_rows.remove(entry)
        self._android_app_grid.removeWidget(entry["card"])
        entry["card"].deleteLater()
        self._mark_dirty()

    # ─── Tab2 输入参数（引擎级点击参数与越界处理）─────────

    def _build_input_tab(self) -> QWidget:
        tab = QWidget()
        form = QFormLayout(tab)
        sim = self._config.input_sim

        for name, label, tip in _RANGE_FIELDS:
            lo, hi = getattr(sim, name)
            form.addRow(f"{label}:", self._build_range_row(name, lo, hi, tip))

        self._offset_spin = QSpinBox()
        self._offset_spin.setRange(0, 50)
        self._offset_spin.setValue(sim.click_random_offset)
        self._offset_spin.setFixedWidth(_SPIN_WIDTH)
        form.addRow(tr_label('坐标随机偏移(px)'), self._spin_with_tip(
            self._offset_spin, tr("点击坐标附加 ±N 像素的随机偏移")))

        self._jitter_spin = QDoubleSpinBox()
        self._jitter_spin.setRange(0.0, 0.49)
        self._jitter_spin.setSingleStep(0.01)
        self._jitter_spin.setDecimals(2)
        self._jitter_spin.setValue(sim.region_jitter_ratio)
        self._jitter_spin.setFixedWidth(_SPIN_WIDTH)
        form.addRow(tr_label('默认点击范围半径'), self._spin_with_tip(
            self._jitter_spin,
            tr("未单独标定点击区域时，落点框从区域中心向四边延伸的比例。"
               "0.25 = 落点覆盖区域中间的一半；必须小于 0.5")))

        # 上面几项是「怎么点」的拟人参数，下面这项是「算错了怎么办」的失败
        # 策略，两类不是一回事，用分隔线隔开
        form.addRow(_form_divider())

        self._clamp_oob_cb = QCheckBox(tr("越界坐标自动截断"))
        self._clamp_oob_cb.setChecked(sim.clamp_out_of_bounds)
        clamp_tip = tr(
            "引擎算出的点击/拖拽坐标跑到画面外时怎么办。\n"
            "不勾选（默认）：报错并结束本次运行——越界说明脚本的位移参数与当前"
            "面板几何不匹配，自动截断会把「滚两行」悄悄变成「滚一行」，脚本和"
            "日志都看不出来。\n"
            "勾选：引擎截断到画面边界并记一条 warning，本次运行继续。\n"
            "判定在引擎层完成：同一个越界坐标，设备端无障碍手势是硬拒绝，"
            "而桌面与 adb shell input 会静默接受，指望后端拦不住。")
        self._clamp_oob_cb.setToolTip(clamp_tip)
        clamp_row = QWidget()
        clamp_layout = QHBoxLayout(clamp_row)
        clamp_layout.setContentsMargins(0, 0, 0, 0)
        clamp_layout.addWidget(self._clamp_oob_cb)
        clamp_layout.addStretch()
        clamp_row.setToolTip(clamp_tip)
        form.addRow(tr_label('坐标越界处理'), clamp_row)

        return tab

    # ─── Tab3 等待参数（命名等待，供 wait 按 key 引用）────

    def _build_wait_tab(self) -> QWidget:
        tab = QWidget()
        vbox = QVBoxLayout(tab)

        caption = QLabel("工作流通过 wait <key>（DSL）或 wait_delay(key)（代码）按 key 引用，"
                         "在等待范围内随机取值。")
        caption.setWordWrap(True)
        vbox.addWidget(caption)

        # 表头与数据行共用同一 QGridLayout，保证列对齐
        self._custom_grid = QGridLayout()
        self._custom_grid.setColumnStretch(0, 3)
        self._custom_grid.setColumnStretch(1, 3)
        self._custom_grid.addWidget(QLabel(tr("参数 key")), 0, 0)
        self._custom_grid.addWidget(QLabel(tr("名称")), 0, 1)
        self._custom_grid.addWidget(QLabel(tr("等待范围(秒)")), 0, 2, 1, 3)
        vbox.addLayout(self._custom_grid)

        for key, item in self._config.delay_params.items():
            self._add_custom_row(key, item.label, *item.range, saved=True)  # type: ignore[misc]

        add_row = QHBoxLayout()
        add_btn = QPushButton(tr("添加参数"))
        add_btn.clicked.connect(self._on_add_custom_row)
        apply_button_style(add_btn)
        add_row.addWidget(add_btn)
        add_row.addStretch()
        vbox.addLayout(add_row)

        vbox.addStretch()
        return tab

    # ─── Tab4 系统参数（可用目标环境）────────────────────

    def _build_plan_tab(self) -> QWidget:
        """方案设置 Tab：上半「连接方案」，下半原有的「系统参数」。"""
        tab = QWidget()
        vbox = QVBoxLayout(tab)

        plans_box = QGroupBox(tr("连接方案"))
        plans_box.setLayout(self._build_plan_manager_layout())
        vbox.addWidget(plans_box, 1)

        env_box = QGroupBox(tr("系统参数"))
        env_layout = QVBoxLayout(env_box)
        env_layout.addWidget(self._build_env_tab())
        vbox.addWidget(env_box)
        return tab

    # ─── 连接方案 ──────────────────────────────────

    def _build_plan_manager_layout(self) -> QHBoxLayout:
        """左侧方案列表 + 右侧方案详情。"""
        from ...core.config.plans import load_plans

        self._plans = load_plans()
        row = QHBoxLayout()

        left = QVBoxLayout()
        caption = QLabel(
            tr("方案把图库、环境、布局绑成一个整体，并声明连接模式和启动权限要求。"))
        caption.setWordWrap(True)
        left.addWidget(caption)
        self._plan_list = QListWidget()
        self._plan_list.currentRowChanged.connect(self._on_plan_row_changed)
        left.addWidget(self._plan_list, 1)
        buttons = QHBoxLayout()
        new_btn = QPushButton(tr("新建"))
        new_btn.clicked.connect(self._on_new_plan)
        from_current_btn = QPushButton(tr("从当前组合新建"))
        from_current_btn.clicked.connect(self._on_new_plan_from_current)
        self._plan_delete_btn = QPushButton(tr("删除"))
        self._plan_delete_btn.clicked.connect(self._on_delete_plan)
        apply_button_style(new_btn, from_current_btn)
        apply_button_style(self._plan_delete_btn, variant="danger")
        buttons.addWidget(new_btn)
        buttons.addWidget(from_current_btn)
        buttons.addWidget(self._plan_delete_btn)
        buttons.addStretch()
        left.addLayout(buttons)
        row.addLayout(left, 3)

        form = QFormLayout()
        self._plan_name_edit = QLineEdit()
        self._plan_name_edit.textChanged.connect(self._on_plan_name_edited)
        form.addRow(tr("名称") + ":", self._plan_name_edit)
        self._plan_space_combo = AutoWidthComboBox()
        space_db = self._space_db()
        for key in self._available_spaces():
            self._plan_space_combo.addItem(space_db.space_label(key), key)
        form.addRow(tr("图库") + ":", self._plan_space_combo)
        self._plan_env_combo = AutoWidthComboBox()
        for key, display in load_available_envs():
            self._plan_env_combo.addItem(display, key)
        form.addRow(tr("环境") + ":", self._plan_env_combo)
        self._plan_layout_combo = AutoWidthComboBox()
        for entry in self._available_layouts():
            self._plan_layout_combo.addItem(entry.name, entry.key)
        form.addRow(tr("布局") + ":", self._plan_layout_combo)
        modes = QHBoxLayout()
        self._plan_mode_window = QCheckBox(tr("窗口模式"))
        self._plan_mode_adb = QCheckBox(tr("ADB 模式"))
        modes.addWidget(self._plan_mode_window)
        modes.addWidget(self._plan_mode_adb)
        modes.addStretch()
        form.addRow(tr("模式") + ":", modes)
        self._plan_requires_admin = QCheckBox(
            tr("仅 Windows 生效：开始执行前要求律匠以管理员身份运行"))
        form.addRow(tr("管理员权限") + ":", self._plan_requires_admin)
        # 分发：勾上则方案写进 app.yaml 随包发布，否则留在本机 session.json。
        # 只有开发模式看得到——普通用户既不该改发行配置，也不需要理解这层。
        self._plan_distribute = QCheckBox(
            tr("写入 app.yaml，随安装包分发"))
        self._plan_distribute_label = QLabel(tr("分发") + ":")
        form.addRow(self._plan_distribute_label, self._plan_distribute)
        if not self._plan_dev_mode():
            self._plan_distribute_label.hide()
            self._plan_distribute.hide()
        for widget in (self._plan_space_combo, self._plan_env_combo,
                       self._plan_layout_combo):
            widget.currentIndexChanged.connect(self._on_plan_field_edited)
        for box in (self._plan_mode_window, self._plan_mode_adb,
                    self._plan_requires_admin,
                    self._plan_distribute):
            box.toggled.connect(self._on_plan_field_edited)
        row.addLayout(form, 4)

        self._refresh_plan_list()
        return row

    def _space_db(self):
        """当前界面在用的图库库实例（缺省新建一个，仅用于取空间展示名）。"""
        host_db = getattr(self.parent(), "_reference_db", None)
        if host_db is not None:
            return host_db
        from ...core.reference_db import ReferenceDatabase
        return ReferenceDatabase()

    def _available_spaces(self) -> list[str]:
        """空间 **key** 列表；展示名由 :meth:`ReferenceDatabase.space_label` 解析。"""
        return list(self._space_db().get_spaces())

    def _available_layouts(self):
        host_manager = getattr(self.parent(), "_layout_manager", None)
        if host_manager is None:
            from ...core.layout.manager import LayoutConfigManager
            host_manager = LayoutConfigManager()
        return host_manager.list_layout_entries()

    @staticmethod
    def _plan_dev_mode() -> bool:
        from ...core.config.resolver import get_resolver
        return get_resolver().is_dev_mode()

    def _plan_is_editable(self, plan) -> bool:
        """分发方案随安装包下发，普通用户只能看不能改。"""
        if plan is None:
            return False
        return self._plan_dev_mode() or not plan.distributed

    def _current_plan(self):
        row = self._plan_list.currentRow()
        if 0 <= row < len(self._plans):
            return self._plans[row]
        return None

    def _refresh_plan_list(self, select: int = -1) -> None:
        self._plan_list.blockSignals(True)
        self._plan_list.clear()
        for plan in self._plans:
            self._plan_list.addItem(plan.name)
        row = select if 0 <= select < len(self._plans) else (
            0 if self._plans else -1)
        self._plan_list.setCurrentRow(row)
        self._plan_list.blockSignals(False)
        self._load_plan_into_form(self._current_plan())

    def _load_plan_into_form(self, plan) -> None:
        from ...core.config.plans import PLAN_MODE_ADB, PLAN_MODE_WINDOW

        widgets = (self._plan_name_edit, self._plan_space_combo,
                   self._plan_env_combo, self._plan_layout_combo,
                   self._plan_mode_window, self._plan_mode_adb,
                   self._plan_requires_admin,
                   self._plan_distribute)
        for widget in widgets:
            widget.blockSignals(True)
        editable = self._plan_is_editable(plan)
        for widget in widgets:
            widget.setEnabled(editable)
        self._plan_delete_btn.setEnabled(editable)
        self._plan_name_edit.setText(plan.name if plan else "")
        space_idx = self._plan_space_combo.findData(plan.space) if plan else -1
        self._plan_space_combo.setCurrentIndex(max(space_idx, 0))
        env_idx = self._plan_env_combo.findData(plan.env) if plan else -1
        self._plan_env_combo.setCurrentIndex(max(env_idx, 0))
        layout_idx = (self._plan_layout_combo.findData(plan.layout)
                      if plan else -1)
        self._plan_layout_combo.setCurrentIndex(max(layout_idx, 0))
        self._plan_mode_window.setChecked(
            bool(plan) and PLAN_MODE_WINDOW in plan.modes)
        self._plan_mode_adb.setChecked(
            bool(plan) and PLAN_MODE_ADB in plan.modes)
        self._plan_requires_admin.setChecked(
            bool(plan) and plan.requires_admin)
        self._plan_distribute.setChecked(bool(plan) and plan.distributed)
        for widget in widgets:
            widget.blockSignals(False)
        # 上面是在 blockSignals 里填的，编辑回调不会触发；而 max(idx, 0) 会把
        # 空值或已失效的值静默显示成第一项。不回写的话表单显示的和方案里存的
        # 就对不上——新建的方案三项全是空串，选中后主界面三个框纹丝不动。
        # 只读方案例外：它引用的图库/布局在这台机器上可能根本不存在，回退到
        # 第一项再回写，等于让用户「看一眼」就篡改了随包分发的配置。
        if editable and self._write_form_into_plan(plan):
            self._mark_dirty()

    def _on_plan_row_changed(self, _row: int) -> None:
        self._load_plan_into_form(self._current_plan())

    def _on_plan_name_edited(self, text: str) -> None:
        plan = self._current_plan()
        if not self._plan_is_editable(plan):
            return
        plan.name = text
        item = self._plan_list.currentItem()
        if item is not None:
            item.setText(text)
        self._mark_dirty()

    def _write_form_into_plan(self, plan) -> bool:
        """把表单当前显示的值写进方案，返回是否真的有变化。

        所见即所存：表单上显示什么，方案里就必须存什么。
        """
        from ...core.config.plans import PLAN_MODE_ADB, PLAN_MODE_WINDOW

        modes = []
        if self._plan_mode_window.isChecked():
            modes.append(PLAN_MODE_WINDOW)
        if self._plan_mode_adb.isChecked():
            modes.append(PLAN_MODE_ADB)
        updated = (
            self._plan_space_combo.currentData() or "",
            self._plan_env_combo.currentData() or "",
            self._plan_layout_combo.currentData() or "",
            modes,
            self._plan_requires_admin.isChecked(),
            self._plan_distribute.isChecked(),
        )
        current = (plan.space, plan.env, plan.layout, plan.modes,
                   plan.requires_admin, plan.distributed)
        if current == updated:
            return False
        (plan.space, plan.env, plan.layout, plan.modes,
         plan.requires_admin, plan.distributed) = updated
        return True

    def _on_plan_field_edited(self, *_args) -> None:
        plan = self._current_plan()
        if not self._plan_is_editable(plan):
            return
        self._write_form_into_plan(plan)
        self._mark_dirty()

    def _append_plan(self, plan) -> None:
        self._plans.append(plan)
        self._refresh_plan_list(select=len(self._plans) - 1)
        self._plan_name_edit.setFocus()
        self._plan_name_edit.selectAll()
        self._mark_dirty()

    def _on_new_plan(self) -> None:
        from ...core.config.plans import PLAN_MODES, Plan
        self._append_plan(Plan.create(tr("新方案"), modes=list(PLAN_MODES)))

    def _on_new_plan_from_current(self) -> None:
        """拿主界面手上那套组合直接建方案——迁移成本最低的一条路。"""
        from ...core.config.plans import PLAN_MODE_ADB, PLAN_MODE_WINDOW, Plan

        host = self.parent()
        space_combo = getattr(host, "reference_space_combo", None)
        env_combo = getattr(host, "_env_combo", None)
        layout_combo = getattr(host, "layout_combo", None)
        backend = getattr(host, "_backend", None)
        modes = [backend] if backend in (PLAN_MODE_WINDOW, PLAN_MODE_ADB) \
            else [PLAN_MODE_WINDOW, PLAN_MODE_ADB]
        self._append_plan(Plan.create(
            tr("新方案"),
            space=space_combo.currentText() if space_combo else "",
            env=(env_combo.currentData() or "") if env_combo else "",
            layout=(layout_combo.currentData() or "") if layout_combo else "",
            modes=modes,
        ))

    def _on_delete_plan(self) -> None:
        plan = self._current_plan()
        if not self._plan_is_editable(plan):
            return
        confirmed = QMessageBox.question(
            self, tr("删除方案"),
            tr("确定删除方案「{name}」吗？").format(name=plan.name),
        ) == QMessageBox.StandardButton.Yes
        if not confirmed:
            return
        row = self._plan_list.currentRow()
        self._plans.remove(plan)
        self._refresh_plan_list(select=min(row, len(self._plans) - 1))
        self._mark_dirty()

    def _collect_plans(self) -> list:
        return list(self._plans)

    def _validate_plans(self) -> str:
        """返回错误说明；空串表示通过。"""
        for plan in self._plans:
            if not plan.name.strip():
                return tr("方案名称不能为空")
            if not plan.modes:
                return tr("方案「{name}」至少要勾选一种连接模式").format(
                    name=plan.name)
        return ""

    def _build_env_tab(self) -> QWidget:
        """系统参数：可用目标环境列表"""
        tab = QWidget()
        vbox = QVBoxLayout(tab)

        caption = QLabel(tr("目标环境决定 DSL 中 env() 的返回值，用于区分 PC 游戏与手游的导航策略。指游戏运行的目标环境，非本机系统环境。"))
        caption.setWordWrap(True)
        vbox.addWidget(caption)

        # 表头
        self._env_grid = QGridLayout()
        self._env_grid.setColumnStretch(0, 2)
        self._env_grid.setColumnStretch(1, 3)
        self._env_grid.addWidget(QLabel(tr("环境 key")), 0, 0)
        self._env_grid.addWidget(QLabel(tr("显示名称")), 0, 1)
        vbox.addLayout(self._env_grid)

        # 加载当前环境列表
        self._env_rows: list[dict] = []
        for key, name in load_available_envs():
            self._add_env_row(key, name, saved=True)

        add_row = QHBoxLayout()
        add_btn = QPushButton(tr("添加环境"))
        add_btn.clicked.connect(self._on_add_env_row)
        apply_button_style(add_btn)
        add_row.addWidget(add_btn)
        add_row.addStretch()
        vbox.addLayout(add_row)

        vbox.addStretch()
        return tab

    def _on_add_env_row(self):
        """用户点击添加环境"""
        entry = self._add_env_row()
        self._connect_env_row_dirty(entry)
        self._mark_dirty()

    def _add_env_row(self, key: str = "", name: str = "", saved: bool = False) -> dict:
        """向共享网格追加一行环境配置"""
        key_edit = QLineEdit(key)
        key_edit.setPlaceholderText(tr("如 ios"))
        key_edit.setMinimumWidth(100)

        name_edit = QLineEdit(name)
        name_edit.setPlaceholderText(tr("显示名称"))
        name_edit.setMinimumWidth(100)

        entry = {"key": key_edit, "name": name_edit, "saved": saved}
        del_btn = QPushButton(tr("删除"))
        del_btn.clicked.connect(lambda: self._remove_env_row(entry))
        apply_button_style(del_btn, variant="danger")

        widgets = [key_edit, name_edit, del_btn]
        entry["widgets"] = widgets
        grid_row = self._env_grid.rowCount()
        for col, widget in enumerate(widgets):
            self._env_grid.addWidget(widget, grid_row, col)

        self._env_rows.append(entry)
        return entry

    def _connect_env_row_dirty(self, entry: dict):
        """连接环境行的变更信号"""
        entry["key"].textChanged.connect(self._mark_dirty)
        entry["name"].textChanged.connect(self._mark_dirty)

    def _remove_env_row(self, entry: dict):
        """删除一行环境配置"""
        self._env_rows.remove(entry)
        for widget in entry["widgets"]:
            self._env_grid.removeWidget(widget)
            widget.deleteLater()
        self._mark_dirty()

    # ─── Tab5 字体设置 ─────────────────────────────

    @staticmethod
    def _default_font_point_size(widget: QWidget) -> int:
        size = widget.font().pointSize()
        return size if 8 <= size <= 24 else 10

    def _build_font_tab(self) -> QWidget:
        """用户总览/用户信息内容区字号，不影响顶部工具栏。"""
        tab = QWidget()
        vbox = QVBoxLayout(tab)

        row = QHBoxLayout()
        row.setSpacing(8)
        default_size = self._default_font_point_size(tab)
        fonts = self._config.font_sizes

        self._overview_font_spin = QSpinBox()
        self._overview_font_spin.setRange(8, 24)
        self._overview_font_spin.setSuffix(" pt")
        self._overview_font_spin.setValue(fonts.user_overview or default_size)
        self._overview_font_spin.setFixedWidth(_SPIN_WIDTH)
        row.addWidget(QLabel(tr("用户总览内容字号") + ":"))
        row.addWidget(self._overview_font_spin)

        row.addSpacing(24)

        self._user_info_font_spin = QSpinBox()
        self._user_info_font_spin.setRange(8, 24)
        self._user_info_font_spin.setSuffix(" pt")
        self._user_info_font_spin.setValue(fonts.user_info or default_size)
        self._user_info_font_spin.setFixedWidth(_SPIN_WIDTH)
        row.addWidget(QLabel(tr("用户信息内容字号") + ":"))
        row.addWidget(self._user_info_font_spin)
        row.addStretch(1)

        vbox.addLayout(row)
        vbox.addStretch()
        return tab

    # ─── Tab6 热键设置（全局热键 + 菜单快捷键）─────────────

    def _build_hotkey_tab(self) -> QWidget:
        """热键设置 Tab：全局热键（修饰键 + F8~F12）与菜单快捷键。

        两段分开画：上半是系统级全局热键（软件运行期间始终响应），下半是窗口内
        菜单快捷键（失焦即失效，不抢游戏按键）。键位区间也分开——菜单用 F1~F4
        与 Alt+字母，全局热键用 F8~F12。
        """
        from ..menu_shortcuts import CORE_MENU_ITEMS, resolved

        tab = QWidget()
        vbox = QVBoxLayout(tab)

        # 系统级全局热键与菜单快捷键共用同一 3 列 QGridLayout（三组栏位分别占
        # col 0/1、col 3/4、col 6/7，栏间以 col=2/5 留白），确保上下三列严格对齐。
        cols = 3
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        grid.setColumnMinimumWidth(2, 16)
        grid.setColumnMinimumWidth(5, 16)
        grid.setColumnStretch(8, 1)
        self._hotkey_grid = grid

        def _section_title(title: str, tip: str, *, top_margin: int = 0) -> QWidget:
            box = QWidget()
            row = QHBoxLayout(box)
            row.setContentsMargins(0, top_margin, 0, 0)
            row.setSpacing(6)
            lbl = QLabel(title)
            lbl.setStyleSheet("font-weight: bold;")
            row.addWidget(lbl)
            row.addWidget(self._tip_button(tip))
            row.addStretch(1)
            return box

        grid.addWidget(
            _section_title(
                tr("全局热键"),
                tr("系统级全局热键，保存后立即生效。"),
            ),
            0, 0, 1, 9,
        )

        hk = self._config.hotkeys
        self._hotkey_combos: dict[str, tuple[Any, Any]] = {}
        for idx, (name, label) in enumerate(_HOTKEY_FIELDS):
            grid_row = 1 + idx // cols
            col_group = idx % cols
            label_col, field_col = col_group * 3, col_group * 3 + 1

            modifier_combo = AutoWidthComboBox(width_mode=ComboWidthMode.POPUP)
            for value, modifier_label in _MODIFIER_CHOICES:
                modifier_combo.addItem(
                    modifier_label if value else tr("无"), value)
            modifier_combo.setFixedWidth(_HOTKEY_MODIFIER_WIDTH)
            key_combo = AutoWidthComboBox(width_mode=ComboWidthMode.POPUP)
            key_combo.addItems(_HOTKEY_CHOICES)
            key_combo.setFixedWidth(_HOTKEY_KEY_WIDTH)
            current = str(getattr(hk, name) or "")
            modifier, _, key_part = current.rpartition("+")
            if not key_part:
                key_part, modifier = modifier, ""
            modifier_index = modifier_combo.findData(modifier)
            modifier_combo.setCurrentIndex(max(0, modifier_index))
            key_index = key_combo.findText(key_part.upper())
            key_combo.setCurrentIndex(key_index if key_index >= 0 else 0)
            self._hotkey_combos[name] = (modifier_combo, key_combo)

            field_box = QWidget()
            field_row = QHBoxLayout(field_box)
            field_row.setContentsMargins(0, 0, 0, 0)
            field_row.setSpacing(4)
            field_row.addWidget(modifier_combo)
            field_row.addWidget(key_combo)
            field_row.addStretch(1)

            tip = ""
            if name == "record":
                tip = tr("该热键只在「脚本编辑」工作台打开期间临时全局注册，"
                         "对话框关闭后立即注销；其余热键在软件运行期间始终生效。")
            elif name == "toggle_window":
                tip = tr("按一次最小化到系统状态栏，再按一次唤回主界面。"
                         "系统托盘图标可能因通知区域设置而不显示，这个热键是窗口"
                         "隐藏后唯一可靠的恢复方式。")
            if tip:
                label_box = QWidget()
                label_row = QHBoxLayout(label_box)
                label_row.setContentsMargins(0, 0, 0, 0)
                label_row.setSpacing(4)
                label_row.addWidget(QLabel(f"{label}:"))
                label_row.addWidget(self._tip_button(tip))
                label_row.addStretch(1)
                grid.addWidget(label_box, grid_row, label_col)
            else:
                grid.addWidget(QLabel(f"{label}:"), grid_row, label_col)
            grid.addWidget(field_box, grid_row, field_col)

        # ── 菜单快捷键 ──
        divider_row = 1 + (len(_HOTKEY_FIELDS) + cols - 1) // cols
        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.HLine)
        divider.setFrameShadow(QFrame.Shadow.Sunken)
        grid.addWidget(divider, divider_row, 0, 1, 9)

        menu_header_row = divider_row + 1
        grid.addWidget(
            _section_title(
                tr("菜单快捷键"),
                tr("仅在窗口内生效，窗口失焦时不抢游戏按键。"),
                top_margin=4,
            ),
            menu_header_row, 0, 1, 9,
        )

        self._menu_shortcut_combos: dict[str, Any] = {}
        overrides = getattr(self._config, "menu_shortcuts", {}) or {}
        for idx, entry in enumerate(CORE_MENU_ITEMS):
            grid_row = menu_header_row + 1 + idx // cols
            col_group = idx % cols
            label_col, field_col = col_group * 3, col_group * 3 + 1

            combo = AutoWidthComboBox(width_mode=ComboWidthMode.POPUP)
            combo.addItem(tr("（不绑定）"), "")
            combo.addItems(_MENU_SHORTCUT_CHOICES)
            combo.setFixedWidth(_MENU_SHORTCUT_WIDTH)
            current_shortcut = resolved(entry.item_id, overrides)
            index = combo.findText(current_shortcut) if current_shortcut else 0
            combo.setCurrentIndex(index if index >= 0 else 0)
            self._menu_shortcut_combos[entry.item_id] = combo

            grid.addWidget(QLabel(f"{tr(entry.group)} · {tr(entry.label)}:"), grid_row, label_col)
            grid.addWidget(combo, grid_row, field_col, Qt.AlignmentFlag.AlignLeft)

        vbox.addLayout(grid)

        vbox.addStretch()
        return tab

    def _collect_hotkeys(self) -> dict | None:
        """收集全局热键，校验「互不重复」与「不与菜单快捷键撞车」。"""
        values = {
            name: self._compose_hotkey(*combos)
            for name, combos in self._hotkey_combos.items()
        }
        if len(set(values.values())) != len(values):
            QMessageBox.warning(self, tr("配置管理"), tr("热键不能重复绑定同一个按键，请检查后重试"))
            return None
        problems = self._menu_shortcut_problems(values)
        if problems:
            QMessageBox.warning(
                self, tr("配置管理"),
                tr("菜单快捷键有冲突，请检查后重试：") + "\n" + "\n".join(problems))
            return None
        return values

    @staticmethod
    def _compose_hotkey(modifier_combo, key_combo) -> str:
        """修饰键 + 主键 → ``F9`` / ``Ctrl+F9``。"""
        key = str(key_combo.currentText() or "")
        modifier = str(modifier_combo.currentData() or "")
        return f"{modifier}+{key}" if modifier else key

    def _collect_menu_shortcuts(self) -> dict[str, str]:
        """只收集非空的覆盖项（默认值不落盘，避免配置里堆满当前默认键位）。"""
        from ..menu_shortcuts import item

        values: dict[str, str] = {}
        for item_id, combo in self._menu_shortcut_combos.items():
            text = str(combo.currentText() or "").strip()
            if text and text != item(item_id).default:
                values[item_id] = text
            elif not text and item(item_id).default:
                # 显式解除绑定也要落盘，否则会被默认值顶回来。
                values[item_id] = ""
        return values

    def _menu_shortcut_problems(self, hotkeys: dict) -> list[str]:
        """菜单快捷键的整表校验：区间、保留组合、来源内重复、跨来源冲突。"""
        from ...core.config.menu_shortcuts import (
            ZONE_CORE_MENU,
            cross_source_conflicts,
            validate_menu_shortcuts,
        )

        collected = self._collect_menu_shortcuts()
        effective = {}
        from ..menu_shortcuts import current_shortcuts

        effective = current_shortcuts(collected)
        problems = validate_menu_shortcuts(effective, owner=ZONE_CORE_MENU)
        label_map = {item_id: item_id for item_id in effective}
        from ..menu_shortcuts import CORE_MENU_ITEMS

        label_map.update(
            {entry.item_id: f"{entry.group} · {entry.label}"
             for entry in CORE_MENU_ITEMS})
        merged = {f"菜单:{label_map[key]}": value
                  for key, value in effective.items()}
        for name, value in hotkeys.items():
            merged[f"全局热键:{_HOTKEY_LABELS.get(name, name)}"] = value
        problems.extend(cross_source_conflicts(merged))
        return problems

    # ─── 通用控件 ──────────────────────────────────────────

    @staticmethod
    def _tip_button(tip: str) -> QToolButton:
        """创建「?」提示按钮，点击后在按钮旁弹出用途说明"""
        btn = QToolButton()
        btn.setText("?")
        btn.setFixedSize(20, 20)
        apply_compact_tool_button_style(btn)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(lambda: QToolTip.showText(QCursor.pos(), tip, btn))
        return btn

    def _spin_with_tip(self, spin, tip: str) -> QHBoxLayout:
        """单输入框 + 提示按钮的行布局"""
        row = QHBoxLayout()
        row.addWidget(spin)
        row.addWidget(self._tip_button(tip))
        row.addStretch()
        return row

    def _build_range_row(self, name: str, lo: float, hi: float, tip: str) -> QHBoxLayout:
        """构建 min~max 二元组输入行（定宽左对齐，行尾附提示按钮）"""
        lo_spin, hi_spin = self._make_range_spins(lo, hi)
        self._range_spins[name] = (lo_spin, hi_spin)
        row = QHBoxLayout()
        row.addWidget(lo_spin)
        row.addWidget(QLabel("~"))
        row.addWidget(hi_spin)
        row.addWidget(self._tip_button(tip))
        row.addStretch()
        return row

    @staticmethod
    def _make_range_spins(lo: float, hi: float) -> tuple[QDoubleSpinBox, QDoubleSpinBox]:
        """创建 min~max 一对输入框：max 下限跟随 min，输入期即阻止 max < min"""
        spins = []
        for value in (lo, hi):
            spin = QDoubleSpinBox()
            spin.setRange(0.0, 60.0)
            spin.setSingleStep(0.1)
            spin.setDecimals(2)
            spin.setValue(value)
            spin.setFixedWidth(_SPIN_WIDTH)
            spins.append(spin)
        lo_spin, hi_spin = spins
        hi_spin.setMinimum(lo_spin.value())
        lo_spin.valueChanged.connect(hi_spin.setMinimum)
        return lo_spin, hi_spin

    def _on_add_custom_row(self):
        """用户点击添加：新行未保存，删除无需确认，并视为变更"""
        entry = self._add_custom_row()
        self._connect_row_dirty(entry)
        self._mark_dirty()

    def _add_custom_row(self, key: str = "", label: str = "",
                        lo: float = 1.0, hi: float = 1.0,
                        saved: bool = False) -> dict:
        """向共享网格追加一行等待参数：key + 名称 + min~max + 删除按钮

        saved: 是否来自已保存的配置（删除时需二次确认）
        """
        key_edit = QLineEdit(key)
        key_edit.setPlaceholderText(tr("如 my_wait"))
        key_edit.setMinimumWidth(100)

        label_edit = QLineEdit(label)
        label_edit.setPlaceholderText(tr("显示名称"))
        label_edit.setMinimumWidth(100)

        lo_spin, hi_spin = self._make_range_spins(lo, hi)

        entry = {"key": key_edit, "label": label_edit, "lo": lo_spin, "hi": hi_spin,
                 "saved": saved}
        del_btn = QPushButton(tr("删除"))
        del_btn.clicked.connect(lambda: self._remove_custom_row(entry))
        apply_button_style(del_btn, variant="danger")

        widgets = [key_edit, label_edit, lo_spin, QLabel("~"), hi_spin, del_btn]
        entry["widgets"] = widgets
        grid_row = self._custom_grid.rowCount()
        for col, widget in enumerate(widgets):
            self._custom_grid.addWidget(widget, grid_row, col)

        self._custom_rows.append(entry)
        return entry

    def _remove_custom_row(self, entry: dict):
        """删除一行等待参数；已保存的行需二次确认"""
        if entry["saved"]:
            key = entry["key"].text().strip() or tr("(未命名)")
            reply = QMessageBox.question(
                self, tr("确认删除"),
                f"确定删除等待参数「{key}」吗？\n"
                f"引用该参数的工作流将在加载时报错。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                return
        self._custom_rows.remove(entry)
        for widget in entry["widgets"]:
            self._custom_grid.removeWidget(widget)
            widget.deleteLater()
        self._mark_dirty()

    # ─── Tab6 网络与隐私 ────────────────────────────────────
    #
    # 与其余 Tab 不同：这里的每个开关点击后**立即生效**，不经"保存"按钮。
    # 公告/更新是给用户的服务，统计是用户给项目的贡献，分开存放；关闭
    # 统计必须同步清空本地缓冲，这类有副作用的操作不适合被"保存"按钮
    # 延后到不确定的时间点（用户可能改完就直接关对话框）。

    # ─── 高级功能（离线激活） ──────────────────────────────

    def _build_license_tab(self) -> QWidget:
        """激活入口：显示本机序列号、填写激活码、查看当前授权。

        激活是即时动作，不走对话框底部的「保存」——那个按钮管的是配置项，
        而激活码要么当场验通过写盘，要么当场告诉你为什么不行。
        """
        from ...core.license import current_serial

        tab = QWidget()
        vbox = QVBoxLayout(tab)

        # ── 当前状态 ──
        self._license_status = QLabel()
        self._license_status.setWordWrap(True)
        vbox.addWidget(self._license_status)
        self._online_license_status = QLabel()
        self._online_license_status.setWordWrap(True)
        vbox.addWidget(self._online_license_status)
        self._member_package_status = QLabel()
        self._member_package_status.setWordWrap(True)
        vbox.addWidget(self._member_package_status)
        self._license_status_timer = QTimer(tab)
        self._license_status_timer.setInterval(1000)
        self._license_status_timer.timeout.connect(self._refresh_sync_status)
        self.finished.connect(self._license_status_timer.stop)
        self._license_status_timer.start()

        # ── 本机序列号 ──
        serial_box = QGroupBox(tr("本机序列号"))
        serial_layout = QVBoxLayout(serial_box)
        serial_row = QHBoxLayout()
        self._serial_edit = QLineEdit()
        self._serial_edit.setReadOnly(True)
        serial = current_serial()
        self._serial_edit.setText(serial or tr("读不到硬件标识（非 Windows 平台）"))
        serial_row.addWidget(self._serial_edit)
        self._copy_serial_btn = QPushButton(tr("复制"))
        self._copy_serial_btn.setEnabled(bool(serial))
        self._copy_serial_btn.clicked.connect(self._on_copy_serial)
        serial_row.addWidget(self._copy_serial_btn)
        serial_layout.addLayout(serial_row)
        serial_caption = QLabel(
            tr("需要绑定本机的激活码时，把这串序列号发给作者。它由主板标识算出，"
               "每次启动现算、不会存盘，也不包含任何可还原的硬件信息。"))
        serial_caption.setWordWrap(True)
        serial_caption.setStyleSheet("color: palette(mid);")
        serial_layout.addWidget(serial_caption)
        vbox.addWidget(serial_box)

        # ── 激活码 ──
        code_box = QGroupBox(tr("激活码"))
        code_layout = QVBoxLayout(code_box)
        self._license_edit = QPlainTextEdit()
        self._license_edit.setPlaceholderText(
            tr("把激活码粘贴到这里，换行和空格会被自动忽略"))
        self._license_edit.setFixedHeight(80)
        code_layout.addWidget(self._license_edit)
        code_row = QHBoxLayout()
        self._activate_btn = QPushButton(tr("激活"))
        self._activate_btn.clicked.connect(self._on_activate_license)
        code_row.addWidget(self._activate_btn)
        self._clear_license_btn = QPushButton(tr("清除激活"))
        self._clear_license_btn.clicked.connect(self._on_clear_license)
        code_row.addWidget(self._clear_license_btn)
        code_row.addStretch()
        code_layout.addLayout(code_row)
        code_caption = QLabel(
            tr("部分激活码不绑定机器，直接粘贴即可，不需要提供序列号。"))
        code_caption.setWordWrap(True)
        code_caption.setStyleSheet("color: palette(mid);")
        code_layout.addWidget(code_caption)
        vbox.addWidget(code_box)

        vbox.addStretch()
        apply_button_style(self._activate_btn)
        apply_button_style(self._copy_serial_btn, variant="neutral")
        apply_button_style(self._clear_license_btn, variant="danger")
        self._refresh_license_status()
        return tab

    def _refresh_license_status(self):
        """刷新授权状态文字"""
        from ...core.license import current_entitlement

        result = current_entitlement()
        self._refresh_online_license_status()
        if hasattr(self, "_member_package_status"):
            self._refresh_member_package_status()
        issued = result.license
        if issued is None:
            self._license_status.setText(
                tr("本地激活：未激活，高级功能不可用。") + f"（{result.reason}）")
            self._license_status.setStyleSheet("color: palette(mid);")
            from ...core.license.store import activation_path, license_path
            self._clear_license_btn.setEnabled(
                (activation_path().exists() or license_path().exists())
                and not getattr(self, "_activation_busy", False))
            return
        bind = tr("已绑定本机") if issued.is_bound or issued.bind == "claim" else tr("免绑定")
        if result.expires_at is not None:
            from datetime import datetime
            expires = datetime.fromtimestamp(result.expires_at).strftime("%Y-%m-%d %H:%M")
        else:
            expires = issued.expires.isoformat() if issued.expires else tr("永久")
        feats = "、".join(sorted(result.features)) or tr("无")
        self._license_status.setText(
            tr("本地激活：已激活") + f"：{issued.code_id} | {bind} | "
            + tr("有效期") + f" {expires}\n" + tr("已开放") + f"：{feats}")
        self._license_status.setStyleSheet(f"color: {current_tokens().success};")
        self._clear_license_btn.setEnabled(not getattr(self, "_activation_busy", False))

    def _refresh_online_license_status(self):
        from ...core.config.protected_remote import member_access_status

        status = member_access_status()
        text = tr("在线会员授权") + "：" + tr(status.reason)
        if self._online_license_status.text() != text:
            self._online_license_status.setText(text)
            tokens = current_tokens()
            color = {
                "allowed": tokens.success,
                "denied": tokens.danger,
            }.get(status.state, "palette(mid)")
            self._online_license_status.setStyleSheet(f"color: {color};")

    def _refresh_sync_status(self):
        if hasattr(self, "_online_license_status"):
            self._refresh_online_license_status()
        if hasattr(self, "_member_package_status"):
            self._refresh_member_package_status()
        if hasattr(self, "_remote_config_status"):
            self._refresh_remote_config_status()

    def _refresh_member_package_status(self):
        from ...core.config.protected_remote import eligible
        from ...core.config.remote import (
            background_running,
            installed_member_version,
            is_enabled,
            pending_versions,
        )
        from ...core.license import current_entitlement

        if not eligible(current_entitlement()):
            self._member_package_status.setVisible(False)
            return
        _pending_public, pending_member = pending_versions()
        tokens = current_tokens()
        if background_running():
            text = tr("会员配置包：正在后台下载，请稍候（下载完成后再重启生效）")
            color = tokens.warning
        elif pending_member:
            text = tr("会员配置包：已下载 v{version}，重启一次即可生效").format(
                version=pending_member)
            color = tokens.success
        elif not is_enabled():
            text = tr("会员配置包：未启用在线配置更新（请在「网络与隐私」中开启「接收在线配置更新」且关闭完全离线模式）")
            color = "palette(mid)"
        else:
            installed_version = installed_member_version()
            if not installed_version:
                self._member_package_status.setVisible(False)
                return
            text = tr("会员配置包：已安装 v{version}").format(version=installed_version)
            color = tokens.success
        self._member_package_status.setVisible(True)
        if self._member_package_status.text() != text:
            self._member_package_status.setText(text)
            self._member_package_status.setStyleSheet(f"color: {color};")

    def _on_copy_serial(self):
        from PyQt6.QtWidgets import QApplication
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._serial_edit.text())
            QToolTip.showText(
                self._copy_serial_btn.mapToGlobal(
                    self._copy_serial_btn.rect().bottomLeft()),
                tr("已复制"), self._copy_serial_btn)

    def _on_activate_license(self):
        code = self._license_edit.toPlainText().strip()
        if not code:
            QMessageBox.information(self, tr("激活"), tr("请先粘贴激活码"))
            return
        from ...core.license import LicenseError, verify_code
        try:
            issued = verify_code(code)
        except LicenseError as error:
            self._license_status.setText(tr("激活失败") + "：" + str(error))
            return
        if issued.bind == "claim" and load_user_config().network.offline:
            self._license_status.setText(tr("一次性码首次激活需要联网，请先关闭完全离线模式。"))
            return
        if getattr(self, "_activation_busy", False):
            return
        self._activation_busy = True
        self._activation_message = ""
        self._activate_btn.setEnabled(False)
        self._clear_license_btn.setEnabled(False)
        self._license_edit.setEnabled(False)
        self._license_status.setText(tr("正在验证激活码；一次性码将联网绑定本机…"))
        self._activation_worker = _ActivationWorker(code, self)
        self._activation_worker.completed.connect(self._activation_completed)
        self._activation_worker.finished.connect(self._activation_finished)
        self._activation_worker.start()

    def done(self, result):
        if getattr(self, "_activation_busy", False):
            self._license_status.setText(tr("正在激活，请等待联网操作完成后关闭。"))
            return
        super().done(result)

    def _activation_finished(self):
        self._activation_busy = False
        self._activate_btn.setEnabled(True)
        self._license_edit.setEnabled(True)
        self._refresh_license_status()
        self._license_status.setText(self._license_status.text() + "\n" + self._activation_message)
        self._activation_worker.deleteLater()

    def _activation_completed(self, result):
        if result.active:
            self._license_edit.clear()
            # 会员包只在启动时的后台同步里下载过一次；不在这里补，用户这次启动只能
            # 拿回公开更新，会员内容要等下一次启动才下载、再下一次启动才安装。
            self.remote_config_sync_requested.emit()
            self._refresh_license_status()
            self._activation_message = tr(
                "激活成功。会员内容会在后台下载（需开启「接收在线配置更新」且不在完全离线模式），"
                "下载完成后重启一次生效；部分功能需要重新定位窗口后生效。")
        else:
            self._activation_message = tr("激活失败") + "：" + result.reason

    def _on_clear_license(self):
        from ...core.license import clear_code, refresh_entitlement

        confirm = QMessageBox.question(
            self, tr("清除激活"),
            tr("清除后本地高级功能将不可用。可以再次填入激活码，重新检查本地与在线授权状态。"))
        if confirm != QMessageBox.StandardButton.Yes:
            return
        clear_code()
        refresh_entitlement()
        self._refresh_license_status()

    def _build_privacy_tab(self) -> QWidget:
        tab = QWidget()
        vbox = QVBoxLayout(tab)

        network = load_user_config().network

        self._offline_check = QCheckBox(tr("完全离线模式（暂停全部联网功能）"))
        self._offline_check.setChecked(network.offline)
        self._offline_check.toggled.connect(self._on_offline_toggled)
        vbox.addWidget(self._offline_check)

        self._offline_hint = QLabel()
        self._offline_hint.setWordWrap(True)
        self._offline_hint.setContentsMargins(24, 0, 0, 4)
        vbox.addWidget(self._offline_hint)

        sub_box = QVBoxLayout()
        sub_box.setContentsMargins(24, 0, 0, 0)

        self._announcement_check = QCheckBox(tr("启动时检查公告"))
        self._announcement_check.setChecked(network.announcement)
        self._announcement_check.toggled.connect(
            lambda v: self._on_net_feature_toggled("announcement", v))
        sub_box.addWidget(self._announcement_check)

        self._update_check = QCheckBox(tr("启动时检查新版本"))
        self._update_check.setChecked(network.update)
        self._update_check.toggled.connect(
            lambda v: self._on_net_feature_toggled("update", v))
        sub_box.addWidget(self._update_check)

        self._remote_config_check = QCheckBox(tr("接收在线配置更新"))
        self._remote_config_check.setChecked(network.remote_config)
        self._remote_config_check.toggled.connect(
            lambda v: self._on_net_feature_toggled("remote_config", v))
        sub_box.addWidget(self._remote_config_check)

        remote_caption = QLabel(
            tr("接收与当前应用版本匹配的官方配置和任务更新，校验通过后下次启动生效。"
               "你的本地配置始终优先；正在执行的任务继续使用本进程已经加载的配置。"
               "关闭此选项或进入离线模式后，下次启动会恢复预置并撤下会员内容，不影响本地数据。"))
        remote_caption.setWordWrap(True)
        remote_caption.setStyleSheet("color: palette(mid);")
        sub_box.addWidget(remote_caption)

        self._remote_config_status = QLabel()
        self._remote_config_status.setStyleSheet("color: palette(mid);")
        sub_box.addWidget(self._remote_config_status)

        self._telemetry_check = QCheckBox(tr("参与匿名数据收集，帮助改进内置规则"))
        self._telemetry_check.setChecked(network.telemetry)
        self._telemetry_check.toggled.connect(self._on_telemetry_toggled)
        sub_box.addWidget(self._telemetry_check)

        caption = QLabel(self._telemetry_caption())
        caption.setWordWrap(True)
        caption.setStyleSheet("color: palette(mid);")
        sub_box.addWidget(caption)

        id_row = QHBoxLayout()
        self._telemetry_id_label = QLabel()
        self._telemetry_id_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        id_row.addWidget(self._telemetry_id_label)
        id_row.addStretch()
        self._telemetry_reset_button = QPushButton(tr("重置标识"))
        self._telemetry_reset_button.clicked.connect(
            self._on_reset_telemetry_id)
        id_row.addWidget(self._telemetry_reset_button)
        btn_view = QPushButton(tr("查看待上报数据"))
        btn_view.clicked.connect(self._on_view_pending_telemetry)
        id_row.addWidget(btn_view)
        btn_more = QPushButton(tr("了解详情"))
        btn_more.clicked.connect(self._on_learn_more_telemetry)
        id_row.addWidget(btn_more)
        apply_button_style(
            self._telemetry_reset_button, btn_view, btn_more,
            variant="neutral")
        sub_box.addLayout(id_row)

        vbox.addLayout(sub_box)
        vbox.addStretch()

        # 离线模式只覆盖三个联网偏好的“当前生效状态”，不改写其保存值。
        # 标识重置和待上报数据查看都是纯本地操作，离线时仍应可用。
        self._network_feature_checks = [
            self._announcement_check, self._update_check,
            self._remote_config_check, self._telemetry_check]
        self._refresh_remote_config_status()
        self._refresh_privacy_tab_state()
        return tab

    @staticmethod
    def _telemetry_caption() -> str:
        """收集说明由插件经 ``AppHooks.telemetry_disclosures`` 提供。

        通用设置页不该替插件描述它收集什么——原先写死的"改进内置调律规则、
        不含装备名称或完整词条组合"是燕云的说法，换个插件就是错的。同意框
        （ui/notices/telemetry_consent_dialog.py）读的是同一份声明，两处
        描述天然一致，不会各说各的。
        """
        from ...runtime.plugins import get_registry

        parts = [
            f"{item.purpose}；{tr('不收集')}：{'、'.join(item.excluded)}"
            if item.excluded else item.purpose
            for item in get_registry().get("telemetry_disclosures", ())
        ]
        history_notices = [
            tr("开启后会补传最近 {days} 天内尚未上报的相关历史数据；关闭期间的记录仍保存在本地。").format(
                days=vars(item).get("historical_upload_days"))
            for item in get_registry().get("telemetry_disclosures", ())
            if vars(item).get("historical_upload_days")
        ]
        if not parts:
            return tr("仅上报匿名的运行环境信息，不含任何游戏内数据。")
        return (tr("不公开发布原始数据。") + " " + " ".join(parts)
                + ((" " + " ".join(history_notices)) if history_notices else ""))

    def _refresh_remote_config_status(self):
        """展示已经安装的公开修订与待安装候选。

        下载在后台进行，装好的内容下次启动才生效；这里必须把两件事分开写，
        否则用户下完就以为已经生效。
        """
        from ...core.config.remote import (
            background_running,
            get_config_version,
            get_last_synced_at,
            pending_versions,
        )
        pending_public, pending_member = pending_versions()
        pending_text = ""
        if pending_public or pending_member:
            parts = []
            if pending_public:
                parts.append(f"r{pending_public}")
            if pending_member:
                parts.append(tr("会员包 v{version}").format(version=pending_member))
            pending_text = "　" + tr("已下载待安装：{parts}（下次启动生效）").format(
                parts="、".join(parts))
        if background_running():
            pending_text += "　" + tr("正在后台检查并下载更新…")
        version = get_config_version()
        if not version:
            text = tr("公开配置：预置 r0") + pending_text
        else:
            synced = (get_last_synced_at() or "")[:10]
            text = tr("公开配置修订 r{version}（{date} 同步）").format(
                version=version, date=synced or tr("未知日期")) + pending_text
        if self._remote_config_status.text() != text:
            self._remote_config_status.setText(text)

    def _on_offline_toggled(self, checked: bool):
        from ...core.config.remote import is_enabled
        from ...core.telemetry.settings import set_network_feature
        set_network_feature("offline", checked)
        self._refresh_privacy_tab_state()
        if not checked and is_enabled():
            # 从完全离线切回联网时，若在线配置原本就是开启状态，同样立即补一轮下载。
            self.remote_config_sync_requested.emit()
        self._refresh_sync_status()

    def _on_net_feature_toggled(self, feature: str, checked: bool):
        from ...core.telemetry.settings import set_network_feature
        set_network_feature(feature, checked)
        if feature == "remote_config":
            if checked:
                # 开关刚打开时本次启动没有轮到下载；补一轮，否则要再等一次重启才拿得到。
                self.remote_config_sync_requested.emit()
            self._refresh_sync_status()

    def _on_telemetry_toggled(self, checked: bool):
        from ...core.telemetry.settings import set_telemetry_enabled
        set_telemetry_enabled(checked)
        self._refresh_privacy_tab_state()
        if checked:
            starter = getattr(self.parent(), "_start_telemetry_report_on_startup", None)
            if callable(starter):
                starter()

    def _on_reset_telemetry_id(self):
        reply = QMessageBox.question(
            self, tr("重置匿名标识"),
            tr("重置后服务端会把你当成一个新用户，之前的记录无法再与"
               "新标识关联。确定重置吗？"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return
        from ...core.telemetry.identity import reset_identity
        identity = reset_identity()
        # 直接使用本次重置的返回值，避免页面继续展示重置前的标识。
        self._show_telemetry_identity(identity.install_id)

    def _on_view_pending_telemetry(self):
        from ...core.telemetry.paths import spool_dir
        d = spool_dir()
        d.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(d)))

    @staticmethod
    def _on_learn_more_telemetry():
        QDesktopServices.openUrl(QUrl(
            "https://github.com/wanda1416/lvjiang/blob/master/PRIVACY.md"))

    def _refresh_privacy_tab_state(self):
        """展示实际生效状态，同时保留离线前的联网功能偏好。"""
        from ...core.telemetry.identity import get_identity

        offline = self._offline_check.isChecked()
        network = load_user_config().network
        self._telemetry_reset_button.setEnabled(network.telemetry)
        # 顺序必须与 _network_feature_checks 一一对应（zip strict=True 会
        # 在漏加时直接报错，而不是静默错位）
        saved_values = (
            network.announcement,
            network.update,
            network.remote_config,
            network.telemetry,
        )
        for checkbox, saved in zip(
            self._network_feature_checks, saved_values, strict=True,
        ):
            checkbox.blockSignals(True)
            checkbox.setChecked(bool(saved) and not offline)
            checkbox.setEnabled(not offline)
            checkbox.blockSignals(False)

        if offline:
            self._offline_hint.setText(tr(
                "已暂停公告检查、版本检查、在线配置更新和匿名数据上报；"
                "关闭离线模式后，将恢复之前的选择。"))
            self._offline_hint.setStyleSheet(f"color: {current_tokens().warning};")
        else:
            self._offline_hint.setText(tr(
                "可在下方分别控制公告、版本更新、在线配置和匿名数据上报。"))
            self._offline_hint.setStyleSheet("color: palette(mid);")

        if network.telemetry:
            identity = get_identity()
            self._show_telemetry_identity(identity.install_id)
        else:
            self._telemetry_id_label.setText(tr("当前标识：未生成（未开启）"))

    def _show_telemetry_identity(self, install_id: str) -> None:
        """完整展示匿名标识，便于用户核对和复制。"""
        self._telemetry_id_label.setText(tr_label('当前标识') + install_id)

    # ─── 保存 ──────────────────────────────────────────────

    def _collect_custom(self) -> dict | None:
        """收集等待参数，校验失败弹窗提示并返回 None"""
        custom: dict[str, dict] = {}
        for entry in self._custom_rows:
            key = entry["key"].text().strip()
            if not key:
                continue  # 空行忽略
            if not key.isidentifier():
                QMessageBox.warning(self, tr("配置管理"),
                                    f"参数 key「{key}」无效：只能由字母/数字/下划线组成且不以数字开头")
                return None
            if key in _RESERVED_KEYS:
                QMessageBox.warning(self, tr("配置管理"), f"参数 key「{key}」与引擎参数冲突")
                return None
            if key in custom:
                QMessageBox.warning(self, tr("配置管理"), f"参数 key「{key}」重复")
                return None
            lo, hi = entry["lo"].value(), entry["hi"].value()
            if hi < lo:
                hi = lo
            custom[key] = {
                "label": entry["label"].text().strip(),
                "range": [round(lo, 2), round(hi, 2)],
            }
        return custom

    def _collect_envs(self) -> list[dict] | None:
        """收集环境配置，返回 [{key, name}, ...]；key 撞保留名时提示并返回 None"""
        envs = []
        seen_keys = set()
        for entry in self._env_rows:
            key = entry["key"].text().strip()
            if not key:
                continue
            try:
                ensure_name_not_reserved(key, kind=tr("环境"))
            except ValueError as exc:
                QMessageBox.warning(self, tr("目标环境"), str(exc))
                return None
            if key in seen_keys:
                continue
            seen_keys.add(key)
            envs.append({
                "key": key,
                "name": entry["name"].text().strip() or key,
            })
        return envs

    def _collect_android_apps(self) -> dict | None:
        """收集并校验应用及其 Android/Windows 双端绑定。"""
        import re

        package_re = re.compile(r"^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+$")
        activity_re = re.compile(r"^[A-Za-z0-9_.$/]+$")
        apps = {}
        for entry in self._android_app_rows:
            name = entry["name"].text().strip()
            package = entry["package"].text().strip()
            activity = entry["activity"].text().strip()
            executable = entry["executable"].text().strip()
            window_title = entry["window_title"].text().strip()
            if not name and not package and not activity and not executable and not window_title:
                continue
            if not name:
                QMessageBox.warning(self, tr("应用注册"), tr("应用名不能为空"))
                return None
            if name in apps:
                QMessageBox.warning(
                    self, tr("应用注册"), tr("应用名重复: {name}").format(name=name))
                return None
            if package and not package_re.fullmatch(package):
                QMessageBox.warning(
                    self, tr("应用注册"),
                    tr("应用「{name}」的包名格式无效: {package}").format(
                        name=name, package=package))
                return None
            if activity and not activity_re.fullmatch(activity):
                QMessageBox.warning(
                    self, tr("应用注册"),
                    tr("应用「{name}」的 Activity 格式无效: {activity}").format(
                        name=name, activity=activity))
                return None
            if not package and not executable and not window_title:
                QMessageBox.warning(
                    self, tr("应用注册"),
                    tr("应用「{name}」至少需要一个 Android 或 Windows 绑定").format(
                        name=name))
                return None
            apps[name] = {
                "android": {
                    "package": package,
                    "activity": activity,
                    "orientation": entry["orientation"].currentData(),
                },
                "windows": {
                    "executable": executable,
                    "window_title": window_title,
                },
            }
        return apps

    def _on_save(self) -> bool:
        from ...core.input.gesture_cancel import normalize_retry_interval

        delay_params = self._collect_custom()
        if delay_params is None:
            return False
        gesture_interval = normalize_retry_interval(
            self._gesture_retry_interval.text(), set(delay_params))
        if gesture_interval is None and self._gesture_retry_cb.isChecked():
            QMessageBox.warning(
                self, tr("Android 连接设置"),
                tr("打断重试间隔请填写等待参数名（如 step_interval）或秒数"))
            return False
        if gesture_interval is None:
            gesture_interval = self._gesture_retry_interval.text().strip() or "step_interval"
        hotkeys = self._collect_hotkeys()
        if hotkeys is None:
            return False
        plan_error = self._validate_plans()
        if plan_error:
            QMessageBox.warning(self, tr("方案设置"), plan_error)
            return False
        android_apps = self._collect_android_apps()
        if android_apps is None:
            return False
        # 在所有写盘动作之前收敛：环境 key 撞保留名时不能留下半套已保存的配置
        envs = self._collect_envs()
        if envs is None:
            return False
        settings = {
            "android_recovery": {
                "allow_adb_fallback": self._adb_fallback_cb.isChecked(),
                "auto_start_shizuku": self._auto_start_shizuku_cb.isChecked(),
                "gesture_cancel_retry": self._gesture_retry_cb.isChecked(),
                "gesture_cancel_attempts": self._gesture_retry_count.value(),
                "gesture_cancel_interval": gesture_interval,
                **{name: spin.value() for name, spin in self._recovery_spins.items()},
            },
            "android_capture_method": (
                "scrcpy" if self._capture_stream_radio.isChecked() else "screencap"),
            "android_input_method": (
                "device_gesture" if self._android_input_agent_radio.isChecked() else "adb"),
            "desktop_background_input": self._input_bg_radio.isChecked(),
            "desktop_background_capture": self._desktop_capture_bg_radio.isChecked(),
            "desktop_window_title": self._title_edit.text().strip(),
            "hotkeys": hotkeys,
            "menu_shortcuts": self._collect_menu_shortcuts(),
            "font_sizes": {
                "user_overview": self._overview_font_spin.value(),
                "user_info": self._user_info_font_spin.value(),
            },
        }
        # 保存语言设置（需重启生效）
        lang = self._lang_combo.currentData()
        if lang:
            settings["language"] = lang
        save_settings(settings)
        input_sim: dict = {}
        for name, *_ in _RANGE_FIELDS:
            lo_spin, hi_spin = self._range_spins[name]
            lo, hi = lo_spin.value(), hi_spin.value()
            if hi < lo:
                hi = lo
            input_sim[name] = [round(lo, 2), round(hi, 2)]
        input_sim["click_random_offset"] = self._offset_spin.value()
        input_sim["region_jitter_ratio"] = round(self._jitter_spin.value(), 2)
        input_sim["clamp_out_of_bounds"] = self._clamp_oob_cb.isChecked()
        save_app_config(input_sim, delay_params, envs, android_apps)
        from ...core.config.plans import save_plans
        save_plans(self._collect_plans())
        self.plans_saved.emit()
        self.hotkeys_saved.emit(hotkeys)
        self.menu_shortcuts_saved.emit(settings["menu_shortcuts"])
        self.font_sizes_saved.emit(settings["font_sizes"])
        self.android_apps_saved.emit(android_apps)
        # 保存后不关闭：置灰保存按钮，当前各行均视为已保存，可继续修改
        for entry in self._custom_rows:
            entry["saved"] = bool(entry["key"].text().strip())
        for entry in self._env_rows:
            entry["saved"] = bool(entry["key"].text().strip())
        for entry in self._android_app_rows:
            entry["saved"] = bool(entry["name"].text().strip())
        previous_saved_lang = self._config.language
        target_lang = settings["language"]
        self._config.language = target_lang
        self._form_dirty = False
        self._remember_gesture_edit_state()
        self._dirty = False
        self._save_btn.setEnabled(False)
        self._update_restart_hint()

        from ...i18n import current_language

        if target_lang and target_lang != previous_saved_lang and target_lang != current_language():
            self._prompt_language_restart()
        return True

    def _prompt_language_restart(self) -> None:
        """语言保存成功后立即询问是否原地重启；明确说明选择不重启也不会撤销已保存修改。"""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(tr("重启以应用新语言"))
        box.setText(
            tr(
                "界面语言修改已保存，需重启律匠后生效。\n\n"
                "是否立即重启？选择「稍后重启」不会撤销已保存的修改，下次启动程序时自动生效。"
            )
        )
        restart_btn = box.addButton(tr("立即重启"), QMessageBox.ButtonRole.AcceptRole)
        later_btn = box.addButton(tr("稍后重启"), QMessageBox.ButtonRole.RejectRole)
        apply_button_style(restart_btn, variant="action")
        apply_button_style(later_btn, variant="neutral")
        box.setDefaultButton(restart_btn)
        box.exec()
        if box.clickedButton() is restart_btn:
            self.restart_requested.emit()
            self._bypass_close_guard = True
            self.accept()
