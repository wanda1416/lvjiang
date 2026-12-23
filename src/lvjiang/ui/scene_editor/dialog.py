"""编辑器对话框 - 场景编辑器主框架、Tab/画布管理"""

from math import gcd

from loguru import logger
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QKeySequence
from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStatusBar,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from lvjiang.ui.widgets.combo_box import AutoWidthComboBox

from ...core.layout.manager import (
    LayoutConfigManager,
    expand_one_reference,
    get_active_screenshot_index,
    list_scene_screenshots,
    load_scene_screenshot,
    migrate_layout_item,
    refresh_scene_references,
    save_scene_screenshot,
    set_active_screenshot_index,
)
from ...core.layout.models import Layout
from ...core.scene.registry import (
    get_registry,
    get_scene_name,
    get_subscene_ref_defs,
    is_subscene,
)
from ...i18n import tr, tr_label
from ..reference.combo_sizing import set_combo_minimum_character_capacity
from ..widgets.button_styles import apply_button_style
from ..widgets.dialog_guards import EscapeCloseConfirmationMixin
from ..widgets.image_io import (
    default_image_import_dir,
    extract_image_paths_from_urls,
    image_file_filter,
    load_bgr_from_clipboard,
    load_bgr_from_file,
    remember_image_import_dir,
)
from ..widgets.theme import get_theme_manager
from .layout_ops import LayoutOpsMixin
from .recognition_ops import RecognitionOpsMixin
from .scene_ops import SceneOpsMixin
from .scene_tab import SceneTab
from .script_ops import ScriptOpsMixin, _InsertEntityButton
from .tab_add_bar import InlineAddTabWidget
from .task_package_ops import TaskPackageOpsMixin, bind_package_scope

_REFERENCE_GROUP_COMBO_CHARACTER_CAPACITY = 8


class _LazyReferenceGroupCombo(AutoWidthComboBox):
    """参考图库较大，只有用户展开筛选框时才读取分组。"""

    def __init__(self, loader):
        super().__init__()
        self._loader = loader
        self._loaded = False

    def ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        self._loader()

    def showPopup(self) -> None:  # type: ignore[override]
        self.ensure_loaded()
        super().showPopup()


