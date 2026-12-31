"""档案总览 Tab

ProfileTab: 宽表展示所有用户的概要信息，交互式列头配置。

数据来源：profile.db（按 username 隔离）
    profile:
      quota:
        key_name: { value: ..., event_at: ... }
      regen:
        key_name: { value: ..., event_at: ... }
      stock:
        key_name: { value: ..., event_at: ... }
"""

from __future__ import annotations

from loguru import logger
from PyQt6.QtCore import QModelIndex, QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFont, QKeyEvent, QKeySequence
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ...core.profile.models import MODEL_NOTE, format_sync_label
from ...core.profile.repository import db_read_all_index, db_read_index
from ...core.profile.rows import Entry
from ...core.profile.store import (
    create_overview_group,
    get_active_group,
    get_groups,
    get_overview_totals,
    remove_overview_group,
    rename_overview_group,
    reorder_overview_groups,
    set_active_group,
)
from ...i18n import tr, tr_label
from ..users.user_toolbar import USER_ACTION_BTN_STYLE, add_user_toolbar_refresh_button
from .cell_editing import ProfileCellEditingMixin
from .cell_formatting import (
    ENTRY_SNAPSHOT_ROLE,
    apply_cell_style,
    format_cell_tooltip,
    format_profile_cell,
    locked_sync_targets,
    sum_profile_column,
)
from .column_management import ProfileColumnMixin


def _make_debounce_timer(parent: QObject, callback, interval_ms: int = 500) -> QTimer:
    """创建一个单次触发的防抖定时器"""
    timer = QTimer(parent)
    timer.setSingleShot(True)
    timer.setInterval(interval_ms)
    timer.timeout.connect(callback)
    return timer


class _ProfileScriptStatusBridge(QObject):
    """把任意工作线程的状态回调排队投递到 Qt 主线程。"""

    busy_changed = pyqtSignal(bool, int)


