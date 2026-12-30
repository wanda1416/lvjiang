"""共享批量单元选择面板（本体批量页与 flow_schedule 插件共用）。"""
from __future__ import annotations

import random
from pathlib import Path
from typing import cast

from loguru import logger
from PyQt6.QtCore import QEvent, QObject, QPoint, QRect, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QAction, QDropEvent, QMouseEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QStyle,
    QStyleOptionViewItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...core.users.document import load_user_metadata
from ...i18n import tr, tr_label
from ...runtime.batch.config import BatchConfigItem
from ...runtime.batch.run import BatchRunDraft, BatchSelection, profile_user_order
from ..widgets.button_styles import apply_compact_button_style
from ..widgets.combo_box import AutoWidthComboBox, ComboWidthMode
from ..widgets.layout_helpers import fit_combo_popup_to_contents
from ..widgets.misc import strip_focus_rect
from .batch_widgets import _batch_list_row_height, _four_cjk_column_width

_ROLE_ID = Qt.ItemDataRole.UserRole
_ROLE_KIND = Qt.ItemDataRole.UserRole + 1  # "user" | "group" | "unassigned"
_ROLE_PREV_STATE = Qt.ItemDataRole.UserRole + 2


class _UnitTreeWidget(QTreeWidget):
    """支持同级拖拽排序与 Shift 区间勾选的树控件（禁止跨父级拖放）。"""

    order_changed = pyqtSignal()
    #: Shift+点击勾选框区间勾选：anchor_item, target_item, target_state（Qt.CheckState.value）
    range_check_requested = pyqtSignal(object, object, int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._check_anchor: QTreeWidgetItem | None = None
        viewport = self.viewport()
        if viewport is not None:
            viewport.installEventFilter(self)

    def reset_check_anchor(self) -> None:
        """清空区间勾选锚点：整表刷新、重排或批量勾选后调用。"""
        self._check_anchor = None

    def _check_indicator_rect(self, item: QTreeWidgetItem) -> QRect:
        option = QStyleOptionViewItem()
        option.initFrom(self)
        option.rect = self.visualItemRect(item)
        option.viewItemPosition = QStyleOptionViewItem.ViewItemPosition.OnlyOne
        option.features |= QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        option.checkState = item.checkState(0)
        style = self.style()
        if style is None:
            return QRect()
        return style.subElementRect(
            QStyle.SubElement.SE_ItemViewItemCheckIndicator, option, self,
        )

    def eventFilter(self, watched: QObject | None, event: QEvent | None) -> bool:
        if watched is None or event is None:
            return super().eventFilter(watched, event)
        try:
            viewport = self.viewport()
        except RuntimeError:
            return False
        if watched is viewport and event.type() == QEvent.Type.MouseButtonPress:
            mouse = cast(QMouseEvent, event)
            if mouse.button() == Qt.MouseButton.LeftButton:
                item = self.itemAt(mouse.position().toPoint())
                if (
                    item is not None
                    and bool(item.flags() & Qt.ItemFlag.ItemIsUserCheckable)
                    and item.data(0, _ROLE_KIND) != "unassigned"
                    and self._check_indicator_rect(item).contains(mouse.position().toPoint())
                ):
                    shift = bool(mouse.modifiers() & Qt.KeyboardModifier.ShiftModifier)
                    anchor = self._check_anchor
                    if (
                        shift
                        and anchor is not None
                        and anchor is not item
                        and anchor.parent() is item.parent()
                    ):
                        target = (
                            Qt.CheckState.Unchecked
                            if item.checkState(0) == Qt.CheckState.Checked
                            else Qt.CheckState.Checked
                        )
                        self.range_check_requested.emit(anchor, item, target.value)
                        self._check_anchor = item
                        return True
                    self._check_anchor = item
        return super().eventFilter(watched, event)

    def dropEvent(self, event: QDropEvent | None) -> None:
        if event is None:
            return
        dragged = self.currentItem()
        if dragged is None:
            event.ignore()
            return
        kind = dragged.data(0, _ROLE_KIND)
        if kind == "unassigned":
            event.ignore()
            return
        pos = event.position().toPoint()
        target = self.itemAt(pos)
        indicator = self.dropIndicatorPosition()
        if indicator == QAbstractItemView.DropIndicatorPosition.OnItem:
            event.ignore()
            return
        target_parent = target.parent() if target is not None else None
        if dragged.parent() is not target_parent:
            event.ignore()
            return
        if target is not None and target.data(0, _ROLE_KIND) == "unassigned":
            event.ignore()
            return
        super().dropEvent(event)
        if event.isAccepted():
            self._check_anchor = None
            self.order_changed.emit()


def _collect_user_metadata(
    usernames: list[str],
    *,
    users_dir: Path | None = None,
    user_attrs: dict[str, dict[str, str]] | None = None,
    user_skipped_tasks: dict[str, list[str]] | None = None,
) -> tuple[dict[str, dict[str, str]], dict[str, set[str]]]:
    """单次读取收集每个用户的属性映射与角色级跳过任务集合。"""
    attrs_out: dict[str, dict[str, str]] = {}
    skipped_out: dict[str, set[str]] = {}
    need_load = user_attrs is None or (
        user_skipped_tasks is None and (users_dir is not None or user_attrs is None)
    )
    for uname in usernames:
        meta = load_user_metadata(uname, users_dir) if need_load else None
        if user_attrs is not None:
            attrs_out[uname] = dict(user_attrs.get(uname) or {})
        else:
            attrs_out[uname] = dict(meta.attributes) if meta is not None else {}
        if user_skipped_tasks is not None:
            skipped_out[uname] = {str(t) for t in (user_skipped_tasks.get(uname) or []) if t}
        elif meta is not None:
            skipped_out[uname] = {str(t) for t in meta.skipped_task_ids if t}
        else:
            skipped_out[uname] = set()
    return attrs_out, skipped_out

class BatchUnitSelectorPanel(QWidget):
    """动态调度单元、Profile 排序与两级聚合树形选择面板。

    - ``unit_key == "user"``：单层用户列表（勾选 + 拖拽/上下移排序）。
    - ``unit_key != "user"``：默认折叠的两级树（聚合层三态联动 + 二级实际用户控制）。
    - 只读模式：锁定下拉、排序与勾选，但保留树的展开/折叠查看能力。
    """

    changed = pyqtSignal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        compact: bool = False,
    ) -> None:
        super().__init__(parent)
        self._compact = bool(compact)
        self._item: BatchConfigItem | None = None
        self._draft: BatchRunDraft = BatchRunDraft()
        self._users_dir: Path | None = None
        self._user_attrs: dict[str, dict[str, str]] = {}
        self._user_skipped_tasks: dict[str, set[str]] = {}
        self._checked_tasks: list[str] = []
        self._task_names: dict[str, str] = {}
        self._all_users: list[str] = []
        self._default_users: list[str] = []
        self._read_only: bool = False
        self._read_only_reason: str = ""
        self._has_select_user: bool = True
        self._resolved_users: dict[str, str] = {}
        self._resolved_user_set: set[str] = set()
        self._updating: bool = False
        self._sort_key_value: str = ""
        self._sort_key_btn: QPushButton | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self._unit_combo = AutoWidthComboBox(width_mode=ComboWidthMode.STRETCH)
        self._unit_combo.currentIndexChanged.connect(self._on_unit_combo_changed)
        self._sort_key_slot = QHBoxLayout()
        self._sort_key_slot.setContentsMargins(0, 0, 0, 0)

        self._sort_dir_combo = AutoWidthComboBox(width_mode=ComboWidthMode.FULL)
        self._sort_dir_combo.addItem(tr("升序"), "asc")
        self._sort_dir_combo.addItem(tr("降序"), "desc")
        fit_combo_popup_to_contents(self._sort_dir_combo)
        self._sort_dir_combo.currentIndexChanged.connect(self._on_sort_dir_changed)

        self._btn_sort = QPushButton(tr("排序"))
        apply_compact_button_style(self._btn_sort, variant="neutral")
        self._btn_sort.clicked.connect(self._on_sort_clicked)

        if self._compact:
            # 窄面板（左侧批量页）：三行两列表单，避免横向挤压重叠
            top_form = QFormLayout()
            top_form.setContentsMargins(0, 0, 0, 0)
            top_form.setHorizontalSpacing(8)
            top_form.setVerticalSpacing(6)
            top_form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
            top_form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            top_form.addRow(tr_label("调度单元"), self._unit_combo)
            top_form.addRow(tr_label("指定排序"), self._sort_key_slot)

            sort_action_row = QHBoxLayout()
            sort_action_row.setContentsMargins(0, 0, 0, 0)
            sort_action_row.setSpacing(6)
            sort_action_row.addWidget(self._sort_dir_combo)
            sort_action_row.addWidget(self._btn_sort)
            sort_action_row.addStretch(1)
            top_form.addRow("", sort_action_row)
            layout.addLayout(top_form)
        else:
            # 宽弹窗（任务调度插件）：单行紧凑展示
            top_row = QHBoxLayout()
            top_row.setContentsMargins(0, 0, 0, 0)
            top_row.setSpacing(6)
            top_row.addWidget(QLabel(tr_label("调度单元")))
            top_row.addWidget(self._unit_combo)
            top_row.addSpacing(8)
            top_row.addWidget(QLabel(tr_label("指定排序")))
            top_row.addLayout(self._sort_key_slot)
            top_row.addWidget(self._sort_dir_combo)
            top_row.addWidget(self._btn_sort)
            top_row.addStretch(1)
            layout.addLayout(top_row)

        self._lock_reason_label = QLabel("")
        self._lock_reason_label.setWordWrap(True)
        self._lock_reason_label.setVisible(False)
        layout.addWidget(self._lock_reason_label)

        self._summary_label = QLabel("")
        self._summary_label.setMinimumWidth(0)

        self._btn_expand = QPushButton(tr("展开全部"))
        self._btn_collapse = QPushButton(tr("折叠全部"))
        self._btn_up = QPushButton(tr("上移"))
        self._btn_down = QPushButton(tr("下移"))
        self._btn_all = QPushButton(tr("全选"))
        self._btn_none = QPushButton(tr("全不选"))
        apply_compact_button_style(
            self._btn_expand,
            self._btn_collapse,
            self._btn_up,
            self._btn_down,
            self._btn_all,
            self._btn_none,
            variant="neutral",
        )
        self._btn_expand.clicked.connect(self.expand_all)
        self._btn_collapse.clicked.connect(self.collapse_all)
        self._btn_up.clicked.connect(lambda: self._move_selected(-1))
        self._btn_down.clicked.connect(lambda: self._move_selected(1))
        self._btn_all.clicked.connect(lambda: self.set_all_checked(True))
        self._btn_none.clicked.connect(lambda: self.set_all_checked(False))

        if self._compact:
            layout.addWidget(self._summary_label)

            row1 = QHBoxLayout()
            row1.setContentsMargins(0, 0, 0, 0)
            row1.setSpacing(4)
            row1.addWidget(self._btn_all)
            row1.addWidget(self._btn_none)
            row1.addStretch(1)
            row1.addWidget(self._btn_up)
            row1.addWidget(self._btn_down)
            layout.addLayout(row1)

            row2 = QHBoxLayout()
            row2.setContentsMargins(0, 0, 0, 0)
            row2.setSpacing(4)
            row2.addWidget(self._btn_expand)
            row2.addWidget(self._btn_collapse)
            row2.addStretch(1)
            layout.addLayout(row2)
        else:
            action_row = QHBoxLayout()
            action_row.setContentsMargins(0, 0, 0, 0)
            action_row.setSpacing(6)
            action_row.addWidget(self._summary_label)
            action_row.addStretch(1)
            for btn in (
                self._btn_expand,
                self._btn_collapse,
                self._btn_up,
                self._btn_down,
                self._btn_all,
                self._btn_none,
            ):
                action_row.addWidget(btn)
            layout.addLayout(action_row)

        # ── 树形列表 ──
        self._tree = _UnitTreeWidget(self)
        strip_focus_rect(self._tree)
        self._tree.setColumnCount(2)
        self._tree.setHeaderLabels([tr("单元候选"), tr("执行顺序")])
        self._tree.setAlternatingRowColors(True)
        self._tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._tree.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        header = self._tree.header()
        if header is not None:
            header.setMinimumHeight(30)
            header.setMinimumSectionSize(48)
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
            header.setStretchLastSection(False)
        self._tree.setColumnWidth(1, _four_cjk_column_width(self._tree))
        self._tree.itemChanged.connect(self._on_item_changed)
        self._tree.order_changed.connect(self._on_tree_reordered)
        self._tree.range_check_requested.connect(self._apply_range_check)
        self._tree.itemSelectionChanged.connect(self._sync_move_buttons)
        self._tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._on_tree_context_menu)
        layout.addWidget(self._tree, 1)

    @property
    def tree(self) -> QTreeWidget:
        return self._tree

    @property
    def unit_combo(self) -> AutoWidthComboBox:
        return self._unit_combo

    def load(
        self,
        item: BatchConfigItem | None,
        draft: BatchRunDraft,
        *,
        users_dir: Path | None = None,
        user_attrs: dict[str, dict[str, str]] | None = None,
        read_only: bool = False,
        read_only_reason: str = "",
        resolved_users: dict[str, str] | None = None,
        plan_unit_key: str = "",
        plan_entries: list[str] | None = None,
        plan_candidate_users: list[str] | None = None,
        user_skipped_tasks: dict[str, list[str]] | None = None,
        checked_tasks: list[str] | None = None,
        task_names: dict[str, str] | None = None,
    ) -> None:
        """载入配置组与运行草稿并重建视图。"""
        self._item = item
        self._draft = draft
        self._users_dir = users_dir
        self._read_only = bool(read_only)
        self._read_only_reason = str(read_only_reason or "").strip()
        self._resolved_users = dict(resolved_users or {})
        self._resolved_user_set = {v for v in self._resolved_users.values() if v}

        if item is not None:
            base_users = list(item.usernames)
            default_users = list(item.default_usernames)
        elif plan_candidate_users is not None:
            base_users = list(plan_candidate_users)
            default_users = list(plan_candidate_users)
        elif plan_entries is not None and (plan_unit_key or draft.execution_unit_key) == "user":
            base_users = list(plan_entries)
            default_users = list(plan_entries)
        else:
            base_users = list(draft.users.order)
            default_users = list(draft.users.checked or base_users)

        self._all_users = list(dict.fromkeys(base_users))
        self._default_users = [u for u in default_users if u in set(self._all_users)]
        self._user_attrs, self._user_skipped_tasks = _collect_user_metadata(
            self._all_users,
            users_dir=users_dir,
            user_attrs=user_attrs,
            user_skipped_tasks=user_skipped_tasks,
        )
        self._checked_tasks = (
            list(checked_tasks) if checked_tasks is not None else list(draft.tasks.checked)
        )
        self._task_names = {str(k): str(v) for k, v in (task_names or {}).items()}

        # 协调 users 选择
        self._draft.users.reconcile(self._all_users, self._default_users)

        # 解析当前调度单元
        target_unit_key = str(
            plan_unit_key if (read_only and plan_unit_key) else (draft.execution_unit_key or "user")
        ).strip() or "user"
        has_select_user = bool(item is not None and str(item.workflows.select_user or "").strip())
        self._has_select_user = has_select_user
        if not read_only and target_unit_key != "user" and not has_select_user:
            target_unit_key = "user"
        self._draft.execution_unit_key = target_unit_key

        self._populate_unit_combo(target_unit_key, has_select_user=has_select_user)
        self._sort_key_value = str(draft.profile_sort_key or "")
        self._rebuild_sort_key_picker()
        self._sort_dir_combo.blockSignals(True)
        dir_idx = self._sort_dir_combo.findData(
            "desc" if draft.profile_sort_direction == "desc" else "asc"
        )
        self._sort_dir_combo.setCurrentIndex(dir_idx if dir_idx >= 0 else 0)
        self._sort_dir_combo.blockSignals(False)

        self._rebuild_tree(plan_entries=plan_entries if read_only else None)
        self._sync_controls_enabled()

    def _available_attr_keys(self) -> list[str]:
        keys: list[str] = []
        seen: set[str] = set()
        for attrs in self._user_attrs.values():
            for k, v in attrs.items():
                clean_k = str(k or "").strip()
                if clean_k and clean_k != "user" and str(v or "").strip() and clean_k not in seen:
                    seen.add(clean_k)
                    keys.append(clean_k)
        return keys

    def _populate_unit_combo(self, current_key: str, *, has_select_user: bool) -> None:
        self._unit_combo.blockSignals(True)
        self._unit_combo.clear()
        self._unit_combo.addItem(tr("用户名"), "user")
        keys = self._available_attr_keys()
        if current_key != "user" and current_key not in keys:
            keys.append(current_key)
        disabled_tip = tr("需在批量配置中配置「用户选择」工作流后才能按该属性调度")
        model = self._unit_combo.model()
        for k in keys:
            self._unit_combo.addItem(k, k)
            idx = self._unit_combo.count() - 1
            if not has_select_user and not self._read_only:
                item_getter = getattr(model, "item", None)
                model_item = item_getter(idx) if callable(item_getter) else None
                if model_item is not None:
                    model_item.setEnabled(False)
                self._unit_combo.setItemData(idx, disabled_tip, Qt.ItemDataRole.ToolTipRole)
        idx = self._unit_combo.findData(current_key)
        self._unit_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._unit_combo.blockSignals(False)

    def _rebuild_sort_key_picker(self) -> None:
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
            btn = QPushButton(tr("Profile 定义不可用"))
            btn.setEnabled(False)
            self._sort_key_btn = btn
            self._sort_key_slot.addWidget(btn)
            return

        def _remember(key: str) -> None:
            self._sort_key_value = key
            self._draft.profile_sort_key = key
            self.changed.emit()

        btn = create_profile_key_picker(
            config, all_keys, self._sort_key_value, _remember,
            empty_label=tr("不指定"),
        )
        btn.setEnabled(not self._read_only)
        self._sort_key_btn = btn
        self._sort_key_slot.addWidget(btn)

    def _sync_controls_enabled(self) -> None:
        is_attr = self.unit_key() != "user"
        self._unit_combo.setEnabled(not self._read_only)
        if self._sort_key_btn is not None:
            self._sort_key_btn.setEnabled(not self._read_only)
        self._sort_dir_combo.setEnabled(not self._read_only)
        self._btn_sort.setEnabled(not self._read_only)
        self._btn_sort.setVisible(not self._read_only)

        if self._read_only and self._read_only_reason:
            self._lock_reason_label.setText(self._read_only_reason)
            self._lock_reason_label.setVisible(True)
            self._unit_combo.setToolTip(self._read_only_reason)
            self._sort_dir_combo.setToolTip(self._read_only_reason)
            if self._sort_key_btn is not None:
                self._sort_key_btn.setToolTip(self._read_only_reason)
        else:
            self._lock_reason_label.setVisible(False)
            self._lock_reason_label.setText("")
            if not self._read_only and not self._has_select_user:
                self._unit_combo.setToolTip(
                    tr("按属性调度需先在「工具 → 批量配置」中配置「用户选择」工作流"),
                )
            else:
                self._unit_combo.setToolTip("")
            self._sort_dir_combo.setToolTip("")
            if self._sort_key_btn is not None:
                self._sort_key_btn.setToolTip("")

        self._btn_expand.setVisible(is_attr)
        self._btn_collapse.setVisible(is_attr)
        for btn in (self._btn_up, self._btn_down, self._btn_all, self._btn_none):
            btn.setVisible(not self._read_only)
        if self._read_only:
            self._tree.setDragDropMode(QAbstractItemView.DragDropMode.NoDragDrop)
        else:
            self._tree.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
            self._tree.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._sync_move_buttons()

    def _sync_move_buttons(self) -> None:
        if self._read_only:
            self._btn_up.setEnabled(False)
            self._btn_down.setEnabled(False)
            return
        selected = self._tree.selectedItems()
        if len(selected) != 1:
            self._btn_up.setEnabled(False)
            self._btn_down.setEnabled(False)
            return
        cur = selected[0]
        if cur.data(0, _ROLE_KIND) == "unassigned":
            self._btn_up.setEnabled(False)
            self._btn_down.setEnabled(False)
            return
        parent = cur.parent()
        if parent is None:
            idx = self._tree.indexOfTopLevelItem(cur)
            max_idx = self._movable_top_count() - 1
            self._btn_up.setEnabled(idx > 0)
            self._btn_down.setEnabled(0 <= idx < max_idx)
        else:
            idx = parent.indexOfChild(cur)
            self._btn_up.setEnabled(idx > 0)
            self._btn_down.setEnabled(0 <= idx < parent.childCount() - 1)

    def _movable_top_count(self) -> int:
        count = 0
        for i in range(self._tree.topLevelItemCount()):
            ti = self._tree.topLevelItem(i)
            if ti is not None and ti.data(0, _ROLE_KIND) != "unassigned":
                count += 1
        return count

    def _attr_groups(self, unit_key: str) -> tuple[list[str], dict[str, list[str]], list[str]]:
        """按 users 当前顺序构造聚合分组与未分配用户列表。"""
        groups: dict[str, list[str]] = {}
        unassigned: list[str] = []
        for uname in self._draft.users.order:
            val = str((self._user_attrs.get(uname) or {}).get(unit_key, "")).strip()
            if val:
                groups.setdefault(val, []).append(uname)
            else:
                unassigned.append(uname)
        return list(groups.keys()), groups, unassigned

    def _format_user_item_text(self, uname: str) -> tuple[str, str]:
        """返回用户行展示文本与 tooltip；若该用户跳过了当前已勾选任务则追加标注。"""
        skipped = self._user_skipped_tasks.get(uname)
        if not skipped or not self._checked_tasks:
            return uname, ""
        matched = [tid for tid in self._checked_tasks if tid in skipped]
        if not matched:
            return uname, ""
        labels = [self._task_names.get(tid) or tid for tid in matched]
        joined = "、".join(labels)
        return (
            f"{uname}{tr('（跳过任务：{tasks}）').format(tasks=joined)}",
            tr("跳过任务：{tasks}").format(tasks=joined),
        )

    def set_checked_tasks(
        self,
        task_ids: list[str],
        *,
        task_names: dict[str, str] | None = None,
    ) -> None:
        """动态更新当前已勾选任务，就地刷新树中用户行的跳过标注。"""
        self._checked_tasks = list(task_ids)
        if task_names is not None:
            self._task_names = {str(k): str(v) for k, v in task_names.items()}
        self._updating = True
        try:
            for i in range(self._tree.topLevelItemCount()):
                ti = self._tree.topLevelItem(i)
                if ti is None:
                    continue
                kind = ti.data(0, _ROLE_KIND)
                if kind == "user":
                    uname = str(ti.data(0, _ROLE_ID) or "")
                    text, tip = self._format_user_item_text(uname)
                    ti.setText(0, text)
                    ti.setToolTip(0, tip)
                elif kind == "group":
                    for j in range(ti.childCount()):
                        c = ti.child(j)
                        if c is None or c.data(0, _ROLE_KIND) != "user":
                            continue
                        uname = str(c.data(0, _ROLE_ID) or "")
                        text, tip = self._format_user_item_text(uname)
                        c.setText(0, text)
                        c.setToolTip(0, tip)
        finally:
            self._updating = False

    def _rebuild_tree(self, *, plan_entries: list[str] | None = None) -> None:
        unit_key = self.unit_key()
        row_h = _batch_list_row_height(self._tree)
        self._tree.reset_check_anchor()
        self._updating = True
        try:
            self._tree.clear()
            if unit_key == "user":
                self._tree.setRootIsDecorated(False)
                self._tree.setIndentation(0)
                header_item = self._tree.headerItem()
                if header_item is not None:
                    header_item.setText(0, tr("单元候选（用户名）"))
                checked_set = set(self._draft.users.checked)
                display_order = list(self._draft.users.order)
                if plan_entries is not None:
                    checked_set = set(plan_entries)
                    display_order = list(
                        dict.fromkeys([*plan_entries, *display_order])
                    )
                for uname in display_order:
                    text, tip = self._format_user_item_text(uname)
                    ti = QTreeWidgetItem([text, ""])
                    ti.setData(0, _ROLE_ID, uname)
                    ti.setData(0, _ROLE_KIND, "user")
                    if tip:
                        ti.setToolTip(0, tip)
                    flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                    if not self._read_only:
                        flags |= Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsDragEnabled
                    ti.setFlags(flags & ~Qt.ItemFlag.ItemIsDropEnabled)
                    ti.setCheckState(
                        0,
                        Qt.CheckState.Checked if uname in checked_set else Qt.CheckState.Unchecked,
                    )
                    ti.setSizeHint(0, QSize(0, row_h))
                    ti.setSizeHint(1, QSize(0, row_h))
                    ti.setTextAlignment(1, Qt.AlignmentFlag.AlignCenter)
                    self._tree.addTopLevelItem(ti)
            else:
                self._tree.setRootIsDecorated(True)
                self._tree.setIndentation(16)
                header_item = self._tree.headerItem()
                if header_item is not None:
                    header_item.setText(
                        0, tr("单元候选（{key}）").format(key=unit_key),
                    )
                candidates, groups, unassigned = self._attr_groups(unit_key)
                unit_sel = self._draft.entry_selection(unit_key)
                unit_sel.reconcile(candidates, candidates)

                user_checked = set(self._draft.users.checked)
                unit_checked = set(unit_sel.checked)
                if plan_entries is not None:
                    unit_checked = set(plan_entries)
                    ordered_groups = list(
                        dict.fromkeys([*plan_entries, *unit_sel.order])
                    )
                else:
                    ordered_groups = list(unit_sel.order)

                for gval in ordered_groups:
                    members = groups.get(gval, [])
                    if not members:
                        continue
                    parent_item = QTreeWidgetItem([gval, ""])
                    parent_item.setData(0, _ROLE_ID, gval)
                    parent_item.setData(0, _ROLE_KIND, "group")
                    p_flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                    if not self._read_only:
                        p_flags |= Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsDragEnabled
                    parent_item.setFlags(p_flags & ~Qt.ItemFlag.ItemIsDropEnabled)
                    parent_item.setSizeHint(0, QSize(0, row_h))
                    parent_item.setSizeHint(1, QSize(0, row_h))
                    parent_item.setTextAlignment(1, Qt.AlignmentFlag.AlignCenter)

                    group_active = gval in unit_checked
                    for uname in members:
                        text, tip = self._format_user_item_text(uname)
                        child = QTreeWidgetItem([text, ""])
                        child.setData(0, _ROLE_ID, uname)
                        child.setData(0, _ROLE_KIND, "user")
                        if tip:
                            child.setToolTip(0, tip)
                        c_flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                        if not self._read_only:
                            c_flags |= Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsDragEnabled
                        child.setFlags(c_flags & ~Qt.ItemFlag.ItemIsDropEnabled)
                        is_c_checked = group_active and (uname in user_checked)
                        child.setCheckState(
                            0, Qt.CheckState.Checked if is_c_checked else Qt.CheckState.Unchecked,
                        )
                        if uname in self._resolved_user_set:
                            child.setText(1, tr("已命中"))
                        child.setSizeHint(0, QSize(0, row_h))
                        child.setSizeHint(1, QSize(0, row_h))
                        child.setTextAlignment(1, Qt.AlignmentFlag.AlignCenter)
                        parent_item.addChild(child)

                    self._sync_parent_item_state(parent_item)
                    self._tree.addTopLevelItem(parent_item)
                    # 默认折叠
                    parent_item.setExpanded(False)

                if unassigned:
                    ua_item = QTreeWidgetItem([
                        tr("未分配 {key}（{count}）").format(key=unit_key, count=len(unassigned)),
                        "",
                    ])
                    ua_item.setData(0, _ROLE_ID, "")
                    ua_item.setData(0, _ROLE_KIND, "unassigned")
                    ua_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                    ua_item.setToolTip(
                        0,
                        tr("这些用户未设置「{key}」属性，不参与按该属性调度").format(key=unit_key),
                    )
                    for uname in unassigned:
                        child = QTreeWidgetItem([uname, ""])
                        child.setData(0, _ROLE_ID, uname)
                        child.setData(0, _ROLE_KIND, "unassigned")
                        child.setFlags(Qt.ItemFlag.ItemIsEnabled)
                        ua_item.addChild(child)
                    self._tree.addTopLevelItem(ua_item)
                    ua_item.setExpanded(False)

            self._refresh_order_column_and_summary()
        finally:
            self._updating = False

    def _sync_parent_item_state(self, parent_item: QTreeWidgetItem) -> None:
        """根据子节点勾选情况更新聚合父节点的文本、三态勾选与缓存状态。"""
        total = parent_item.childCount()
        checked_names: list[str] = []
        for i in range(total):
            c = parent_item.child(i)
            if c is not None and c.checkState(0) == Qt.CheckState.Checked:
                uname = str(c.data(0, _ROLE_ID) or c.text(0) or "")
                if uname:
                    checked_names.append(uname)
        checked = len(checked_names)
        gval = str(parent_item.data(0, _ROLE_ID) or "")
        if checked == 0:
            state = Qt.CheckState.Unchecked
        elif checked == total:
            state = Qt.CheckState.Checked
        else:
            state = Qt.CheckState.PartiallyChecked
        parent_item.setCheckState(0, state)
        parent_item.setData(0, _ROLE_PREV_STATE, state.value)
        base_text = tr("{name}（{checked}/{total} 用户）").format(
            name=gval, checked=checked, total=total,
        )
        if checked_names:
            preview = ",".join(checked_names[:6]) + (
                ",..." if len(checked_names) > 6 else ""
            )
            parent_item.setText(0, f"{base_text} [{preview}]")
            parent_item.setToolTip(0, ", ".join(checked_names))
        else:
            parent_item.setText(0, base_text)
            parent_item.setToolTip(0, "")

    def _refresh_order_column_and_summary(self) -> None:
        unit_key = self.unit_key()
        if unit_key == "user":
            total_users = self._tree.topLevelItemCount()
            checked_users = 0
            order_idx = 1
            for i in range(total_users):
                ti = self._tree.topLevelItem(i)
                if ti is None:
                    continue
                if ti.checkState(0) == Qt.CheckState.Checked:
                    ti.setText(1, str(order_idx))
                    order_idx += 1
                    checked_users += 1
                else:
                    ti.setText(1, "")
            self._summary_label.setText(
                tr("已选 {checked}/{total} 用户").format(
                    checked=checked_users, total=total_users,
                )
            )
            return

        total_groups = 0
        checked_groups = 0
        total_users = 0
        checked_users = 0
        order_idx = 1
        for i in range(self._tree.topLevelItemCount()):
            ti = self._tree.topLevelItem(i)
            if ti is None or ti.data(0, _ROLE_KIND) == "unassigned":
                continue
            total_groups += 1
            c_cnt = ti.childCount()
            total_users += c_cnt
            c_checked = sum(
                1
                for j in range(c_cnt)
                if (c := ti.child(j)) is not None
                and c.checkState(0) == Qt.CheckState.Checked
            )
            checked_users += c_checked
            if ti.checkState(0) != Qt.CheckState.Unchecked and c_checked > 0:
                ti.setText(1, str(order_idx))
                order_idx += 1
                checked_groups += 1
            else:
                ti.setText(1, "")
        self._summary_label.setText(
            tr("已选 {cg}/{tg} 单元 · {cu}/{tu} 用户").format(
                cg=checked_groups, tg=total_groups, cu=checked_users, tu=total_users,
            )
        )

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self._updating or column != 0 or self._read_only:
            return
        kind = item.data(0, _ROLE_KIND)
        self._updating = True
        try:
            if kind == "group":
                prev_raw = item.data(0, _ROLE_PREV_STATE)
                prev_state = Qt.CheckState(prev_raw) if prev_raw is not None else Qt.CheckState.Unchecked
                target = (
                    Qt.CheckState.Unchecked
                    if prev_state == Qt.CheckState.Checked
                    else Qt.CheckState.Checked
                )
                for i in range(item.childCount()):
                    child = item.child(i)
                    if child is not None:
                        child.setCheckState(0, target)
                self._sync_parent_item_state(item)
            elif kind == "user":
                parent_item = item.parent()
                if parent_item is not None:
                    self._sync_parent_item_state(parent_item)
            self._refresh_order_column_and_summary()
        finally:
            self._updating = False
        self._sync_draft_from_tree()
        self.changed.emit()

    def _on_tree_reordered(self) -> None:
        self._updating = True
        try:
            self._refresh_order_column_and_summary()
        finally:
            self._updating = False
        self._sync_draft_from_tree()
        self._sync_move_buttons()
        self.changed.emit()

    def _sync_draft_from_tree(self) -> None:
        unit_key = self.unit_key()
        self._draft.execution_unit_key = unit_key
        if unit_key == "user":
            order: list[str] = []
            checked: list[str] = []
            for i in range(self._tree.topLevelItemCount()):
                ti = self._tree.topLevelItem(i)
                if ti is None:
                    continue
                uname = str(ti.data(0, _ROLE_ID) or "")
                if not uname:
                    continue
                order.append(uname)
                if ti.checkState(0) == Qt.CheckState.Checked:
                    checked.append(uname)
            self._draft.users = BatchSelection(order=order, checked=checked)
            return

        unit_order: list[str] = []
        unit_checked: list[str] = []
        user_order: list[str] = []
        user_checked: list[str] = []
        for i in range(self._tree.topLevelItemCount()):
            ti = self._tree.topLevelItem(i)
            if ti is None:
                continue
            kind = ti.data(0, _ROLE_KIND)
            if kind == "unassigned":
                for j in range(ti.childCount()):
                    c = ti.child(j)
                    if c is not None:
                        uname = str(c.data(0, _ROLE_ID) or "")
                        if uname and uname not in user_order:
                            user_order.append(uname)
                continue
            gval = str(ti.data(0, _ROLE_ID) or "")
            if not gval:
                continue
            unit_order.append(gval)
            group_has_checked = False
            for j in range(ti.childCount()):
                c = ti.child(j)
                if c is None:
                    continue
                uname = str(c.data(0, _ROLE_ID) or "")
                if not uname:
                    continue
                if uname not in user_order:
                    user_order.append(uname)
                if c.checkState(0) == Qt.CheckState.Checked:
                    user_checked.append(uname)
                    group_has_checked = True
            if group_has_checked:
                unit_checked.append(gval)
        for uname in self._all_users:
            if uname not in user_order:
                user_order.append(uname)
        self._draft.units[unit_key] = BatchSelection(order=unit_order, checked=unit_checked)
        self._draft.users = BatchSelection(order=user_order, checked=user_checked)

    def _apply_range_check(
        self,
        anchor_item: QTreeWidgetItem,
        target_item: QTreeWidgetItem,
        target_value: int,
    ) -> None:
        """Shift 区间勾选：把同父级闭区间统一设为目标状态，只写一次草稿。"""
        if self._read_only:
            return
        parent = anchor_item.parent()
        if parent is not target_item.parent():
            return
        if parent is None:
            start = self._tree.indexOfTopLevelItem(anchor_item)
            end = self._tree.indexOfTopLevelItem(target_item)
            if start < 0 or end < 0:
                return
            siblings = [
                self._tree.topLevelItem(i)
                for i in range(min(start, end), max(start, end) + 1)
            ]
        else:
            start = parent.indexOfChild(anchor_item)
            end = parent.indexOfChild(target_item)
            if start < 0 or end < 0:
                return
            siblings = [
                parent.child(i)
                for i in range(min(start, end), max(start, end) + 1)
            ]

        target_state = Qt.CheckState(target_value)
        self._updating = True
        try:
            for item in siblings:
                if item is None or item.data(0, _ROLE_KIND) == "unassigned":
                    continue
                if item.childCount() > 0:
                    for j in range(item.childCount()):
                        c = item.child(j)
                        if c is not None:
                            c.setCheckState(0, target_state)
                    self._sync_parent_item_state(item)
                else:
                    item.setCheckState(0, target_state)
            if parent is not None:
                self._sync_parent_item_state(parent)
            self._refresh_order_column_and_summary()
        finally:
            self._updating = False
        self._sync_draft_from_tree()
        self.changed.emit()

    def _profile_sort_menu_status(self) -> tuple[bool, str]:
        """实时判定右键「指定顺序排序」是否可用，返回 (enabled, reason)。"""
        if not self._sort_key_value:
            return False, ""
        try:
            from ...core.profile.schema import get_profile_config

            exists = get_profile_config().get_key(self._sort_key_value) is not None
        except (OSError, ValueError) as exc:
            logger.warning(f"读取 Profile 定义失败，指定排序不可用: {exc}")
            exists = False
        if not exists:
            return False, tr("Profile 定义已不存在")
        return True, ""

    def _build_context_menu(self) -> QMenu | None:
        """构建单元树右键菜单（恢复默认顺序、随机打乱、反选、指定排序、展开/折叠）。"""
        menu = QMenu(self)
        movable = self._movable_top_count()
        is_attr = self.unit_key() != "user"

        if not self._read_only:
            act_restore = QAction(tr("恢复默认顺序"), menu)
            act_restore.setEnabled(movable > 0)
            act_restore.triggered.connect(lambda _c=False: self.restore_defaults())
            menu.addAction(act_restore)

            act_shuffle = QAction(tr("随机打乱顺序"), menu)
            act_shuffle.setEnabled(movable > 1)
            act_shuffle.triggered.connect(lambda _c=False: self.shuffle_order())
            menu.addAction(act_shuffle)

            act_invert = QAction(tr("反选"), menu)
            act_invert.setEnabled(movable > 0)
            act_invert.triggered.connect(lambda _c=False: self.invert_checks())
            menu.addAction(act_invert)

            if self._sort_key_value:
                enabled, reason = self._profile_sort_menu_status()
                text = tr("指定顺序排序")
                if reason:
                    text += f"（{reason}）"
                act_profile = QAction(text, menu)
                act_profile.setEnabled(movable > 0 and enabled)
                if reason:
                    act_profile.setToolTip(reason)
                    menu.setToolTipsVisible(True)
                act_profile.triggered.connect(lambda _c=False: self.sort_by_profile())
                menu.addAction(act_profile)

        if is_attr and self._tree.topLevelItemCount() > 0:
            if menu.actions():
                menu.addSeparator()
            act_expand = QAction(tr("展开全部"), menu)
            act_expand.triggered.connect(lambda _c=False: self.expand_all())
            menu.addAction(act_expand)

            act_collapse = QAction(tr("折叠全部"), menu)
            act_collapse.triggered.connect(lambda _c=False: self.collapse_all())
            menu.addAction(act_collapse)

        return menu if menu.actions() else None

    def _on_tree_context_menu(self, pos: QPoint) -> None:
        menu = self._build_context_menu()
        if menu is None:
            return
        viewport = self._tree.viewport()
        target = viewport if viewport is not None else self._tree
        menu.exec(target.mapToGlobal(pos))

    def _on_unit_combo_changed(self, _index: int) -> None:
        new_key = str(self._unit_combo.currentData() or "user").strip() or "user"
        if new_key == self._draft.execution_unit_key:
            return
        self._draft.execution_unit_key = new_key
        self._rebuild_tree()
        self._sync_controls_enabled()
        self._sync_draft_from_tree()
        self.changed.emit()

    def _on_sort_dir_changed(self, _index: int) -> None:
        self._draft.profile_sort_direction = str(self._sort_dir_combo.currentData() or "asc")
        self.changed.emit()

    def _on_sort_clicked(self) -> None:
        self.sort_by_profile()

    def _move_selected(self, delta: int) -> None:
        if self._read_only:
            return
        selected = self._tree.selectedItems()
        if len(selected) != 1:
            return
        cur = selected[0]
        if cur.data(0, _ROLE_KIND) == "unassigned":
            return
        parent = cur.parent()
        if parent is None:
            idx = self._tree.indexOfTopLevelItem(cur)
            target = idx + delta
            if target < 0 or target >= self._movable_top_count():
                return
            was_expanded = cur.isExpanded()
            taken = self._tree.takeTopLevelItem(idx)
            if taken is not None:
                self._tree.insertTopLevelItem(target, taken)
                taken.setExpanded(was_expanded)
                self._tree.setCurrentItem(taken)
        else:
            idx = parent.indexOfChild(cur)
            target = idx + delta
            if target < 0 or target >= parent.childCount():
                return
            taken = parent.takeChild(idx)
            if taken is not None:
                parent.insertChild(target, taken)
                self._tree.setCurrentItem(taken)
        self._on_tree_reordered()

    def expand_all(self) -> None:
        self._tree.expandAll()

    def collapse_all(self) -> None:
        self._tree.collapseAll()

    def set_all_checked(self, checked: bool) -> None:
        if self._read_only:
            return
        target = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._updating = True
        try:
            for i in range(self._tree.topLevelItemCount()):
                ti = self._tree.topLevelItem(i)
                if ti is None or ti.data(0, _ROLE_KIND) == "unassigned":
                    continue
                if ti.childCount() > 0:
                    for j in range(ti.childCount()):
                        c = ti.child(j)
                        if c is not None:
                            c.setCheckState(0, target)
                    self._sync_parent_item_state(ti)
                else:
                    ti.setCheckState(0, target)
            self._refresh_order_column_and_summary()
        finally:
            self._updating = False
        self._sync_draft_from_tree()
        self.changed.emit()

    def invert_checks(self) -> None:
        if self._read_only:
            return
        self._updating = True
        try:
            for i in range(self._tree.topLevelItemCount()):
                ti = self._tree.topLevelItem(i)
                if ti is None or ti.data(0, _ROLE_KIND) == "unassigned":
                    continue
                if ti.childCount() > 0:
                    for j in range(ti.childCount()):
                        c = ti.child(j)
                        if c is not None:
                            c.setCheckState(
                                0,
                                Qt.CheckState.Unchecked
                                if c.checkState(0) == Qt.CheckState.Checked
                                else Qt.CheckState.Checked,
                            )
                    self._sync_parent_item_state(ti)
                else:
                    ti.setCheckState(
                        0,
                        Qt.CheckState.Unchecked
                        if ti.checkState(0) == Qt.CheckState.Checked
                        else Qt.CheckState.Checked,
                    )
            self._refresh_order_column_and_summary()
        finally:
            self._updating = False
        self._sync_draft_from_tree()
        self.changed.emit()

    def shuffle_order(self) -> None:
        if self._read_only:
            return
        unit_key = self.unit_key()
        if unit_key == "user":
            order = list(self._draft.users.order)
            random.shuffle(order)
            self._draft.users.order = order
            self._draft.users.checked = self._draft.users.execution_order()
        else:
            sel = self._draft.entry_selection(unit_key)
            order = list(sel.order)
            random.shuffle(order)
            sel.order = order
            sel.checked = sel.execution_order()
        self._rebuild_tree()
        self._sync_draft_from_tree()
        self.changed.emit()

    def sort_by_profile(self) -> tuple[int, int]:
        """按指定 Profile 键对当前用户排序，返回 (总用户数, 缺失值数)。"""
        if self._read_only or not self._sort_key_value:
            return 0, 0
        direction = str(self._sort_dir_combo.currentData() or "asc")
        order = list(self._draft.users.order)
        if not order:
            return 0, 0
        try:
            sorted_order, missing = profile_user_order(
                order, self._sort_key_value, direction,
            )
        except ValueError as exc:
            logger.warning(f"按 Profile 排序失败: {exc}")
            return 0, 0
        self._draft.users.order = sorted_order
        self._draft.users.checked = self._draft.users.execution_order()
        self._rebuild_tree()
        self._sync_draft_from_tree()
        self.changed.emit()
        return len(sorted_order), missing

    def restore_defaults(self) -> None:
        if self._read_only:
            return
        self._draft.users = BatchSelection.from_defaults(
            self._all_users, self._default_users,
        )
        unit_key = self.unit_key()
        if unit_key != "user":
            candidates, _groups, _ua = self._attr_groups(unit_key)
            self._draft.units[unit_key] = BatchSelection.from_defaults(
                candidates, candidates,
            )
        self._rebuild_tree()
        self._sync_draft_from_tree()
        self.changed.emit()

    def unit_key(self) -> str:
        return str(self._unit_combo.currentData() or self._draft.execution_unit_key or "user").strip() or "user"

    def checked_entries(self) -> list[str]:
        unit_key = self.unit_key()
        if unit_key == "user":
            return self._draft.users.execution_order()
        return self._draft.entry_selection(unit_key).execution_order()

    def checked_usernames(self) -> list[str]:
        return self._draft.users.execution_order()

    def user_selection(self) -> BatchSelection:
        return BatchSelection(
            order=list(self._draft.users.order),
            checked=list(self._draft.users.checked),
        )

    def unit_selection(self) -> BatchSelection:
        unit_key = self.unit_key()
        if unit_key == "user":
            return self.user_selection()
        sel = self._draft.entry_selection(unit_key)
        return BatchSelection(order=list(sel.order), checked=list(sel.checked))

    def profile_sort(self) -> tuple[str, str]:
        return (
            self._sort_key_value,
            str(self._sort_dir_combo.currentData() or "asc"),
        )

    def apply_to_draft(self, draft: BatchRunDraft) -> None:
        if not self._read_only:
            self._sync_draft_from_tree()
        unit_key = self.unit_key()
        draft.execution_unit_key = unit_key
        draft.users = self.user_selection()
        if unit_key != "user":
            draft.units[unit_key] = self.unit_selection()
        sort_key, sort_dir = self.profile_sort()
        draft.profile_sort_key = sort_key
        draft.profile_sort_direction = sort_dir