class SceneEditorDialog(
    EscapeCloseConfirmationMixin,
    LayoutOpsMixin,
    SceneOpsMixin,
    RecognitionOpsMixin,
    ScriptOpsMixin,
    TaskPackageOpsMixin,
    QDialog,
):
    """场景编辑器对话框 - 布局→场景 层级结构"""

    def __init__(
        self,
        layout_manager=None,
        refresh_callback=None,
        parent=None,
        *,
        initial_layout_key: str = "",
    ):
        super().__init__(parent)
        # Windows 会在复杂控件树构造期间提前绘制尚未完成布局的原生窗口。
        # 首帧准备好之前禁止重绘，避免用户看到小窗口反复闪烁。
        self.setUpdatesEnabled(False)
        self._initial_show_pending = True
        self.setWindowTitle(tr("场景管理"))
        self.setMinimumSize(900, 700)
        self.resize(1200, 800)
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
        )
        self.setSizeGripEnabled(True)
        self.setAcceptDrops(True)

        self._manager = layout_manager if layout_manager is not None else LayoutConfigManager()
        self._refresh_callback = refresh_callback
        self._tabs: dict[str, SceneTab] = {}          # scene_key -> SceneTab
        self._group_tabs: dict[str, QTabWidget] = {}  # group_key -> QTabWidget
        self._current_layout: Layout | None = None
        self._dirty_scenes: set[str] = set()  # 当前布局中已变更的场景 key 集合
        self._data_dirty_scenes: set[str] = set()  # 真正改过布局数据的场景
        # 截图懒加载：(layout_name, scene_key, view, screenshot_index) -> ndarray|None 缓存；
        # _loaded_scenes 记录当前布局下已上屏底图的场景，布局切换时重置
        self._img_cache: dict[tuple[str, str, str, int], object] = {}
        self._loaded_scenes: set[str] = set()
        self._scene_layout_paths: dict[str, str] = {}
        self._applying_layout = False
        self._click_rect_mode = False
        # 关闭闸门：None=本次关闭还没判定，flowed=确认通过，blocked=用户取消
        self._close_gate: str | None = None
        self._focus_watch_app = None
        self._script_worker = None
        self._script_stop_requested = False
        self._init_task_package_state()

        self._setup_ui()
        get_theme_manager().theme_changed.connect(self._update_info_label)
        self._auto_load_script()
        self._auto_load_active(initial_layout_key)
        self._restore_window_size()

    def showEvent(self, event):  # type: ignore[override]
        super().showEvent(event)
        if self._initial_show_pending:
            self._initial_show_pending = False
            QTimer.singleShot(0, self._enable_initial_updates)

    def _enable_initial_updates(self) -> None:
        self.setUpdatesEnabled(True)
        self.update()

    def _restore_window_size(self):
        """从 interface.json 恢复窗口位置 + 大小 + 分割器尺寸"""
        from ...core.config import load_ui_page_state
        se = load_ui_page_state("scene_editor")
        if not isinstance(se, dict):
            logger.debug("场景编辑器恢复：scene_editor 子节点非 dict")
            return
        logger.debug(f"场景编辑器恢复：scene_editor = {se}")
        # 窗口位置
        pos = se.get("pos")
        if isinstance(pos, list) and len(pos) == 2:
            logger.debug(f"场景编辑器恢复位置：{pos}")
            self.move(int(pos[0]), int(pos[1]))
        # 窗口大小
        size = se.get("size")
        if isinstance(size, list) and len(size) == 2:
            logger.debug(f"场景编辑器恢复大小：{size}")
            self.resize(int(size[0]), int(size[1]))
        # 垂直分割器（上 Tab + 下面板）
        vs = se.get("vsplit")
        if isinstance(vs, list) and len(vs) == 2 and all(s > 0 for s in vs):
            logger.debug(f"场景编辑器恢复垂直分割器：{vs}")
            self._splitter.setSizes([int(s) for s in vs])
        # 水平分割器（左 OCR + 右脚本）
        hs = se.get("hsplit")
        if isinstance(hs, list) and len(hs) == 2 and all(s > 0 for s in hs):
            logger.debug(f"场景编辑器恢复水平分割器：{hs}")
            self._bottom_splitter.setSizes([int(s) for s in hs])
        # Tab 内部分割器（画布 vs 右侧列表）—— 延迟到 Tab 创建后应用
        self._pending_tab_split = se.get("tab_split")
        logger.debug(f"场景编辑器恢复 Tab 分割器（延迟）：{self._pending_tab_split}")

    def _save_window_size(self):
        """保存窗口位置 + 大小 + 分割器尺寸到 interface.json（写入 ui_state.scene_editor）"""
        se = {
            "pos": [self.x(), self.y()],
            "size": [self.width(), self.height()],
            "vsplit": self._splitter.sizes(),
            "hsplit": self._bottom_splitter.sizes(),
        }
        # Tab 内部分割器（取第一个可用 Tab）
        for tab in self._tabs.values():
            se["tab_split"] = tab._splitter.sizes()
            break
        logger.debug(f"场景编辑器保存：scene_editor = {se}")
        try:
            from ...core.config import update_ui_page_state
            update_ui_page_state("scene_editor", se)
        except Exception as e:
            logger.warning(f"保存场景编辑器窗口大小失败: {e}")

    def closeEvent(self, event):
        # 可见对话框的 super().closeEvent 会同步调用 reject()，确认逻辑在那里；
        # 但 QDialog 对 closeEvent 总是 accept()，不能用 event.isAccepted() 判断
        # 用户是否取消，否则取消关闭也会释放任务场景作用域。
        self._close_gate = None
        super().closeEvent(event)
        if self._close_gate == "blocked":
            event.ignore()
            return
        if self._close_gate is None:
            # 从未显示过的对话框直接 close() 不会走 reject()，这里补同一道确认。
            if not self._confirm_script_stopped_before_close():
                event.ignore()
                return
            if not self._confirm_discard_changes(tr("关闭场景编辑器")):
                event.ignore()
                return
        self._exit_task_package_mode(restore_ui=False)
        self._save_window_size()
        main_win = self._owner_main_window()
        if main_win is not None:
            unregister = getattr(main_win, "unregister_auxiliary_activity_probe", None)
            if callable(unregister):
                unregister(self)
        # 显式断开应用级信号：它活得比本对话框久，留着就是在已销毁的控件上回调
        app = getattr(self, "_focus_watch_app", None)
        if app is not None:
            try:
                app.focusChanged.disconnect(self._refresh_insert_entity_button)
            except TypeError:
                pass  # 已经断开（重复 close 等）
            self._focus_watch_app = None

    def _refresh_insert_entity_button(self, *_args) -> None:
        """焦点变化后重算「插入当前实体」的可用性"""
        self._scene_key_btn.refresh_enabled()

    def _selected_entity_key(self) -> str:
        """当前场景 Tab 右侧选中实体的 key；没有则空串"""
        tab = self._current_scene_tab()
        if tab is None:
            return ""
        return tab.selected_entity_key()

    # ─── UI 构建 ───────────────────────────────────────────

    def _setup_ui(self):
        layout = QVBoxLayout(self)

        # ─── 顶部布局栏 ───
        top_bar = QHBoxLayout()

        top_bar.addWidget(QLabel(tr("当前布局")))
        self._layout_combo = AutoWidthComboBox()
        self._layout_combo.setMinimumWidth(140)
        self._layout_combo.currentIndexChanged.connect(self._on_combo_changed)
        top_bar.addWidget(self._layout_combo)

        # 按作用对象分三组，组间留空隙：先是对「布局这个对象」的增删改，
        # 再是对「当前改动」的存弃，最后才是画面与场景的编辑动作。
        # 原先保存/放弃夹在下拉和新建之间，读起来像是在保存下拉框选的东西。
        self._btn_edit = QPushButton(tr("编辑"))
        self._btn_edit.setToolTip(tr("编辑当前布局的名称、描述与画布尺寸要求"))
        self._btn_edit.clicked.connect(self._on_edit_layout_info)
        top_bar.addWidget(self._btn_edit)

        self._btn_reload_scenes = QPushButton(tr("刷新"))
        self._btn_reload_scenes.setToolTip(
            tr("清除场景和布局定义缓存，从磁盘重新加载；请先保存或放弃未保存的改动"))
        self._btn_reload_scenes.clicked.connect(self._on_reload_scenes)
        top_bar.addWidget(self._btn_reload_scenes)

        self._btn_new = QPushButton(tr("新建"))
        self._btn_new.clicked.connect(self._on_new_layout)
        top_bar.addWidget(self._btn_new)

        self._btn_save_as = QPushButton(tr("另存为"))
        self._btn_save_as.clicked.connect(self._on_save_as_layout)
        top_bar.addWidget(self._btn_save_as)

        self._btn_delete = QPushButton(tr("删除"))
        self._btn_delete.clicked.connect(self._on_delete_layout)
        top_bar.addWidget(self._btn_delete)

        top_bar.addSpacing(20)

        self._btn_save = QPushButton(tr("保存"))
        self._btn_save.clicked.connect(self._on_save_layout)
        top_bar.addWidget(self._btn_save)

        self._btn_discard = QPushButton(tr("放弃改动"))
        self._btn_discard.clicked.connect(self._on_discard_layout_changes)
        self._btn_discard.setEnabled(False)
        self._btn_discard.setToolTip(tr("恢复当前布局最近一次保存的状态"))
        top_bar.addWidget(self._btn_discard)

        top_bar.addSpacing(20)

        # ── 分裂按钮：刷新截图 | ▾ ──
        _split_widget = QWidget()
        _split_lay = QHBoxLayout(_split_widget)
        _split_lay.setContentsMargins(0, 0, 0, 0)
        _split_lay.setSpacing(0)
        self._btn_refresh = QPushButton(tr("刷新截图"))
        self._btn_refresh.setToolTip(tr("截取新图并覆盖当前活动截图"))
        self._btn_refresh.clicked.connect(self._on_refresh_image)
        _split_lay.addWidget(self._btn_refresh)
        _sep = QFrame()
        _sep.setFrameShape(QFrame.Shape.VLine)
        _sep.setStyleSheet("color: palette(mid);")
        _split_lay.addWidget(_sep)
        self._btn_add_screenshot = QPushButton("▾")
        self._btn_add_screenshot.setFixedWidth(28)
        self._btn_add_screenshot.setToolTip(
            tr("更多截图方式：追加通道截图、导入本地图片或从剪贴板粘贴")
        )
        self._screenshot_menu = self._build_screenshot_menu()
        self._btn_add_screenshot.clicked.connect(self._show_screenshot_menu)
        _split_lay.addWidget(self._btn_add_screenshot)
        top_bar.addWidget(_split_widget)

        top_bar.addSpacing(20)

        self._btn_canvas_mode = QPushButton(tr("编辑画布"))
        self._btn_canvas_mode.setCheckable(True)
        self._btn_canvas_mode.clicked.connect(self._on_toggle_canvas_mode)
        self._btn_canvas_mode.setToolTip(tr("切换画布编辑模式，调整画布范围以排除窗口边框"))
        top_bar.addWidget(self._btn_canvas_mode)

        apply_button_style(
            self._btn_save,
            self._btn_new,
            self._btn_save_as,
        )
        apply_button_style(
            self._btn_edit,
            self._btn_reload_scenes,
            self._btn_discard,
            self._btn_refresh,
            self._btn_add_screenshot,
            self._btn_canvas_mode,
            variant="neutral",
        )
        apply_button_style(self._btn_delete, variant="danger")

        top_bar.addStretch()

        self._dirty_label = QLabel(tr("● 有改动"))
        self._dirty_label.setStyleSheet("color: #2ecc71; font-weight: bold;")
        self._dirty_label.setVisible(False)
        top_bar.addWidget(self._dirty_label)

        self._btn_task_package = QPushButton(tr("加载任务场景"))
        self._btn_task_package.setToolTip(tr("加载独立任务包的场景与布局进行查看和调试"))
        self._btn_task_package.clicked.connect(self._on_toggle_task_package)
        apply_button_style(self._btn_task_package, variant="neutral")
        top_bar.addWidget(self._btn_task_package)

        layout.addLayout(top_bar)

        # ─── 第二行：继承标识 + 尺寸信息栏 ───
        second_line = QHBoxLayout()

        # 继承标识（别名布局时显示）
        self._inherit_label = QLabel()
        self._inherit_label.setStyleSheet("color: palette(mid); font-size: 11px;")
        self._inherit_label.hide()
        second_line.addWidget(self._inherit_label)

        # 尺寸信息栏（当前 TAB 截图 / 画布尺寸与横纵比）
        self._info_label = QLabel()
        self._info_label.setTextFormat(Qt.TextFormat.RichText)
        self._info_label.setStyleSheet("font-size: 12px; padding: 2px 2px 4px 2px;")
        self._set_empty_info_label()
        second_line.addWidget(self._info_label)
        second_line.addStretch()

        layout.addLayout(second_line)

        # ─── 主分割器：分组 Tab + OCR 结果区 ───
        self._splitter = QSplitter(Qt.Orientation.Vertical)

        # 一级 Tab：分组 Tab
        self._group_tab_widget = InlineAddTabWidget(
            tr("新建场景分组"), self._on_new_group)
        self._group_tab_widget.setMovable(True)
        self._group_tab_widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._group_tab_widget.customContextMenuRequested.connect(self._on_group_tab_context_menu)
        self._group_tab_widget.tabBar().tabMoved.connect(self._on_group_tab_moved)
        self._group_tab_widget.currentChanged.connect(self._on_group_tab_changed)
        self._splitter.addWidget(self._group_tab_widget)
        self._rebuild_group_tabs()

        # 底部面板：左侧 OCR 结果区 + 右侧脚本测试器
        self._bottom_splitter = QSplitter(Qt.Orientation.Horizontal)

        # ── 左侧：OCR 结果区 ──
        ocr_panel = QWidget()
        ocr_layout = QVBoxLayout(ocr_panel)
        ocr_layout.setContentsMargins(0, 0, 0, 0)

        btn_row = QHBoxLayout()
        self._btn_recognize = QPushButton(tr("识别全部字段"))
        self._btn_recognize.clicked.connect(self._on_recognize)
        btn_row.addWidget(self._btn_recognize)
        self._combo_ocr_group = AutoWidthComboBox()
        # 「默认规则（全局）」不是「不清洗」：normalization.default 那层对所有 OCR
        # 无条件生效，这里只决定要不要再叠一个业务组。叫法与「工具 → 图像识别」统一
        self._combo_ocr_group.addItem(tr("默认规则（全局）"), None)
        from ...core.ocr.cleaner import OCRCleaner
        for key, config in OCRCleaner().get_groups().items():
            self._combo_ocr_group.addItem(str(config.get("label") or key), key)
        self._combo_ocr_group.setToolTip(tr("OCR 清洗组"))
        self._combo_ocr_group.setMinimumWidth(180)
        self._combo_ocr_group.setMaximumWidth(260)
        btn_row.addWidget(self._combo_ocr_group)
        self._btn_recognize_ref = QPushButton(tr("识别参考图"))
        self._btn_recognize_ref.clicked.connect(self._on_recognize_references)
        btn_row.addWidget(self._btn_recognize_ref)
        apply_button_style(self._btn_recognize, self._btn_recognize_ref)
        # 参考图分组筛选下拉
        self._combo_ref_group = _LazyReferenceGroupCombo(
            self._refresh_ref_group_combo)
        self._combo_ref_group.addItem(tr("全部"), None)
        self._combo_ref_group.setToolTip(tr("限定参考图识别的分组范围"))
        set_combo_minimum_character_capacity(
            self._combo_ref_group,
            _REFERENCE_GROUP_COMBO_CHARACTER_CAPACITY,
        )
        self._combo_ref_group.setMaximumWidth(120)
        btn_row.addWidget(self._combo_ref_group)
        from PyQt6.QtWidgets import QCheckBox
        self._chk_live_image = QCheckBox(tr("使用实时图像"))
        self._chk_live_image.setToolTip(tr("勾选后直接从设备实时截屏进行识别，不保存到场景文件"))
        btn_row.addWidget(self._chk_live_image)
        btn_row.addStretch()
        ocr_layout.addLayout(btn_row)

        self._result_text = QTextEdit()
        self._result_text.setReadOnly(True)
        self._result_text.setMinimumHeight(60)
        self._result_text.setStyleSheet(
            "font-family: Consolas, monospace; font-size: 13px;"
        )
        self._result_text.setPlaceholderText(tr("点击「识别全部字段」查看 OCR 结果，点击「识别全部参考图」查看匹配结果"))
        ocr_layout.addWidget(self._result_text)

        self._bottom_splitter.addWidget(ocr_panel)

        # ── 右侧：脚本测试器 ──
        script_panel = QWidget()
        script_layout = QVBoxLayout(script_panel)
        script_layout.setContentsMargins(0, 0, 0, 0)

        script_btn_row = QHBoxLayout()
        self._btn_run_script = QPushButton(tr("运行脚本"))
        self._btn_run_script.clicked.connect(self._on_script_test)
        script_btn_row.addWidget(self._btn_run_script)
        # 当前用户下拉列表（仅影响脚本测试执行，不切换主页面用户）
        script_btn_row.addWidget(QLabel(tr_label('当前用户')))
        self._script_user_combo = AutoWidthComboBox()
        self._script_user_combo.setToolTip(tr("脚本测试执行时使用的用户，默认取主页面当前用户。切换不影响主页面。"))
        script_btn_row.addWidget(self._script_user_combo)
        self._btn_load_script = QPushButton(tr("加载文件"))
        self._btn_load_script.clicked.connect(self._on_load_script_file)
        script_btn_row.addWidget(self._btn_load_script)
        self._btn_save_script = QPushButton(tr("保存文件"))
        self._btn_save_script.clicked.connect(self._on_save_script_file)
        script_btn_row.addWidget(self._btn_save_script)
        # 插入当前实体：[scene].[entity]
        self._scene_key_btn = _InsertEntityButton(
            self._get_current_scene_key, self._selected_entity_key)
        self._scene_key_btn.clicked.connect(self._scene_key_btn._on_clicked)
        script_btn_row.addWidget(self._scene_key_btn)
        apply_button_style(self._btn_run_script, self._btn_save_script)
        apply_button_style(
            self._btn_load_script,
            self._scene_key_btn,
            variant="neutral",
        )
        script_btn_row.addStretch()
        script_layout.addLayout(script_btn_row)

        self._script_text = QTextEdit()
        self._script_text.setPlaceholderText(tr("输入 DSL 脚本内容..."))
        self._script_text.setAcceptRichText(False)
        self._script_text.setStyleSheet(
            "font-family: Consolas, monospace; font-size: 13px;"
        )
        script_layout.addWidget(self._script_text)

        # 设置按钮目标为脚本编辑器
        self._scene_key_btn.set_target(self._script_text)
        # 焦点变化就重算可用性：点进脚本区、点右侧实体行、换场景 Tab 都会改焦点，
        # 一个信号全覆盖，不必给五张实体表各连一遍选中信号。
        #
        # focusChanged 挂在 QApplication 上，**生命周期比本对话框长得多**。必须连
        # 绑定方法而不是 lambda：PyQt 只对前者持弱引用并在接收者销毁时自动断开，
        # lambda 没有关联的 QObject，连接会一直留着，窗口关掉后每次焦点变化都去
        # 碰已销毁的控件。closeEvent 里再显式断一次，不依赖回收时机。
        self._focus_watch_app = QApplication.instance()
        if self._focus_watch_app is not None:
            self._focus_watch_app.focusChanged.connect(
                self._refresh_insert_entity_button)

        self._bottom_splitter.addWidget(script_panel)
        self._bottom_splitter.setSizes([500, 500])

        self._splitter.addWidget(self._bottom_splitter)
        self._splitter.setStretchFactor(0, 2)
        self._splitter.setStretchFactor(1, 1)

        layout.addWidget(self._splitter, stretch=1)

        # ─── 状态栏 ───
        self._status_bar = QStatusBar()
        self._status_bar.showMessage(tr("请先新建或加载布局"))
        layout.addWidget(self._status_bar)

    # ─── Tab 操作 ────────────────────────────────────────

    def _apply_layout_to_tabs(self):
        """将当前布局的区域/坐标/方向/面板数据、画布配置分发到各 Tab

        只创建并初始化当前可见 Tab；其他场景保留轻量标题占位，区域数据和
        截图都等用户首次切换到该场景时再下发。
        """
        if self._current_layout is None:
            return
        layout_key = self._current_layout.key
        layout_name = self._current_layout.name
        self._loaded_scenes = set()  # 布局变更，所有底图待重新加载
        from ...core.layout.manager import scene_layout_rels
        scene_keys = get_registry().all_scene_keys()
        self._scene_layout_paths = scene_layout_rels(layout_key, scene_keys)
        self._applying_layout = True
        try:
            self._ensure_scene_tab_loaded(self._get_current_scene_key())
            for scene_key, tab in self._tabs.items():
                self._apply_layout_to_tab(scene_key, tab)
        finally:
            self._applying_layout = False
        self._set_dirty(False)
        self._status_bar.showMessage(f"当前布局: {layout_name}")
        # 只加载当前可见 Tab 的底图，其余在切到时懒加载
        self._ensure_tab_image(self._current_scene_key)
        self._update_info_label()

    def _bind_scene_tab(self, scene_key: str, tab: SceneTab) -> None:
        """为刚刚按需创建的 Tab 绑定宿主回调并下发当前布局。"""
        tab._editor_context = self._editor_context
        tab._canvas._editor_context = self._editor_context
        tab.canvas.on_region_changed = (
            lambda sk=scene_key: self._on_scene_data_changed(sk))
        tab.canvas.on_canvas_changed = self._on_any_canvas_changed
        tab.canvas.on_poi_changed = (
            lambda sk=scene_key: self._on_scene_data_changed(sk))
        tab.canvas.on_panel_changed = (
            lambda sk=scene_key: self._on_scene_data_changed(sk))
        tab.canvas.on_subscene_ref_changed = (
            lambda sk=scene_key: self._on_scene_data_changed(sk))
        tab.canvas.on_status_message = (
            lambda msg: self._status_bar.showMessage(msg, 5000))
        tab.on_view_changed = self._on_tab_view_changed
        tab.on_screenshot_changed = self._on_tab_screenshot_changed
        tab.on_screenshot_set_changed = self._on_tab_screenshot_set_changed
        tab.on_scene_type_changed = self._on_scene_type_changed
        tab.on_scene_references_added = self._on_scene_references_added
        tab.on_scene_reference_removed = self._on_scene_reference_removed
        tab.on_click_rect_mode_changed = self._on_toggle_click_rect_mode
        if self._current_layout is not None and not self._applying_layout:
            self._apply_layout_to_tab(scene_key, tab)

    def _apply_layout_to_tab(self, scene_key: str, tab: SceneTab) -> None:
        """只初始化一个已经创建的场景 Tab。"""
        if self._current_layout is None:
            return
        tab.set_regions(self._current_layout.get_scene_regions(scene_key))
        tab.set_points(self._current_layout.get_scene_points(scene_key))
        tab.set_arrows(self._current_layout.get_scene_arrows(scene_key))
        tab.set_panels(self._current_layout.get_scene_panels(scene_key))
        tab.set_subscene_refs(
            self._current_layout.get_scene_subscene_refs(scene_key))
        tab.set_subscene_contents(self._subscene_contents(scene_key))
        tab.set_canvas_config(
            self._current_layout.get_scene_crop_canvas(scene_key)
            if is_subscene(scene_key)
            else self._current_layout.get_canvas())
        tab.set_layout_name(
            self._current_layout.key,
            self._scene_layout_paths.get(scene_key),
            display_name=self._current_layout.name,
        )
        if self._btn_canvas_mode.isChecked():
            tab.set_canvas_mode()
        elif self._click_rect_mode:
            tab.set_click_rect_mode()
        else:
            tab.set_region_mode()
        tab.set_click_rect_button_checked(self._click_rect_mode)
        tab._refresh_region_list()
        tab._refresh_point_list()
        tab._refresh_arrow_list()
        tab._refresh_panel_list()
        tab._refresh_reference_list()

    def _subscene_contents(self, scene_key: str) -> dict[str, dict[str, list]]:
        """根据当前 Layout 快照构建父场景内的只读子场景投影。"""
        if self._current_layout is None:
            return {}
        return {
            ref.key: {
                "regions": self._current_layout.get_scene_regions(ref.scene),
                "points": self._current_layout.get_scene_points(ref.scene),
                "panels": self._current_layout.get_scene_panels(ref.scene),
            }
            for ref in get_subscene_ref_defs(scene_key)
        }

    def _refresh_loaded_subscene_contents(self) -> None:
        """子场景坐标入 Layout 后，刷新所有已加载父场景的投影。"""
        for scene_key, tab in self._tabs.items():
            if get_subscene_ref_defs(scene_key):
                tab.set_subscene_contents(self._subscene_contents(scene_key))

    def _refresh_loaded_scene_references(self) -> None:
        """重建跨场景引用，并立即刷新已打开的目标场景画布。"""
        if self._current_layout is None:
            return
        affected = refresh_scene_references(self._current_layout)
        for scene_key in affected:
            tab = self._tabs.get(scene_key)
            if tab is None:
                continue
            tab.set_regions(
                self._current_layout.get_scene_regions(scene_key))
            tab.set_points(
                self._current_layout.get_scene_points(scene_key))

    def _get_cached_screenshot(
        self, layout_name: str, scene_key: str, view: str,
        screenshot_index: int = 1,
    ):
        """取截图，命中缓存则直接返回；None（无图）也缓存以免反复读盘"""
        cache_key = (layout_name, scene_key, view, screenshot_index)
        if cache_key not in self._img_cache:
            self._img_cache[cache_key] = load_scene_screenshot(
                layout_name, scene_key, view, screenshot_index)
        return self._img_cache[cache_key]

    def _ensure_tab_image(self, scene_key: str):
        """按需为指定场景 Tab 加载底图（懒加载），已加载则跳过"""
        if self._current_layout is None or not scene_key:
            return
        tab = self._tabs.get(scene_key)
        if tab is None or scene_key in self._loaded_scenes:
            return
        layout_key = self._current_layout.key
        view = tab.current_view
        idx = get_active_screenshot_index(layout_key, scene_key, view)
        img = self._get_cached_screenshot(layout_key, scene_key, view, idx)
        if img is not None:
            tab.canvas.set_image(img)
            if is_subscene(scene_key):
                tab.canvas.focus_canvas()
        else:
            tab.canvas.clear_image()
        self._loaded_scenes.add(scene_key)

    def _on_scene_tab_changed(self, _idx: int = 0):
        """二级场景 Tab 切换：按需加载底图 + 刷新尺寸信息"""
        scene_key = self._get_current_scene_key()
        self._ensure_scene_tab_loaded(scene_key)
        self._ensure_tab_image(scene_key)
        self._update_canvas_button_text()
        self._update_info_label()

    def _on_scene_type_changed(self, scene_key: str):
        tab = self._tabs.get(scene_key)
        if tab is not None and self._current_layout is not None:
            tab.set_canvas_config(
                self._current_layout.get_scene_crop_canvas(scene_key)
                if is_subscene(scene_key) else self._current_layout.get_canvas())
        self._update_canvas_button_text()

    def _clear_all_tabs(self):
        """清空所有 Tab 的区域/坐标/方向/面板"""
        for tab in self._tabs.values():
            tab.set_regions([])
            tab.set_points([])
            tab.set_arrows([])
            tab.set_panels([])
            tab.set_subscene_refs([])

    def _on_tab_view_changed(self, scene_key: str, view: str):
        """某 Tab 切换视图：换上该视图的底图（走缓存）+ 刷新截图选择器"""
        if self._current_layout is None:
            return
        tab = self._tabs.get(scene_key)
        if tab is None:
            return
        tab._refresh_screenshot_combo()
        layout_key = self._current_layout.key
        idx = get_active_screenshot_index(layout_key, scene_key, view)
        img = self._get_cached_screenshot(layout_key, scene_key, view, idx)
        if img is not None:
            tab.canvas.set_image(img)
        else:
            tab.canvas.clear_image()
        self._update_info_label()

    def _on_tab_screenshot_changed(
        self, scene_key: str, view: str, index: int,
    ):
        """Tab 切换截图：加载对应截图到画布"""
        if self._current_layout is None:
            return
        tab = self._tabs.get(scene_key)
        if tab is None:
            return
        img = self._get_cached_screenshot(
            self._current_layout.key, scene_key, view, index)
        if img is not None:
            tab.canvas.set_image(img)
            if is_subscene(scene_key):
                tab.canvas.focus_canvas()
        else:
            tab.canvas.clear_image()
        self._update_info_label()

    def _on_tab_screenshot_set_changed(self, scene_key: str, view: str) -> None:
        """截图管理可删除或重排文件，丢弃该场景截图的旧内存副本。"""
        if self._current_layout is None:
            return
        layout_key = self._current_layout.key
        for key in tuple(self._img_cache):
            if key[:3] == (layout_key, scene_key, view):
                del self._img_cache[key]

    # ─── 跨场景迁移 ────────────────────────────────────

    def _on_scene_references_added(
        self, scene_key: str, added: list[tuple[str, str]],
    ) -> None:
        """把新加的跨场景引用展开进当前布局，并推给画布。

        引用的坐标在布局**加载期**从源场景展开，新加一条不会自己出现——
        列表里有、画布上没有，看着就像加失败了。这里只补这几条，不整份
        重载：重载会丢掉画布上还没保存的改动。

        源场景在本布局里没标坐标时展开不出东西（``expand_one_reference``
        会记一条警告），此时引用行仍以「○ 未放置」示人，与其他未绑定的
        实体一致。
        """
        if self._current_layout is None:
            return
        tab = self._tabs.get(scene_key)
        if tab is not None:
            # 画布上的改动还没回写 Layout，先取回来，否则下面 set_regions
            # 会把它们盖掉。
            self._current_layout.set_scene_regions(scene_key, tab.get_regions())
            self._current_layout.set_scene_points(scene_key, tab.get_points())
        changed = False
        for source_scene, entity in added:
            changed |= expand_one_reference(
                self._current_layout.regions, self._current_layout.points,
                scene_key, source_scene, entity)
        if not changed or tab is None:
            return
        tab.set_regions(self._current_layout.get_scene_regions(scene_key))
        tab.set_points(self._current_layout.get_scene_points(scene_key))

    def _on_scene_reference_removed(self, scene_key: str, source: str, entity: str):
        """同步移除内存布局中的引用投影，不重载或保存其他布局数据。"""
        if self._current_layout is None:
            return
        self._current_layout.set_scene_regions(scene_key, [
            region for region in self._current_layout.get_scene_regions(scene_key)
            if not (region.key == entity and region.source_scene == source)
        ])
        self._current_layout.set_scene_points(scene_key, [
            point for point in self._current_layout.get_scene_points(scene_key)
            if not (point.key == entity and point.source_scene == source)
        ])

    def _on_item_migrated(self, kind: str, key: str, source: str, target: str):
        """编辑弹窗跨场景迁移后的同步（场景 YAML 已由弹窗侧迁移完成）

        1. 磁盘：迁移全部布局 JSON 中的坐标数据
        2. 内存：同步完整 Layout；目标 Tab 尚未创建时也不能丢迁移结果
        """
        changed = self._manager.migrate_item_across_layouts(source, target, kind, key)
        src_tab = self._tabs.get(source)
        dst_tab = self._tabs.get(target)
        if self._current_layout is not None:
            temp = Layout.from_dict(
                self._current_layout.key,
                self._current_layout.to_dict(),
                name=self._current_layout.name,
            )
            for sk, tab in ((source, src_tab), (target, dst_tab)):
                if tab is None:
                    continue
                temp.set_scene_regions(sk, tab.get_regions())
                temp.set_scene_points(sk, tab.get_points())
                temp.set_scene_arrows(sk, tab.get_arrows())
                temp.set_scene_panels(sk, tab.get_panels())
                temp.set_scene_subscene_refs(sk, tab.get_subscene_refs())
                if is_subscene(sk):
                    temp.set_scene_crop_canvas(sk, tab.get_canvas_config())
            migrated = migrate_layout_item(temp, source, target, kind, key)
            if migrated:
                for sk in (source, target):
                    self._current_layout.set_scene_regions(
                        sk, temp.get_scene_regions(sk))
                    self._current_layout.set_scene_points(
                        sk, temp.get_scene_points(sk))
                    self._current_layout.set_scene_arrows(
                        sk, temp.get_scene_arrows(sk))
                    self._current_layout.set_scene_panels(
                        sk, temp.get_scene_panels(sk))
                for sk, tab in ((source, src_tab), (target, dst_tab)):
                    if tab is None:
                        continue
                    tab.set_regions(temp.get_scene_regions(sk))
                    tab.set_points(temp.get_scene_points(sk))
                    tab.set_arrows(temp.get_scene_arrows(sk))
                    tab.set_panels(temp.get_scene_panels(sk))
            if dst_tab is not None:
                dst_tab._refresh_lists()
        self._status_bar.showMessage(
            f"已将「{key}」从「{get_scene_name(source)}」迁移到「{get_scene_name(target)}」，"
            f"同步更新 {len(changed)} 个布局"
        )
        logger.info(f"跨场景迁移完成: {kind}「{key}」 {source} -> {target}")

    # ─── 刷新截图 ────────────────────────────────────────

    def _capture_new_image(self):
        """Shared helper: grab a new frame via the refresh callback.

        Returns (image, error_msg). image is None on failure.
        """
        if self._refresh_callback is None:
            return None, tr("无截图源，请先在主窗口定位窗口")
        if self._current_layout is None:
            return None, tr("没有已加载的布局")
        result = self._refresh_callback()
        new_image, error_msg = (
            result if isinstance(result, tuple) else (result, None))
        if new_image is None:
            return None, error_msg or tr("截图失败")
        return new_image, None

    def _build_screenshot_menu(self) -> QMenu:
        menu = QMenu(self)
        act_add_capture = menu.addAction(tr("追加通道截图"))
        assert act_add_capture is not None
        act_add_capture.triggered.connect(self._on_add_screenshot)

        menu.addSeparator()

        act_import_replace = menu.addAction(tr("导入图片（覆盖当前）..."))
        assert act_import_replace is not None
        act_import_replace.triggered.connect(self._on_import_image_replace)

        act_import_append = menu.addAction(tr("导入图片（追加新截图）..."))
        assert act_import_append is not None
        act_import_append.triggered.connect(self._on_import_images_append)

        menu.addSeparator()

        act_paste_replace = menu.addAction(tr("从剪贴板粘贴（覆盖当前）"))
        assert act_paste_replace is not None
        act_paste_replace.triggered.connect(self._on_paste_image_replace)

        act_paste_append = menu.addAction(tr("从剪贴板粘贴（追加新截图）"))
        assert act_paste_append is not None
        act_paste_append.triggered.connect(self._on_paste_image_append)
        return menu

    def _show_screenshot_menu(self) -> None:
        pos = self._btn_add_screenshot.mapToGlobal(
            self._btn_add_screenshot.rect().bottomLeft()
        )
        self._screenshot_menu.exec(pos)

    def _confirm_screenshot_size(self, current_image, new_image) -> bool:
        if (
            current_image is None
            or current_image.shape[:2] == new_image.shape[:2]
        ):
            return True
        old_height, old_width = current_image.shape[:2]
        new_height, new_width = new_image.shape[:2]
        reply = QMessageBox.question(
            self,
            tr("截图尺寸不匹配"),
            tr(
                "当前截图大小不匹配，是否确认截图？\n\n"
                "当前截图：{old_width} × {old_height}\n"
                "新截图：{new_width} × {new_height}"
            ).format(
                old_width=old_width,
                old_height=old_height,
                new_width=new_width,
                new_height=new_height,
            ),
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _apply_screenshot_replace(
        self,
        new_image,
        *,
        cancel_message: str,
        success_verb: str = "保存",
    ) -> bool:
        if self._current_layout is None or not self._current_scene_key:
            self._status_bar.showMessage(tr("请先选择布局和场景"))
            return False
        scene_key = self._current_scene_key
        layout_name = self._current_layout.key
        current_tab = self._tabs.get(scene_key)
        view = current_tab.current_view if current_tab else ""
        active_idx = (
            current_tab.current_screenshot_index if current_tab else 1)
        current_image = load_scene_screenshot(
            layout_name, scene_key, view, active_idx)
        if not SceneEditorDialog._confirm_screenshot_size(
            self, current_image, new_image
        ):
            self._status_bar.showMessage(cancel_message)
            return False
        try:
            stored_image = save_scene_screenshot(
                layout_name, scene_key, new_image, view, active_idx)
        except (OSError, ValueError) as exc:
            self._status_bar.showMessage(tr("保存截图失败：{reason}").format(reason=exc))
            return False
        display_image = stored_image if stored_image is not None else new_image
        self._img_cache[
            (layout_name, scene_key, view, active_idx)] = display_image
        self._loaded_scenes.add(scene_key)
        if current_tab:
            if hasattr(current_tab, "_refresh_screenshot_combo"):
                current_tab._refresh_screenshot_combo()
            current_tab.canvas.set_image(display_image)
            if is_subscene(scene_key):
                current_tab.canvas.focus_canvas()
        scene_name = get_scene_name(scene_key)
        self._status_bar.showMessage(f"已{success_verb}「{scene_name}」场景截图")
        self._update_info_label()
        return True

    def _apply_screenshots_append(
        self,
        images: list,
        *,
        cancel_message: str,
        success_verb: str = "追加",
    ) -> int:
        if not images:
            return 0
        if self._current_layout is None or not self._current_scene_key:
            self._status_bar.showMessage(tr("请先选择布局和场景"))
            return 0
        scene_key = self._current_scene_key
        layout_name = self._current_layout.key
        current_tab = self._tabs.get(scene_key)
        view = current_tab.current_view if current_tab else ""
        indices = list_scene_screenshots(layout_name, scene_key, view)
        active_idx = (
            current_tab.current_screenshot_index
            if current_tab
            else get_active_screenshot_index(layout_name, scene_key, view)
        )
        ref_image = (
            load_scene_screenshot(layout_name, scene_key, view, active_idx)
            if indices
            else None
        )

        confirmed_sizes: set[tuple[int, int]] = set()
        rejected_sizes: set[tuple[int, int]] = set()
        added_count = 0
        skipped_mismatch = 0
        last_index: int | None = None
        last_display = None

        for new_image in images:
            if (
                ref_image is not None
                and ref_image.shape[:2] != new_image.shape[:2]
            ):
                shape = new_image.shape[:2]
                if shape in rejected_sizes:
                    skipped_mismatch += 1
                    continue
                if shape not in confirmed_sizes:
                    if not SceneEditorDialog._confirm_screenshot_size(
                        self, ref_image, new_image
                    ):
                        rejected_sizes.add(shape)
                        skipped_mismatch += 1
                        continue
                    confirmed_sizes.add(shape)

            next_index = max(indices) + 1 if indices else 1
            try:
                stored_image = save_scene_screenshot(
                    layout_name, scene_key, new_image, view, next_index)
            except (OSError, ValueError) as exc:
                self._status_bar.showMessage(
                    tr("保存截图失败：{reason}").format(reason=exc)
                )
                break
            indices.append(next_index)
            display_image = (
                stored_image if stored_image is not None else new_image
            )
            self._img_cache[
                (layout_name, scene_key, view, next_index)] = display_image
            if ref_image is None:
                ref_image = new_image
            last_index = next_index
            last_display = display_image
            added_count += 1

        if added_count == 0 or last_index is None or last_display is None:
            if skipped_mismatch > 0:
                self._status_bar.showMessage(cancel_message)
            return 0

        set_active_screenshot_index(
            layout_name, scene_key, view, last_index)
        self._loaded_scenes.add(scene_key)
        if current_tab:
            current_tab._refresh_screenshot_combo()
            current_tab.canvas.set_image(last_display)
            if is_subscene(scene_key):
                current_tab.canvas.focus_canvas()
        scene_name = get_scene_name(scene_key)
        if added_count == 1:
            self._status_bar.showMessage(
                f"已{success_verb}「{scene_name}」截图 {last_index}")
        else:
            self._status_bar.showMessage(
                tr("已添加「{scene}」{count} 张截图（当前：截图 {idx}）").format(
                    scene=scene_name,
                    count=added_count,
                    idx=last_index,
                )
            )
        self._update_info_label()
        return added_count

    def _on_refresh_image(self):
        """刷新当前场景的活动截图（覆盖当前选中的截图序号）"""
        new_image, error_msg = self._capture_new_image()
        if new_image is None:
            self._status_bar.showMessage(error_msg or tr("刷新截图失败"))
            return
        SceneEditorDialog._apply_screenshot_replace(
            self,
            new_image,
            cancel_message=tr("已取消刷新截图"),
            success_verb="保存",
        )

    def _on_add_screenshot(self):
        """追加新截图到当前 (scene, view) 的截图集"""
        new_image, error_msg = self._capture_new_image()
        if new_image is None:
            self._status_bar.showMessage(error_msg or tr("追加截图失败"))
            return
        SceneEditorDialog._apply_screenshots_append(
            self,
            [new_image],
            cancel_message=tr("已取消追加截图"),
            success_verb="追加",
        )

    def _on_import_image_replace(self) -> None:
        """从本地导入单张图片并覆盖当前活动截图"""
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("导入场景截图（覆盖当前）"),
            default_image_import_dir(),
            image_file_filter(),
        )
        if not path:
            return
        remember_image_import_dir(path)
        new_image = load_bgr_from_file(path)
        if new_image is None:
            self._status_bar.showMessage(tr("无法读取所选图片文件"))
            return
        SceneEditorDialog._apply_screenshot_replace(
            self,
            new_image,
            cancel_message=tr("已取消导入截图"),
            success_verb="导入",
        )

    def _on_import_images_append(self) -> None:
        """从本地导入一张或多张图片并追加到当前截图集"""
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            tr("导入场景截图（追加新截图）"),
            default_image_import_dir(),
            image_file_filter(),
        )
        if not paths:
            return
        self._import_image_files_append(paths)

    def _import_image_files_append(self, paths: list[str]) -> None:
        if not paths:
            return
        remember_image_import_dir(paths[0])
        images = []
        failed = 0
        for path in paths:
            img = load_bgr_from_file(path)
            if img is None:
                failed += 1
                continue
            images.append(img)
        if not images:
            self._status_bar.showMessage(tr("无法读取所选图片文件"))
            return
        added = SceneEditorDialog._apply_screenshots_append(
            self,
            images,
            cancel_message=tr("已取消导入截图"),
            success_verb="导入",
        )
        if failed > 0 and added > 0:
            self._status_bar.showMessage(
                f"{self._status_bar.currentMessage()}"
                + tr("（{count} 个文件读取失败已跳过）").format(count=failed)
            )

    def _on_paste_image_replace(self) -> None:
        """从剪贴板粘贴图片并覆盖当前活动截图"""
        images, error_msg = load_bgr_from_clipboard()
        if not images:
            self._status_bar.showMessage(error_msg or tr("剪贴板中没有图片"))
            return
        SceneEditorDialog._apply_screenshot_replace(
            self,
            images[0],
            cancel_message=tr("已取消粘贴截图"),
            success_verb="粘贴",
        )

    def _on_paste_image_append(self) -> None:
        """从剪贴板粘贴图片并追加到当前截图集（若当前无截图则写入截图 1）"""
        images, error_msg = load_bgr_from_clipboard()
        if not images:
            self._status_bar.showMessage(error_msg or tr("剪贴板中没有图片"))
            return
        SceneEditorDialog._apply_screenshots_append(
            self,
            images,
            cancel_message=tr("已取消粘贴截图"),
            success_verb="粘贴",
        )

    @staticmethod
    def _is_text_input_focused() -> bool:
        focus = QApplication.focusWidget()
        if focus is None:
            return False
        if isinstance(
            focus,
            (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox),
        ):
            return True
        if isinstance(focus, QComboBox) and focus.isEditable():
            return True
        return False

    def keyPressEvent(self, event) -> None:  # type: ignore[override]
        if (
            event is not None
            and event.matches(QKeySequence.StandardKey.Paste)
            and not self._is_text_input_focused()
        ):
            self._on_paste_image_append()
            event.accept()
            return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event) -> None:  # type: ignore[override]
        if event is None:
            return
        mime = event.mimeData()
        if (
            mime is not None
            and mime.hasUrls()
            and extract_image_paths_from_urls(mime.urls())
        ):
            event.acceptProposedAction()
            return
        event.ignore()

    def dropEvent(self, event) -> None:  # type: ignore[override]
        if event is None:
            return
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            event.ignore()
            return
        paths = extract_image_paths_from_urls(mime.urls())
        if not paths:
            event.ignore()
            return
        event.acceptProposedAction()
        self._import_image_files_append(paths)

    def _refresh_ref_group_combo(self):
        """刷新参考图分组下拉：保留当前选中（如有），重新加载图库分组"""
        from lvjiang.core.reference_db import ReferenceDatabase

        current_data = self._combo_ref_group.currentData()
        self._combo_ref_group.blockSignals(True)
        self._combo_ref_group.clear()
        self._combo_ref_group.addItem(tr("全部"), None)
        try:
            groups = ReferenceDatabase().get_groups()
        except Exception:
            groups = []
        for g in groups:
            self._combo_ref_group.addItem(g, g)
        # 恢复之前的选中
        if current_data is not None:
            idx = self._combo_ref_group.findData(current_data)
            if idx >= 0:
                self._combo_ref_group.setCurrentIndex(idx)
        self._combo_ref_group.blockSignals(False)

    # ─── 画布模式切换 ───────────────────────────────────

    def _on_toggle_canvas_mode(self, checked: bool):
        """切换画布编辑模式，同步到所有 Tab"""
        if checked and self._click_rect_mode:
            self._set_click_rect_mode(False)
        for tab in self._tabs.values():
            if checked:
                tab.set_canvas_mode()
            else:
                tab.set_region_mode()
        self._update_canvas_button_text()
        if checked:
            self._status_bar.showMessage(tr("画布编辑模式：拖拽/缩放黄色画布框以排除窗口边框"))
        else:
            self._status_bar.showMessage(tr("已退出画布编辑模式"))

    def _on_toggle_click_rect_mode(self, checked: bool):
        """切换点击区域标定模式，同步到所有 Tab"""
        if checked and self._btn_canvas_mode.isChecked():
            self._btn_canvas_mode.setChecked(False)
            self._update_canvas_button_text()
        self._set_click_rect_mode(checked)
        if checked:
            self._status_bar.showMessage(
                tr("点击标定模式：选中区域后在其内部拖拽框定落点范围，"
                   "Delete 清除标定回到默认"))
        else:
            self._status_bar.showMessage(tr("已退出点击标定模式"))

    def _set_click_rect_mode(self, checked: bool):
        self._click_rect_mode = checked
        for tab in self._tabs.values():
            tab.set_click_rect_button_checked(checked)
            if checked:
                tab.set_click_rect_mode()
            else:
                tab.set_region_mode()

    def _update_canvas_button_text(self):
        crop = is_subscene(self._get_current_scene_key())
        if self._btn_canvas_mode.isChecked():
            self._btn_canvas_mode.setText(
                tr("退出裁剪画布") if crop else tr("退出画布编辑"))
        else:
            self._btn_canvas_mode.setText(
                tr("裁剪画布") if crop else tr("编辑画布"))

    def _on_any_canvas_changed(self):
        """任一 Tab 的画布被修改时，以当前正在编辑的 Tab 为源，同步到其他所有 Tab

        切换画布编辑模式时所有 Tab 都处于 CANVAS 模式，不能用 edit_mode 判断源 Tab（
        否则永远选中第一个 Tab，将其旧值推回用户实际编辑的 Tab 造成“跳回原位”）。
        鼠标只能作用于当前可见的画布，故当前激活 Tab 即为被编辑的 Tab。
        """
        source_tab = self._current_scene_tab()
        if source_tab is None:
            source_tab = next(iter(self._tabs.values()), None)
        if source_tab is None:
            return
        canvas = source_tab.get_canvas_config()
        if self._current_layout is not None:
            if is_subscene(source_tab.scene_key):
                self._current_layout.set_scene_crop_canvas(
                    source_tab.scene_key, canvas)
                source_tab.canvas.focus_canvas()
                self._mark_scene_dirty(source_tab.scene_key)
            else:
                self._current_layout.set_canvas(canvas)
                for key, tab in self._tabs.items():
                    if tab is not source_tab and not is_subscene(key):
                        tab.set_canvas_config(canvas)
                self._set_dirty(True)
        self._update_info_label()

    def _on_scene_data_changed(self, scene_key: str):
        """任一场景 Tab 的数据被修改时，标记该场景 dirty + 刷新当前 Tab 的列表"""
        self._mark_scene_dirty(scene_key)
        current = self._current_scene_tab()
        if current and current.scene_key == scene_key:
            if hasattr(current, '_refresh_region_list'):
                current._refresh_region_list()
            if hasattr(current, '_on_poi_changed'):
                current._on_poi_changed()
            if hasattr(current, '_on_panel_changed'):
                current._on_panel_changed()
            if hasattr(current, '_refresh_reference_list'):
                current._refresh_reference_list()

    def _mark_scene_dirty(self, scene_key: str):
        """标记指定场景为已变更，更新 Tab 标题绿点 + 全局 dirty 指示"""
        self._data_dirty_scenes.add(scene_key)
        self._set_scene_dirty_visual(scene_key, True)

    def _set_scene_dirty_visual(self, scene_key: str, dirty: bool):
        """只维护 dirty 并集与显示，不改变变更来源。"""
        if not dirty:
            self._dirty_scenes.discard(scene_key)
            self._update_scene_tab_title(scene_key, dirty=False)
            self._dirty_label.setVisible(bool(self._dirty_scenes))
            self._btn_discard.setEnabled(bool(self._dirty_scenes))
            return
        if scene_key in self._dirty_scenes:
            return
        self._dirty_scenes.add(scene_key)
        self._dirty_label.setVisible(True)
        self._btn_discard.setEnabled(True)
        self._update_scene_tab_title(scene_key, dirty=True)

    def _mark_all_scenes_clean(self):
        """清除所有场景的变更标记"""
        for sk in self._dirty_scenes:
            self._update_scene_tab_title(sk, dirty=False)
        self._data_dirty_scenes.clear()
        self._dirty_scenes.clear()
        self._dirty_label.setVisible(False)
        self._btn_discard.setEnabled(False)

    def _set_dirty(self, dirty: bool):
        """兼容层：True = 标记所有场景 dirty，False = 清除全部 dirty"""
        if dirty:
            for sk in get_registry().all_scene_keys():
                self._mark_scene_dirty(sk)
        else:
            self._mark_all_scenes_clean()

    def _update_scene_tab_title(self, scene_key: str, dirty: bool):
        """更新场景 Tab 标题：dirty 时追加绿点指示"""
        for _group_key, tab_widget in self._group_tabs.items():
            for i in range(tab_widget.count()):
                w = tab_widget.widget(i)
                if getattr(w, "scene_key", "") == scene_key:
                    base_name = get_scene_name(scene_key)
                    tab_widget.setTabText(i, f"{base_name} ●" if dirty else base_name)
                    tabBar = tab_widget.tabBar()
                    assert tabBar is not None
                    if dirty:
                        tabBar.setTabTextColor(i, Qt.GlobalColor.green)
                    else:
                        tabBar.setTabTextColor(i, Qt.GlobalColor.black)
                    return

    def _get_dirty_scene_names(self) -> str:
        """获取变更场景的可读名称列表（用于提示文案）"""
        if not self._dirty_scenes:
            return ""
        names = [get_scene_name(sk) for sk in sorted(self._dirty_scenes)]
        return "、".join(names)

    def reject(self):
        """关闭对话框（X 按钮 / Esc）前检查未保存修改

        QDialog.closeEvent 会调用 reject()，且当 reject 后对话框仍可见时
        会 ignore 关闭事件，因此只需覆盖 reject 即可同时拦截 X 与 Esc。
        通过确认后再释放任务场景作用域，避免取消关闭时提前切回全局或按 Esc 泄漏作用域。
        """
        if not self._confirm_script_stopped_before_close():
            self._close_gate = "blocked"
            return
        if not self._confirm_discard_changes(tr("关闭场景编辑器")):
            self._close_gate = "blocked"
            return
        self._close_gate = "flowed"
        self._exit_task_package_mode(restore_ui=False)
        super().reject()

    # ─── 尺寸信息栏 ─────────────────────────────

    def _update_info_label(self, *args):
        """刷新尺寸信息栏：当前 TAB 截图尺寸/比例 + 画布相对截图的坐标尺寸/比例"""
        if not hasattr(self, "_info_label"):
            return
        tab = self._current_scene_tab()
        if tab is None or tab.canvas.image_size[0] <= 0:
            self._set_empty_info_label()
            return
        img_w, img_h = tab.canvas.image_size
        cfg = tab.get_canvas_config()
        canvas_w = max(1, round(cfg.w_ratio * img_w))
        canvas_h = max(1, round(cfg.h_ratio * img_h))

        # 截图序号（始终显示 N/M，单张截图也显示 1/1）
        cur, total = 1, 1
        if self._current_layout is not None:
            indices = list_scene_screenshots(
                self._current_layout.key, tab.scene_key, tab.current_view)
            if indices:
                total = len(indices)
                idx = tab.current_screenshot_index
                cur = indices.index(idx) + 1 if idx in indices else 1

        ss_txt = f"{img_w}×{img_h} ({self._fmt_ratio(img_w, img_h)})"
        cv_txt = f"{canvas_w}×{canvas_h} ({self._fmt_ratio(canvas_w, canvas_h)})"
        shot_txt = tr("截图 {cur}/{total}").format(cur=cur, total=total)

        muted = get_theme_manager().tokens.text_muted
        self._info_label.setText(
            f'<b style="color:#4da6ff;">{ss_txt}</b>'
            f'<span style="color:{muted};"> │ </span>'
            f'<span style="color:{muted};">{tr("画布")}</span> '
            f'<b style="color:#ffc850;">{cv_txt}</b>'
            f'<span style="color:{muted};"> │ </span>'
            f'<span style="color:{muted};">{shot_txt}</span>'
        )

    def _set_empty_info_label(self) -> None:
        muted = get_theme_manager().tokens.text_muted
        text = tr("截图：—　　画布：—")
        self._info_label.setText(f'<span style="color:{muted};">{text}</span>')

    @staticmethod
    def _fmt_ratio(w: int, h: int) -> str:
        """格式化横纵比：最简整数比 + 小数"""
        if w <= 0 or h <= 0:
            return "-"
        g = gcd(w, h)
        return f"{w // g}:{h // g}, {w / h:.2f}"

    # ─── 当前场景辅助 ────────────────────────────────────

    @property
    def _current_scene_key(self) -> str:
        """当前 Tab 对应的 scene_key"""
        return self._get_current_scene_key()

    def _current_scene_tab(self) -> SceneTab | None:
        """获取当前激活的 SceneTab"""
        scene_key = self._get_current_scene_key()
        if scene_key:
            return self._ensure_scene_tab_loaded(scene_key)
        group_widget = self._group_tab_widget.currentWidget()
        if isinstance(group_widget, QTabWidget):
            scene_widget = group_widget.currentWidget()
            if isinstance(scene_widget, SceneTab):
                return scene_widget
        return None


bind_package_scope(SceneEditorDialog)
