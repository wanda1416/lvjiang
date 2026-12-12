"""批量配置对话框：选择用户、排列顺序并配置生命周期工作流。"""
from __future__ import annotations

from loguru import logger
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QBrush, QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lvjiang.ui.widgets.combo_box import AutoWidthComboBox

from ...core.users.document import UserConfigManager
from ...i18n import tr, tr_label
from ...runtime.batch.config import (
    BatchConfigConflict,
    BatchConfigItem,
    BatchWorkflows,
    load_batch_config,
    save_batch_config,
)
from ..widgets.button_styles import apply_button_style
from ..widgets.layout_helpers import fit_combo_popup_to_contents
from ..widgets.theme import get_theme_manager
from .compact_fields import CompactFields
from .workflow_selector import browse_workflow_file, create_workflow_selector


class BatchConfigDialog(QDialog):
    saved = pyqtSignal()

    def __init__(self, user_manager: UserConfigManager, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("批量配置"))
        self.setMinimumSize(860, 560)
        self._cfg = load_batch_config()
        self._users = user_manager
        #: 当前编辑的配置组 ID。用 ID 而不是名称：重命名不该让关联断掉。
        self._current_id = ""
        self._updating_choices = False
        self._setup_ui()
        # 默认高度在 sizeHint 基础上加 20%：参数区可见时树不至于被压到最小值，
        # 多余高度由 splitter 全部分给任务/用户列表。
        hint = self.sizeHint()
        self.resize(hint.width(), int(hint.height() * 1.2))
        self._refresh_config_list()

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        config_row = QHBoxLayout()
        config_row.addWidget(QLabel(tr_label('配置')))
        self._config_combo = AutoWidthComboBox()
        self._config_combo.currentIndexChanged.connect(self._on_config_selected)
        config_row.addWidget(self._config_combo, 1)
        self._btn_new = QPushButton(tr("新建"))
        self._btn_rename = QPushButton(tr("重命名"))
        self._btn_delete = QPushButton(tr("删除"))
        self._btn_new.clicked.connect(self._on_new_config)
        self._btn_rename.clicked.connect(self._on_rename_config)
        self._btn_delete.clicked.connect(self._on_delete_config)
        apply_button_style(self._btn_new)
        apply_button_style(self._btn_rename, variant="neutral")
        apply_button_style(self._btn_delete, variant="danger")
        config_row.addWidget(self._btn_new)
        config_row.addWidget(self._btn_rename)
        config_row.addWidget(self._btn_delete)
        layout.addLayout(config_row)

        choices = QSplitter(Qt.Orientation.Horizontal)
        task_box = QWidget()
        task_layout = QVBoxLayout(task_box)
        task_layout.setContentsMargins(0, 0, 0, 0)
        task_header = QHBoxLayout()
        task_header.addWidget(QLabel(tr_label('可见任务')))
        task_header.addStretch()
        task_all = QPushButton(tr("全选"))
        task_none = QPushButton(tr("全不选"))
        task_all.clicked.connect(lambda: self._set_all_checked(self._task_list, True))
        task_none.clicked.connect(
            lambda: self._set_all_checked(self._task_list, False))
        apply_button_style(task_all, task_none, variant="neutral")
        task_header.addWidget(task_all)
        task_header.addWidget(task_none)
        task_layout.addLayout(task_header)
        self._task_list = self._create_choice_tree(tr("可见任务"))
        self._task_list.setToolTip(tr(
            "第一列决定是否出现在主页面，第二列决定主页面首次加载或点「恢复默认」"
            "时是否勾选；拖动可调整初始顺序"))
        task_layout.addWidget(self._task_list)
        choices.addWidget(task_box)

        user_box = QWidget()
        user_layout = QVBoxLayout(user_box)
        user_layout.setContentsMargins(0, 0, 0, 0)
        user_header = QHBoxLayout()
        user_header.addWidget(QLabel(tr_label('可见用户')))
        user_header.addStretch()
        user_all = QPushButton(tr("全选"))
        user_none = QPushButton(tr("全不选"))
        user_all.clicked.connect(lambda: self._set_all_checked(self._user_list, True))
        user_none.clicked.connect(
            lambda: self._set_all_checked(self._user_list, False))
        apply_button_style(user_all, user_none, variant="neutral")
        user_header.addWidget(user_all)
        user_header.addWidget(user_none)
        user_layout.addLayout(user_header)
        self._user_list = self._create_choice_tree(tr("可见用户"))
        self._user_list.setToolTip(tr(
            "第一列决定是否出现在主页面，第二列决定主页面首次加载或点「恢复默认」"
            "时是否勾选；拖动可调整初始顺序"))
        user_layout.addWidget(self._user_list)
        choices.addWidget(user_box)
        choices.setSizes([430, 430])
        header = self._task_list.header()
        assert header is not None
        choices.setMinimumHeight(
            self._task_list.fontMetrics().height() * 6 + header.sizeHint().height()
            + task_header.sizeHint().height() + task_layout.spacing())
        layout.addWidget(choices, 1)

        scope_form = CompactFields(self)
        self._unit_combo = AutoWidthComboBox()
        self._unit_combo.currentIndexChanged.connect(self._on_unit_changed)
        self._unit_combo.setToolTip(tr(
            "按用户名调度，还是按用户资料的某个属性调度。它决定主页面候选列表的"
            "内容、调度流程契约和用户准备流程的合法性，所以属于配置组定义"))
        scope_form.add_field(tr_label('调度单元'), self._unit_combo)
        sort_row = QHBoxLayout()
        # 去掉内边距：外层包了一个 QWidget 才能放两个控件，默认边距会让这一行
        # 比上下行的输入框整体右缩一截，左边缘就对不齐了。
        sort_row.setContentsMargins(0, 0, 0, 0)
        # key 用和「用户总览 → 替换当前列」同一套单选（类型 → 分组 → 定义）：
        # Profile key 多起来之后，平铺的下拉框根本看不完也选不动。
        self._sort_key_slot = QHBoxLayout()
        self._sort_key_slot.setContentsMargins(0, 0, 0, 0)
        self._profile_sort_key_value = ""
        self._profile_sort_key: QPushButton | None = None
        self._profile_sort_direction = AutoWidthComboBox()
        self._profile_sort_direction.addItem(tr("升序"), "asc")
        self._profile_sort_direction.addItem(tr("降序"), "desc")
        fit_combo_popup_to_contents(self._profile_sort_direction)
        sort_row.addLayout(self._sort_key_slot, 1)
        sort_row.addWidget(self._profile_sort_direction)
        self._profile_sort_label = QLabel(tr_label('指定排序'))
        self._profile_sort_widget = QWidget()
        self._profile_sort_widget.setLayout(sort_row)
        self._profile_sort_widget.setToolTip(tr(
            "定义主页面右键「按 Profile 排序」用哪个键、什么方向。排完的顺序只属于"
            "本次运行，不写回这里"))
        scope_form.add_field(self._profile_sort_label, self._profile_sort_widget)
        self._scope_form = scope_form

        wf_form = scope_form
        # 调度单元／生命周期工作流这些行高度固定：Maximum 让 splitter 把表单
        # pane 限制在内容 sizeHint 内，富余高度全部给上方任务用户列表，
        # 条目准备等行紧贴调度单元块，pane 底部不留空白带。
        wf_form.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self._selectors = {}
        for key, label in (
            ("batch_setup", tr_label('批次准备')),
            ("batch_teardown", tr_label('批次收尾')),
            ("prepare_item", tr_label('用户准备')),
            ("finish_item", tr_label('用户收尾')),
            ("select_user", tr_label('用户选择')),
        ):
            selector, combo = create_workflow_selector(self, populate_candidates=False)
            self._selectors[key] = combo
            wf_form.add_field(
                label,
                selector,
                new_row=key in ("batch_setup", "prepare_item", "select_user"),
            )
        self._skip_single_lifecycle = QCheckBox(
            tr("单个执行单元时跳过上述调度流程")
        )
        self._skip_single_lifecycle.setToolTip(
            tr("实际只选择一个用户单元时，直接执行任务；属性单元始终运行调度流程")
        )
        recover_widget, recover_combo = create_workflow_selector(self, populate_candidates=False)
        self._selectors["recover_unattended"] = recover_combo
        recover_combo.setToolTip(tr(
            "无人值守撞上异常暂停后，用它把目标恢复到公共初始界面。"
            "主页面的「无人值守」要等这里配好才能勾选"))
        wf_form.add_field(tr_label('异常恢复'), recover_widget)
        wf_form.add_field(None, self._skip_single_lifecycle, new_row=True, full_row=True)
        # 生命周期参数属于本次执行，在主页面「批量 - 参数」里随时调整；这里只
        # 决定工作流文件，避免同一个值出现两个编辑入口。
        main_splitter = QSplitter(Qt.Orientation.Vertical)
        main_splitter.addWidget(choices)
        main_splitter.addWidget(wf_form)
        main_splitter.setStretchFactor(0, 1)
        main_splitter.setStretchFactor(1, 0)
        main_splitter.setCollapsible(1, False)
        main_splitter.setSizes([
            max(180, choices.minimumSizeHint().height()),
            max(140, wf_form.sizeHint().height()),
        ])
        layout.addWidget(main_splitter, 1)
        # QSplitter 不把表单的 Maximum 策略当成 pane 上限：表单内容变化
        # （require 显隐、单双列切换）后 pane 仍会留出多余高度。用事件过滤器
        # 监听重排请求，把中间 pane 高度钳回 sizeHint，富余还给上方列表。
        self._main_splitter = main_splitter
        self._clamping_form_pane = False
        wf_form.installEventFilter(self)
        self._clamp_form_pane()
        for combo in self._selectors.values():
            combo.currentTextChanged.connect(self._on_workflow_changed)

        buttons = QHBoxLayout()
        buttons.addStretch()
        save = QPushButton(tr("保存"))
        cancel = QPushButton(tr("取消"))
        save.setDefault(True)
        save.clicked.connect(self._on_save)
        cancel.clicked.connect(self.reject)
        apply_button_style(save)
        apply_button_style(cancel, variant="neutral")
        buttons.addWidget(save)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)

    def _create_wf_selector(self):
        widget, combo = create_workflow_selector(self, populate_candidates=False)
        return widget.layout(), combo

    # ─── 两列选择树：可见 / 默认执行 ───────────────────────

    def _create_choice_tree(self, title: str) -> QTreeWidget:
        """可见性与默认勾选是两件事，所以一行两个勾选框。

        只有一个勾选框时，它得同时表达「出现在主页面」和「默认要跑」——上一版
        正是如此，于是主页面的一次临时取消勾选会写回配置组。
        """
        tree = QTreeWidget()
        tree.setColumnCount(2)
        tree.setHeaderLabels([title, tr("默认执行")])
        tree.setRootIsDecorated(False)
        tree.setUniformRowHeights(True)
        tree.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        tree.setDefaultDropAction(Qt.DropAction.MoveAction)
        header = tree.header()
        if header is not None:
            header.setStretchLastSection(False)
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(
                1, QHeaderView.ResizeMode.ResizeToContents)
        tree.itemChanged.connect(self._on_choice_item_changed)
        return tree

    def _add_choice_row(
        self, tree: QTreeWidget, key: str, label: str,
        *, visible: bool, default: bool, missing: bool = False,
    ) -> None:
        row = QTreeWidgetItem([label, ""])
        row.setData(0, Qt.ItemDataRole.UserRole, key)
        row.setFlags(
            (row.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            & ~Qt.ItemFlag.ItemIsDropEnabled)
        row.setCheckState(
            0, Qt.CheckState.Checked if visible else Qt.CheckState.Unchecked)
        row.setCheckState(
            1, Qt.CheckState.Checked
            if (visible and default) else Qt.CheckState.Unchecked)
        row.setTextAlignment(1, Qt.AlignmentFlag.AlignCenter)
        if missing:
            # 配置组里留着历史任务 ID，而对应脚本已经不在了。这里只做展示区分，
            # 不禁用勾选：用户得能取消勾选并保存，才能清掉这个悬空引用。
            row.setForeground(
                0, QBrush(QColor(get_theme_manager().tokens.text_muted)))
            row.setToolTip(0, tr("对应的任务脚本已不存在；取消勾选并保存即可从列表移除"))
        tree.addTopLevelItem(row)

    def _on_choice_item_changed(
        self, row: QTreeWidgetItem, column: int,
    ) -> None:
        """取消可见后，"默认执行"必须跟着清掉——不可见的条目谈不上默认跑。"""
        if self._updating_choices or column != 0:
            return
        if (row.checkState(0) != Qt.CheckState.Checked
                and row.checkState(1) == Qt.CheckState.Checked):
            self._updating_choices = True
            try:
                row.setCheckState(1, Qt.CheckState.Unchecked)
            finally:
                self._updating_choices = False
        if row.treeWidget() is self._user_list:
            self._refresh_unit_candidates_from_choices()

    @staticmethod
    def _choice_key(row: QTreeWidgetItem | None) -> str:
        if row is None:
            return ""
        value = row.data(0, Qt.ItemDataRole.UserRole)
        return value if isinstance(value, str) else ""

    def _choice_rows(self, tree: QTreeWidget) -> list[QTreeWidgetItem]:
        rows = []
        for index in range(tree.topLevelItemCount()):
            row = tree.topLevelItem(index)
            if row is not None:
                rows.append(row)
        return rows

    def _collect_choices(
        self, tree: QTreeWidget,
    ) -> tuple[list[str], list[str]]:
        """返回（可见项按当前顺序，其中的默认勾选项）。"""
        visible: list[str] = []
        defaults: list[str] = []
        for row in self._choice_rows(tree):
            key = self._choice_key(row)
            if not key or row.checkState(0) != Qt.CheckState.Checked:
                continue
            visible.append(key)
            if row.checkState(1) == Qt.CheckState.Checked:
                defaults.append(key)
        return visible, defaults

    def _set_all_checked(self, tree: QTreeWidget, checked: bool) -> None:
        """全选 / 全不选作用于「可见」列，默认执行列随之同步。"""
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._updating_choices = True
        try:
            for row in self._choice_rows(tree):
                row.setCheckState(0, state)
                row.setCheckState(1, state)
        finally:
            self._updating_choices = False

    def _browse_wf(self, combo: AutoWidthComboBox) -> None:
        browse_workflow_file(self, combo)

    def _refresh_config_list(self) -> None:
        self._config_combo.blockSignals(True)
        self._config_combo.clear()
        for group_id, item in self._cfg.configs.items():
            self._config_combo.addItem(item.name, group_id)
        index = self._config_combo.findData(self._current_id)
        if index < 0:
            index = 0 if self._config_combo.count() else -1
        if index >= 0:
            self._config_combo.setCurrentIndex(index)
        self._config_combo.blockSignals(False)
        if index >= 0:
            self._load_config(str(self._config_combo.itemData(index) or ""))
        else:
            self._clear_editor()

    def _load_config(self, group_id: str) -> None:
        self._current_id = group_id
        item = self._cfg.configs.get(group_id)
        if item is None:
            self._clear_editor()
            return
        from ...workflows.discovery import list_exposed_scripts, script_display_name

        try:
            scripts = [
                cfg for cfg in list_exposed_scripts()
                if cfg.get("batchable", False)
            ]
        except Exception:
            scripts = []
        scripts_by_id = {str(cfg["id"]): cfg for cfg in scripts}
        visible_tasks = set(item.task_ids)
        default_tasks = set(item.default_task_ids)
        ordered_task_ids = list(item.task_ids)
        ordered_task_ids += [
            script_id for script_id in scripts_by_id
            if script_id not in visible_tasks
        ]
        self._updating_choices = True
        try:
            self._task_list.clear()
            for task_id in ordered_task_ids:
                cfg = scripts_by_id.get(task_id)
                label = (script_display_name(cfg)
                         if cfg is not None
                         else tr("{name}（已失效）").format(name=task_id))
                self._add_choice_row(
                    self._task_list, task_id, label,
                    visible=task_id in visible_tasks,
                    default=task_id in default_tasks,
                    missing=cfg is None)
            self._populate_user_list(item)
        finally:
            self._updating_choices = False
        for key, combo in self._selectors.items():
            combo.blockSignals(True)
            combo.setCurrentText(getattr(item.workflows, key))
            combo.blockSignals(False)
        # 勾选状态统一由 _apply_unit_dependent_state 决定（它要按调度单元
        # 判断是否适用），这里不再单独设一次，免得两处争同一个控件。
        self._refresh_scope_controls(item)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt API
        from PyQt6.QtCore import QEvent, QTimer

        if watched is self._scope_form and event.type() == QEvent.Type.LayoutRequest:
            # 延迟一拍：此刻 sizeHint 还没随重排更新
            QTimer.singleShot(0, self._clamp_form_pane)
        return super().eventFilter(watched, event)

    def _clamp_form_pane(self) -> None:
        """表单 pane 高度锁到内容 sizeHint：行块之间不隔空白带。"""
        splitter = getattr(self, "_main_splitter", None)
        form = getattr(self, "_scope_form", None)
        if splitter is None or form is None or self._clamping_form_pane:
            return
        sizes = splitter.sizes()
        if len(sizes) != 2:
            return
        hint = form.sizeHint().height()
        if sizes[1] == hint:
            return
        self._clamping_form_pane = True
        try:
            splitter.setSizes([sizes[0] + sizes[1] - hint, hint])
        finally:
            self._clamping_form_pane = False

    def _refresh_scope_controls(self, item: BatchConfigItem | None) -> None:
        """填充调度单元与 Profile 排序：两者都是配置组定义。"""

        self._refresh_unit_candidates(
            item, current_key=(
                item.execution_unit_key if item is not None else "user"))

        self._profile_sort_key_value = (
            item.profile_sort_key if item is not None else "")
        self._rebuild_sort_key_picker()
        self._profile_sort_direction.blockSignals(True)
        direction = item.profile_sort_direction if item is not None else "asc"
        self._profile_sort_direction.setCurrentIndex(
            max(0, self._profile_sort_direction.findData(direction)))
        self._profile_sort_direction.blockSignals(False)
        self._apply_unit_dependent_state()

    def _refresh_unit_candidates(
        self,
        item: BatchConfigItem | None,
        usernames: list[str] | None = None,
        current_key: str | None = None,
    ) -> None:
        """按当前可见用户刷新调度单元候选，并保留正在编辑的选择。"""
        if current_key is None:
            current_key = str(self._unit_combo.currentData() or "")
            if not current_key:
                current_key = (
                    item.execution_unit_key if item is not None else "user")
        self._unit_combo.blockSignals(True)
        self._unit_combo.clear()
        self._unit_combo.addItem(tr("用户名"), "user")
        keys: dict[str, None] = {}
        if item is not None:
            for username in (item.usernames if usernames is None else usernames):
                user = self._users.get_user(username)
                if user is None:
                    continue
                keys.update({
                    key: None for key, value in user.attributes.items()
                    if key and str(value).strip()
                })
            keys.setdefault(current_key, None)
        for key in keys:
            if key != "user":
                self._unit_combo.addItem(key, key)
        self._unit_combo.setCurrentIndex(
            max(0, self._unit_combo.findData(current_key)))
        self._unit_combo.blockSignals(False)

    def _refresh_unit_candidates_from_choices(self) -> None:
        """可见用户尚未保存时，也应立即提供其属性作为调度单元。"""
        item = self._cfg.configs.get(self._current_id)
        if item is None:
            return
        usernames, _defaults = self._collect_choices(self._user_list)
        self._refresh_unit_candidates(item, usernames)
        self._apply_unit_dependent_state()

    def _rebuild_sort_key_picker(self) -> None:
        """重建 key 选择按钮。

        定义可能在 Profile 编辑器里被增删，而菜单结构是建按钮时一次性生成的，
        所以每次载入配置组都重建一次，而不是缓存一个过期的菜单。
        """
        from ...core.profile.schema import get_profile_config
        from ..profile.key_picker import create_profile_key_picker

        while self._sort_key_slot.count():
            taken = self._sort_key_slot.takeAt(0)
            widget = taken.widget() if taken is not None else None
            if widget is not None:
                widget.deleteLater()
        try:
            config = get_profile_config()
            all_keys = list(config.get_all_keys())
        except (OSError, ValueError) as exc:
            logger.warning(f"读取 Profile 定义失败，指定排序不可用: {exc}")
            button = QPushButton(tr("Profile 定义不可用"))
            button.setEnabled(False)
            self._profile_sort_key = button
            self._sort_key_slot.addWidget(button, 1)
            return

        def _remember(key: str) -> None:
            self._profile_sort_key_value = key

        button = create_profile_key_picker(
            config, all_keys, self._profile_sort_key_value, _remember,
            empty_label=tr("不指定"))
        self._profile_sort_key = button
        self._sort_key_slot.addWidget(button, 1)

    def _on_unit_changed(self, _index: int) -> None:
        self._apply_unit_dependent_state()

    def _apply_unit_dependent_state(self) -> None:
        """调度单元决定另外两项是否适用，就地禁用并说明原因。

        禁用的同时**取消勾选**：属性单元下生命周期始终执行，一个灰着却勾着的
        框字面意思正好相反。但这只是展示——存储值不能被它带走，否则切回用户名
        时用户原来存的选择就被悄悄抹掉了（写回由 _save_current_config 把门）。
        """
        user_unit = str(self._unit_combo.currentData() or "user") == "user"
        item = self._cfg.configs.get(self._current_id)
        stored = (item.skip_lifecycle_for_single_item
                  if item is not None else True)
        self._skip_single_lifecycle.blockSignals(True)
        self._skip_single_lifecycle.setChecked(stored if user_unit else False)
        self._skip_single_lifecycle.blockSignals(False)
        self._skip_single_lifecycle.setEnabled(user_unit)
        self._skip_single_lifecycle.setToolTip(tr(
            "实际只选择一个用户单元时，直接执行任务，不调用调度流程"
        ) if user_unit else tr(
            "按属性调度时不适用：一个属性值可能对应多名用户，必须由用户准备"
            "流程选定并回传用户名，所以调度流程始终执行。切回「用户名」会恢复"
            "你原来的选择"))
        self._scope_form.set_field_visible(self._profile_sort_widget, user_unit)
        select_combo = self._selectors.get("select_user")
        if select_combo is not None:
            line_edit = select_combo.lineEdit()
            if line_edit is not None:
                line_edit.setPlaceholderText(
                    tr("默认（直接使用单元用户名）") if user_unit else ""
                )
            select_combo.setToolTip(
                tr("留空时直接使用当前单元用户名")
                if user_unit
                else tr("按属性调度时必须配置用户选择流程，用于从当前属性单元中选出执行用户")
            )

    def _on_workflow_changed(self, *_args) -> None:
        """wf 选择属于配置组定义；参数由主页面按文件头实时展示。"""
        item = self._cfg.configs.get(self._current_id)
        if item is None:
            return
        item.workflows = BatchWorkflows(**{
            key: combo.currentText().strip()
            for key, combo in self._selectors.items()
        })

    def _clear_editor(self) -> None:
        self._current_id = ""
        self._task_list.clear()
        self._user_list.clear()
        for combo in self._selectors.values():
            combo.setCurrentText("")
        self._refresh_scope_controls(None)
        # 没有配置组时没什么可编辑的；要放在 _refresh_scope_controls 之后，
        # 否则会被它按"用户名单元"重新启用。
        self._skip_single_lifecycle.setEnabled(False)

    def _save_current_config(self) -> None:
        item = self._cfg.configs.get(self._current_id)
        if item is None:
            return
        item.task_ids, item.default_task_ids = self._collect_choices(
            self._task_list)
        self._save_user_list(item)
        item.workflows = BatchWorkflows(**{
            key: combo.currentText().strip()
            for key, combo in self._selectors.items()
        })
        item.execution_unit_key = str(
            self._unit_combo.currentData() or "user")
        # 非用户名单元时这个框被强制显示为未勾选，那是展示而不是用户意图——
        # 原值留着，切回用户名还要用。
        if item.execution_unit_key == "user":
            item.skip_lifecycle_for_single_item = (
                self._skip_single_lifecycle.isChecked())
        item.profile_sort_key = self._profile_sort_key_value
        item.profile_sort_direction = str(
            self._profile_sort_direction.currentData() or "asc")

    def _populate_user_list(self, item: BatchConfigItem) -> None:
        candidates = self._users.list_users()
        visible = set(item.usernames)
        defaults = set(item.default_usernames)
        ordered = [value for value in item.usernames if value in candidates]
        ordered.extend(value for value in candidates if value not in visible)
        self._user_list.clear()
        for value in ordered:
            self._add_choice_row(
                self._user_list, value, value,
                visible=value in visible, default=value in defaults)

    def _save_user_list(self, item: BatchConfigItem) -> None:
        item.usernames, item.default_usernames = self._collect_choices(
            self._user_list)

    def _on_config_selected(self, index: int) -> None:
        if index < 0:
            return
        group_id = str(self._config_combo.itemData(index) or "")
        if self._current_id and self._current_id != group_id:
            self._save_current_config()
        self._load_config(group_id)

    def _on_new_config(self) -> None:
        name, ok = QInputDialog.getText(self, tr("新建配置"), tr_label('配置名称'))
        name = name.strip()
        if not ok or not name:
            return
        if self._cfg.by_name(name) is not None:
            QMessageBox.warning(self, tr("重复"), tr("配置名称已存在"))
            return
        self._save_current_config()
        item = self._cfg.add(BatchConfigItem(name=name))
        self._current_id = item.id
        self._refresh_config_list()

    def _on_rename_config(self) -> None:
        """重命名只改名字。配置组按 ID 索引，所以位置、草稿、历史全都不动。"""
        item = self._cfg.configs.get(self._current_id)
        if item is None:
            return
        new_name, ok = QInputDialog.getText(
            self, tr("重命名配置"), tr_label('配置名称'), text=item.name)
        new_name = new_name.strip()
        if not ok or not new_name or new_name == item.name:
            return
        existing = self._cfg.by_name(new_name)
        if existing is not None and existing.id != item.id:
            QMessageBox.warning(self, tr("重复"), tr("配置名称已存在"))
            return
        self._save_current_config()
        item.name = new_name
        self._refresh_config_list()

    def _on_delete_config(self) -> None:
        if self._current_id not in self._cfg.configs:
            return
        if QMessageBox.question(
            self, tr("确认删除"), tr("确定删除当前批量配置吗？"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        del self._cfg.configs[self._current_id]
        self._current_id = self._cfg.first_id()
        self._refresh_config_list()

    def _on_save(self) -> None:
        """把全部配置组写回 batch.json。

        不再做"读盘再把主页面拥有的字段搬回来"那套反向合并：运行态已经全部
        搬去 session 的运行草稿，`batch.json` 里再没有主页面会写的字段，
        这个窗口就是定义层的唯一入口。
        """
        self._save_current_config()
        try:
            save_batch_config(self._cfg)
        except BatchConfigConflict:
            from ..config_conflicts import confirm_config_overwrite
            if not confirm_config_overwrite(tr("批量配置")):
                return
            save_batch_config(self._cfg, force=True)
        # 保存是应用当前全部配置，不关闭窗口，便于继续修改其他配置组。
        self.saved.emit()