class ProfileOverviewTable(QTableWidget):
    """支持按用户名选行、按表头选列和复制选区的总览表。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.cellClicked.connect(self._select_username_row)
        #: 合计行所在行号，-1 表示当前不显示。它不是一个用户，选行时要跳过。
        self.totals_row = -1

        header = self.horizontalHeader()
        assert header is not None
        header.sectionClicked.connect(self.selectColumn)

    def _select_username_row(self, row: int, column: int) -> None:
        if column == 0 and row != self.totals_row:
            self.selectRow(row)

    def is_totals_row(self, row: int) -> bool:
        """该行是否是合计行。

        合计行不是用户，所有"按行号取第 0 列当用户名"的入口都要先问这一句，
        否则双击、右键或程序化写值都会去找一个叫「总和」的用户。
        """
        return row == self.totals_row

    def _selected_text(self) -> str:
        """按表格当前视觉顺序将选中单元格序列化为 TSV。"""
        selected = self.selectedIndexes()
        if not selected:
            return ""

        rows: dict[int, list[QModelIndex]] = {}
        for index in selected:
            rows.setdefault(index.row(), []).append(index)

        lines: list[str] = []
        for row in sorted(rows):
            indexes = sorted(
                rows[row],
                key=lambda index: self.visualColumn(index.column()),
            )
            lines.append("\t".join(str(index.data() or "") for index in indexes))
        return "\n".join(lines)

    def keyPressEvent(self, event: QKeyEvent | None) -> None:  # noqa: N802 - Qt override
        if event is None:
            return super().keyPressEvent(event)
        if (
            self.state() != QAbstractItemView.State.EditingState
            and event.matches(QKeySequence.StandardKey.Copy)
        ):
            text = self._selected_text()
            if text:
                clipboard = QApplication.clipboard()
                if clipboard is not None:
                    clipboard.setText(text)
            event.accept()
            return
        super().keyPressEvent(event)


# ─── 档案总览 Tab ────────────────────────────────────────────


class ProfileTab(ProfileColumnMixin, ProfileCellEditingMixin, QWidget):
    """档案总览 Tab - QTabWidget 分组展示"""

    _tables: dict[str, ProfileOverviewTable]
    _visible_column_keys: dict[str, list[str]]
    _loading: bool
    _editing_cap_cell: bool
    _restoring_widths: bool
    _reordering: bool

    def __init__(self, host, parent=None) -> None:
        super().__init__(parent)
        self._host = host
        self._tables: dict[str, ProfileOverviewTable] = {}
        # UI 只展示当前 schema 中可解析的列，但持久化配置必须原样保留。
        # profile.yaml 暂时缺失/尚未加载时，刷新不能把用户配置删空。
        self._visible_column_keys: dict[str, list[str]] = {}
        self._users_data_cache: dict[str, dict[str, dict[str, Entry]]] = {}
        self._loading = False
        self._editing_cap_cell = False
        self._restoring_widths = False
        self._reordering = False
        self._content_point_size = 0
        self._refresh_timer = _make_debounce_timer(self, self._refresh_when_idle)
        # 字号先于建表确定：建表时直接按该字号填充，不再建完后整体重刷一遍。
        size = getattr(
            getattr(getattr(host, "_user_config", None), "font_sizes", None),
            "user_overview",
            0,
        )
        if isinstance(size, int) and 8 <= size <= 24:
            self._content_point_size = size
        self._setup_ui()
        if self._content_point_size > 0:
            font = QFont(self._tab_widget.font())
            font.setPointSize(self._content_point_size)
            self._tab_widget.setFont(font)
        self._connect_profile_engine()
        self._connect_profile_script_runner()
        self._connect_theme_changes()

    def _connect_theme_changes(self) -> None:
        """主题切换后重刷总览表，使单元格语义色即时跟随主题。"""
        if QApplication.instance() is None:
            return
        try:
            from ..widgets.theme import get_theme_manager

            get_theme_manager().theme_changed.connect(self._on_theme_changed)
        except Exception as e:
            logger.debug(f"ProfileTab 连接 ThemeManager 失败: {e}")

    def _on_theme_changed(self, *_args) -> None:
        self._schedule_refresh()

    def _connect_profile_engine(self) -> None:
        """让后台 profile 更新能刷新总览 UI。"""
        try:
            from .engine import get_or_create_engine
            engine = get_or_create_engine(self._host.user_manager)
            engine.data_updated.connect(lambda _user_name: self._schedule_refresh())
        except Exception as e:
            logger.debug(f"ProfileTab 连接 ProfileEngine 失败: {e}")

    def _schedule_refresh(self) -> None:
        """合并后台批量更新，避免每个用户更新都刷新整张总览表。"""
        if not self._refresh_timer.isActive():
            self._refresh_timer.start()

    def _connect_profile_script_runner(self) -> None:
        """状态信号只控制指示灯，不刷新用户总览数据。"""
        try:
            from ...core.profile.triggers import get_or_create_script_runner
            runner = get_or_create_script_runner(self._host.user_manager.users_dir)
            self._profile_script_bridge = _ProfileScriptStatusBridge(self)
            self._profile_script_bridge.busy_changed.connect(
                self._set_profile_script_busy
            )
            runner.add_busy_listener(self._profile_script_bridge.busy_changed.emit)
            self._set_profile_script_busy(runner.is_busy, runner.pending_count)
        except Exception as e:
            logger.debug(f"ProfileTab 连接 Profile 脚本队列失败: {e}")

    def _set_profile_script_busy(self, busy: bool, pending_count: int) -> None:
        self._profile_script_status.setVisible(busy)
        self._profile_script_status.setToolTip(
            tr("Profile 关联脚本处理中（待处理 {count}）").format(
                count=pending_count
            ) if busy else ""
        )

    def _is_editing_cell(self) -> bool:
        """判断总览表是否有正在编辑的单元格。"""
        return any(
            table.state() == QAbstractItemView.State.EditingState
            for table in self._tables.values()
        )

    def _refresh_when_idle(self) -> None:
        """后台刷新只在单元格未编辑时执行，避免重建表格打断编辑。"""
        if self._is_editing_cell():
            self._refresh_timer.start()
            return
        self.refresh()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)

        # ── 工具栏：刷新 + 分组管理 ──
        toolbar = QHBoxLayout()

        add_user_toolbar_refresh_button(
            toolbar,
            self.refresh,
            refresh_tooltip=tr("重新读取用户数据"),
        )
        toolbar.addSpacing(24)

        btn_add_group = QPushButton(tr("新建分组"))
        btn_add_group.setStyleSheet(USER_ACTION_BTN_STYLE)
        btn_add_group.setMinimumHeight(32)
        btn_add_group.clicked.connect(self._add_group)
        toolbar.addWidget(btn_add_group)

        btn_rename_group = QPushButton(tr("重命名分组"))
        btn_rename_group.setStyleSheet(USER_ACTION_BTN_STYLE)
        btn_rename_group.setMinimumHeight(32)
        btn_rename_group.clicked.connect(self._rename_group)
        toolbar.addWidget(btn_rename_group)

        btn_remove_group = QPushButton(tr("删除分组"))
        btn_remove_group.setStyleSheet(USER_ACTION_BTN_STYLE)
        btn_remove_group.setMinimumHeight(32)
        btn_remove_group.clicked.connect(self._remove_group)
        toolbar.addWidget(btn_remove_group)

        # 页面结构的云端排版是独立动作（不跟常规同步走），跟在分组管理后面，
        # 与「刷新 → 分组管理」同样的间距，避免看起来像分组操作的一部分。
        toolbar.addSpacing(24)

        # 「创建快照」原在账户管理页；总览结构变化后要补一份基线，放在这里更顺手，
        # 与云端排版同属"云端基线"这一组动作。
        btn_create_snapshot = QPushButton(tr("创建快照"))
        btn_create_snapshot.setStyleSheet(USER_ACTION_BTN_STYLE)
        btn_create_snapshot.setMinimumHeight(32)
        btn_create_snapshot.setToolTip(tr(
            "把本机当前全部用户数据上传为云端总览基线。\n"
            "初始同步会自动创建一次；之后需要时手动点。"))
        btn_create_snapshot.clicked.connect(self._create_snapshot)
        toolbar.addWidget(btn_create_snapshot)

        btn_cloud_layout = QPushButton(tr("云端排版"))
        btn_cloud_layout.setStyleSheet(USER_ACTION_BTN_STYLE)
        btn_cloud_layout.setMinimumHeight(32)
        btn_cloud_layout.setToolTip(tr(
            "查看云端页面结构版本：可下载到本机，或把本机结构上传（更新已有 / 新建）"))
        btn_cloud_layout.clicked.connect(self._manage_page_structure)
        toolbar.addWidget(btn_cloud_layout)

        toolbar.addStretch()

        self._profile_script_status = QLabel("●")
        self._profile_script_status.setStyleSheet(
            "color: #2ecc71; font-size: 18px; font-weight: bold;"
        )
        self._profile_script_status.setVisible(False)
        toolbar.addWidget(self._profile_script_status)

        # 行尾：历史记录 · 历史版本 是同一组「查看」入口，默认间距挨着；数据模型
        # 是「改定义」，仍用半个按钮宽隔开，免得被当成同一组操作。
        btn_history = QPushButton(tr("历史记录"))
        btn_history.setStyleSheet(USER_ACTION_BTN_STYLE)
        btn_history.setMinimumHeight(32)
        btn_history.setToolTip(tr("查看全部用户、全部 key 的变更记录"))
        btn_history.clicked.connect(self._open_history_dialog)
        toolbar.addWidget(btn_history)
        self._history_button = btn_history

        # 定义的历史版本入口放在这里，而不是定义编辑器里：否则「总览 → 数据模型 →
        # 历史版本」会叠三层对话框，用户还得先关两层才能回到总览。
        btn_versions = QPushButton(tr("历史版本"))
        btn_versions.setStyleSheet(USER_ACTION_BTN_STYLE)
        btn_versions.setMinimumHeight(32)
        btn_versions.setToolTip(tr("查看云端保存过的定义版本，并把某个版本恢复为新版本"))
        btn_versions.clicked.connect(self._open_definition_history)
        toolbar.addWidget(btn_versions)
        self._history_versions_button = btn_versions

        btn_settings = QPushButton(tr("数据模型"))
        # 与同页工具栏的新建/重命名/删除分组同一套样式，别再是系统默认灰按钮
        btn_settings.setStyleSheet(USER_ACTION_BTN_STYLE)
        btn_settings.setMinimumHeight(32)
        btn_settings.setToolTip(tr("定义数据模型 key"))
        btn_settings.clicked.connect(self._open_metadata_dialog)
        toolbar.addWidget(btn_settings)
        self._metadata_button = btn_settings
        # 只在「改定义」前面留半个按钮宽：两枚「查看」入口保持默认间距
        toolbar.insertSpacing(toolbar.count() - 1, btn_versions.sizeHint().width() // 2)

        layout.addLayout(toolbar)

        # ── 内容区：QTabWidget ──
        self._tab_widget = QTabWidget()
        self._tab_widget.setMovable(True)
        self._tab_widget.tabBar().tabMoved.connect(self._on_groups_reordered)
        self._tab_widget.currentChanged.connect(self._on_tab_changed)
        layout.addWidget(self._tab_widget, stretch=1)

        self._build_groups()

    # ─── 分组构建与刷新 ────────────────────────────────────────

    def _build_groups(self):
        """根据分组数据重建所有 Tab 页签和表格"""
        self._tab_widget.blockSignals(True)
        self._tab_widget.clear()
        self._tables.clear()
        self._visible_column_keys.clear()

        groups = get_groups()
        if not groups:
            # 首次展示的默认分组只存在于 UI；加载路径不得写 overview_groups。
            groups = {tr("默认"): {"columns": []}}

        active_group = get_active_group()
        active_idx = 0

        for idx, (group_name, _group_data) in enumerate(groups.items()):
            table = self._create_table_for_group(group_name)
            self._tables[group_name] = table
            self._tab_widget.addTab(table, group_name)
            if group_name == active_group:
                active_idx = idx

        self._tab_widget.blockSignals(False)
        if self._tab_widget.count() > 0:
            self._tab_widget.setCurrentIndex(active_idx)
            # _on_tab_changed 会自动调用 set_active_group

    def _create_table_for_group(self, group_name: str) -> QTableWidget:
        """为指定分组创建并绑定一个 QTableWidget"""
        # 从创建时就归属内容区；自定义字号仍需在下方显式重放，因为 Qt
        # 重建复杂表格控件时不会可靠地重新解析整棵子控件的字体继承。
        table = ProfileOverviewTable(self._tab_widget)
        table.setAlternatingRowColors(True)
        table.setShowGrid(True)
        v_header = table.verticalHeader()
        assert v_header is not None
        v_header.setDefaultSectionSize(24)
        v_header.setVisible(False)
        # 选区保持轻量提示，当前编辑/移动焦点格使用更深的底色突出。
        table.setStyleSheet("""
            QTableWidget::item:selected {
                background-color: palette(midlight);
                color: palette(text);
            }
            QTableWidget::item:selected:focus {
                background-color: palette(highlight);
                color: palette(highlighted-text);
            }
            QTableWidget::item:focus {
                outline: 1px solid palette(mid);
                outline-offset: -2px;
            }
        """)

        # 右键菜单：快速增减数值
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(
            lambda pos, gn=group_name, t=table: self._on_cell_context_menu(pos, gn, t)
        )

        # 绑定信号（通过 lambda 携带 group_name）
        table.itemChanged.connect(lambda item, gn=group_name: self._on_item_changed(item, gn))
        table.cellDoubleClicked.connect(
            lambda row, col, gn=group_name: self._on_cell_double_clicked(row, col, gn)
        )

        h_header = table.horizontalHeader()
        assert h_header is not None
        h_header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        h_header.setSectionsMovable(True)  # 允许拖拽列头调整顺序
        h_header.customContextMenuRequested.connect(
            lambda pos, gn=group_name: self._on_header_context_menu(pos, gn)
        )
        h_header.sectionDoubleClicked.connect(
            lambda idx, gn=group_name: self._on_header_double_clicked(idx, gn)
        )
        h_header.sectionMoved.connect(
            lambda _logical, _old, _new, gn=group_name, t=table: self._on_columns_reordered(gn, t)
        )
        h_header.sectionResized.connect(
            lambda logical, _old, _new, gn=group_name, t=table: self._on_column_resized(
                gn, t, logical)
        )

        if self._content_point_size > 0:
            self._apply_table_font_size(table, self._content_point_size)
        self._refresh_group(group_name, table)
        return table

    def refresh(self):
        """刷新所有分组的表格数据（整轮共用一次批量查询）"""
        users_data = self._load_all_users()
        self._users_data_cache = users_data
        for group_name, table in self._tables.items():
            self._refresh_group(group_name, table, users_data=users_data)

    def apply_content_font_size(self, point_size: int) -> None:
        """只调整顶部工具栏下方的分组与表格字号。"""
        if not 8 <= int(point_size) <= 24:
            return
        self._content_point_size = int(point_size)
        font = QFont(self._tab_widget.font())
        font.setPointSize(self._content_point_size)
        self._tab_widget.setFont(font)
        for table in self._tables.values():
            self._apply_table_font_size(table, self._content_point_size)
        # 表头有显式的粗体 QTableWidgetItem，需在新字体下重建。
        self.refresh()

    @staticmethod
    def _apply_table_font_size(table: QTableWidget, point_size: int) -> None:
        """为已有或刚重建的总览表应用内容字号。"""
        font = QFont(table.font())
        font.setPointSize(point_size)
        table.setFont(font)
        for child in table.findChildren(QWidget):
            child.setFont(font)
        v_header = table.verticalHeader()
        if v_header is not None:
            v_header.setDefaultSectionSize(max(24, table.fontMetrics().height() + 8))

    def _refresh_group(
        self,
        group_name: str,
        table: ProfileOverviewTable,
        *,
        users_data: dict[str, dict] | None = None,
    ):
        """刷新指定分组的表格数据"""
        from PyQt6.QtGui import QFont

        from ...core.profile import get_profile_config

        config = get_profile_config()
        groups = get_groups()
        group_data = groups.get(group_name, {})
        column_keys = group_data.get("columns", [])

        # schema 中暂时不存在的 key 只在本次渲染中隐藏，不能反向清理配置。
        # schema 文件可能在启动、同步或编辑期间短暂不可用；若在刷新路径保存
        # valid_keys，会把所有分组永久写成 columns: []。
        column_keys = [k for k in column_keys if config.get_key(k)]
        self._visible_column_keys[group_name] = list(column_keys)

        key_defs = [kd for kd in (config.get_key(k) for k in column_keys) if kd is not None]

        # 分组内可给列起显示名（别名），只影响本组表头，不改 profile.yaml。
        raw_labels = group_data.get("column_labels")
        column_labels: dict[str, str] = raw_labels if isinstance(raw_labels, dict) else {}

        def _display_label(key_def) -> str:
            return str(column_labels.get(key_def.key) or key_def.label)

        # 第一列是用户名，后面是数据列
        col_count = len(key_defs) + 1
        headers = [tr("用户名")] + [_display_label(kd) for kd in key_defs]

        if users_data is None:
            users_data = self._load_all_users()
        self._users_data_cache = users_data

        self._loading = True
        # 先清空表格内容，再设置新的行列数
        # 列数不变时 setColumnCount 不会重置列的视觉顺序，拖拽列头后
        # visual != logical 会残留；先置 0 再重建，确保 visual == logical
        # == 持久化顺序，否则重建的表头会与拖拽位移叠加导致列错位
        table.setRowCount(0)
        table.setColumnCount(0)
        table.setColumnCount(col_count)
        table.setHorizontalHeaderLabels(headers)

        # 设置表头字体为粗体
        h_header = table.horizontalHeader()
        if h_header:
            bold_font = QFont(h_header.font())
            bold_font.setBold(True)
            for col in range(col_count):
                header_item = table.horizontalHeaderItem(col)
                if header_item:
                    header_item.setFont(bold_font)

        table.setRowCount(len(users_data))
        for row, (name, data) in enumerate(users_data.items()):
            name_item = QTableWidgetItem(name)
            name_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            table.setItem(row, 0, name_item)
            for col, kd in enumerate(key_defs):
                model_type = config.get_model_type(kd.key) or ""

                # 同步目标达硬上限时按 key 的设置决定是否锁定本项
                capped_targets = locked_sync_targets(kd, data)
                sync_capped = len(capped_targets) > 0

                if sync_capped:
                    display_text = "—"
                    style = ""
                else:
                    display_text, style = format_profile_cell(kd, model_type, data)

                item = QTableWidgetItem(display_text)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if model_type == MODEL_NOTE:
                    # 备注走 CAS：这里记下"渲染这一刻"的条目，用户提交时用它做快照。
                    # 不能拿单元格文本当快照——note 有 show_cap 时会显示成 12/20，
                    # 与库里的 value_text（12）不是一个东西。
                    item.setData(
                        ENTRY_SNAPSHOT_ROLE, (data.get(model_type) or {}).get(kd.key))

                if sync_capped:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    capped_labels = [
                        format_sync_label(t.key) for t in capped_targets
                    ]
                    item.setToolTip(
                        f"{_display_label(kd)} 的同步目标 {', '.join(capped_labels)} 已达上限"
                    )
                elif style == "locked":
                    # 锁定 key 对该用户物理失效：空白、深灰、不可编辑
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    apply_cell_style(item, style)
                    tooltip = format_cell_tooltip(kd, model_type, data, label=_display_label(kd))
                    if tooltip:
                        item.setToolTip(tooltip)
                else:
                    apply_cell_style(item, style)
                    # 设置悬停提示，显示元信息
                    tooltip = format_cell_tooltip(kd, model_type, data, label=_display_label(kd))
                    if tooltip:
                        item.setToolTip(tooltip)

                table.setItem(row, col + 1, item)

        self._apply_totals_row(table, group_name, key_defs, config, users_data)

        header = table.horizontalHeader()
        assert header is not None
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setDefaultSectionSize(120)
        header.setStretchLastSection(False)
        self._loading = False
        self._restore_column_widths(group_name, table)

    def _apply_totals_row(
        self, table: ProfileOverviewTable, group_name: str, key_defs: list,
        config, users_data: dict[str, dict],
    ) -> None:
        """按分组开关在表尾追加合计行。

        表格每次刷新都是整表重建，所以合计必须跟着重算：数据变了而合计没变，
        比不显示更容易误导。关掉开关时把行号复位，否则点用户名列选行会跳过一个
        已经不存在的位置。
        """
        table.totals_row = -1
        if not get_overview_totals(group_name):
            return
        row = table.rowCount()
        table.insertRow(row)
        label = QTableWidgetItem(tr("总和"))
        label.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setFlags(label.flags() & ~Qt.ItemFlag.ItemIsEditable)
        table.setItem(row, 0, label)
        for col, kd in enumerate(key_defs):
            model_type = config.get_model_type(kd.key) or ""
            item = QTableWidgetItem(sum_profile_column(kd, model_type, users_data))
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            table.setItem(row, col + 1, item)
        table.totals_row = row

    # ─── 用户数据加载 ──────────────────────────────────────

    def _load_all_users(self) -> dict[str, dict]:
        """加载所有用户 profile 数据（单次批量读库）"""
        ordered_names = self._host.user_manager.list_users()
        try:
            all_data = db_read_all_index()
        except Exception as e:
            logger.warning(f"批量加载用户 profile 失败: {e}")
            return {user_name: {} for user_name in ordered_names}
        return {user_name: all_data.get(user_name, {}) for user_name in ordered_names}

    def _load_user_data(self, user_name: str) -> dict[str, dict[str, Entry]]:
        """加载单个用户 profile 数据（从 DB 读取）"""
        try:
            return db_read_index(user_name)
        except Exception as e:
            logger.warning(f"加载用户 {user_name} profile 失败: {e}")
            return {}

    def _open_metadata_dialog(self):
        """打开数据模型定义对话框"""
        from ...core.profile import reload_profile_config
        from .dialogs import ProfileDefinitionDialog
        dialog = ProfileDefinitionDialog(self)
        if dialog.exec() or dialog.has_saved_changes:
            reload_profile_config()
            self._build_groups()

    def _open_history_dialog(self) -> None:
        """全量变更记录：入口不带范围，用户/键/类型等条件都在对话框里筛。"""
        from .dialogs import HistoryDialog, HistoryScope
        HistoryDialog(HistoryScope(), self).exec()

    def _open_definition_history(self) -> None:
        """云端定义历史版本：本地判登录态后立刻开窗，拉列表/差异/恢复全走后台线程。"""
        from ...core.profile import reload_profile_config
        from .definition_history_dialog import prompt_definition_history
        from .layout_transfer import has_local_session

        if not has_local_session():
            QMessageBox.information(
                self, tr("定义历史版本"), tr("请先在「账号」里登录后再查看历史版本。"))
            return
        if prompt_definition_history(self) is None:
            return
        # 恢复会改写 profile.yaml 并清掉指向被删 key 的引用，总览要跟着重建。
        reload_profile_config()
        self._build_groups()
    def _create_snapshot(self) -> None:
        """把本机当前全部角色数据上传为云端总览基线（原账户管理页的动作）。"""
        from .layout_transfer import create_snapshot

        create_snapshot(self)

    def _manage_page_structure(self) -> None:
        """云端排版：下载 / 更新已有版本 / 新建并上传；下载成功后重建总览。"""
        from .layout_transfer import manage_page_structure

        if manage_page_structure(self):
            self._build_groups()

    # ─── 分组管理 ──────────────────────────────────────────────

    def _on_groups_reordered(self, _from: int, _to: int) -> None:
        """与列头拖动一致：保存页签顺序，不重建当前表格。"""
        reorder_overview_groups([
            self._tab_widget.tabText(index)
            for index in range(self._tab_widget.count())
        ])

    def _get_current_group_name(self) -> str:
        """获取当前 Tab 对应的分组名"""
        idx = self._tab_widget.currentIndex()
        if idx < 0:
            return ""
        return self._tab_widget.tabText(idx)

    def _add_group(self):
        """新建分组"""
        stored_groups = get_groups()
        groups = stored_groups or {tr("默认"): {"columns": []}}
        name, ok = QInputDialog.getText(self, tr("新建分组"), tr_label('分组名称'))
        if not ok:
            return
        name = name.strip()
        if not name:
            QMessageBox.warning(self, tr("错误"), tr("分组名不能为空"))
            return
        if name in groups:
            QMessageBox.warning(self, tr("错误"), tr("分组 '{name}' 已存在").format(name=name))
            return

        # 空配置时“默认”只存在于 UI；用户明确新增分组后再一并落盘，
        # 保持“新增”是增加而不是替换当前分组。
        if not stored_groups:
            create_overview_group(tr("默认"))
        create_overview_group(name)
        set_active_group(name)
        self._build_groups()

    def _rename_group(self):
        """重命名当前分组"""
        stored_groups = get_groups()
        groups = stored_groups or {tr("默认"): {"columns": []}}
        old_name = self._get_current_group_name()
        if not old_name:
            return

        new_name, ok = QInputDialog.getText(
            self, tr("重命名分组"), tr_label('新名称'), text=old_name
        )
        if not ok:
            return
        new_name = new_name.strip()
        if not new_name:
            QMessageBox.warning(self, tr("错误"), tr("分组名不能为空"))
            return
        if new_name == old_name:
            return
        if new_name in groups:
            QMessageBox.warning(self, tr("错误"), tr("分组 '{name}' 已存在").format(name=new_name))
            return

        if stored_groups:
            rename_overview_group(old_name, new_name)
        else:
            # 用户明确重命名临时默认分组，此时直接以新名称首次落盘。
            create_overview_group(new_name)
        # 列宽挂在分组对象上，改名时由结构层一起搬过去，这里不再单独搬数组。
        if get_active_group() == old_name:
            set_active_group(new_name)
        self._build_groups()

    def _remove_group(self):
        """删除当前分组"""
        groups = get_groups() or {tr("默认"): {"columns": []}}

        group_name = self._get_current_group_name()
        if not group_name:
            return

        if len(groups) <= 1:
            QMessageBox.warning(self, tr("错误"), tr("至少保留一个分组"))
            return

        reply = QMessageBox.question(
            self, tr("确认删除"),
            tr("确定要删除分组 '{name}' 吗？").format(name=group_name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        group_names = list(groups.keys())
        idx = group_names.index(group_name)
        remove_overview_group(group_name)

        # 切换到相邻分组
        new_names = [name for name in groups if name != group_name]
        new_idx = min(idx, len(new_names) - 1)
        set_active_group(new_names[new_idx])
        self._build_groups()

    def _on_tab_changed(self, index: int):
        """Tab 切换时记录活跃分组"""
        if 0 <= index < self._tab_widget.count():
            set_active_group(self._tab_widget.tabText(index))
