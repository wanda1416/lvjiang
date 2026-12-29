"""场景选择下拉框 helper - 供编辑弹窗做跨场景迁移、视图归属使用"""

from PyQt6.QtCore import QRect, QRectF, QSize, Qt
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionButton,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from lvjiang.ui.widgets.combo_box import AutoWidthComboBox

from ...core.scene.definition import BASE_VIEW_KEY
from ...core.scene.definition_models import PointDef, RegionDef
from ...core.scene.registry import get_registry, get_scene_views, is_view_visible
from ...i18n import tr, tr_label
from ..widgets.button_styles import apply_button_style
from ..widgets.theme import current_tokens
from .task_package_ops import bind_package_scope


def add_scene_combo_row(form: QFormLayout, current_scene_key: str) -> QComboBox:
    """向表单添加「场景」下拉框行，返回该下拉框

    条目显示 `场景名 (key)`，userData 存 scene_key，默认选中当前场景。
    """
    combo = AutoWidthComboBox()
    registry = get_registry()
    for key, scene in registry.all_scenes().items():
        combo.addItem(f"{scene.name} ({key})", userData=key)
        if key == current_scene_key:
            combo.setCurrentIndex(combo.count() - 1)
    form.addRow(tr_label('场景'), combo)
    return combo


def add_view_combo_row(
    form: QFormLayout, scene_key: str, selected_view: str
) -> QComboBox | None:
    """多视图场景才添加「视图」下拉框行，否则返回 None

    条目显示视图名，userData 存 view key（基底视图为 BASE_VIEW_KEY）。
    selected_view 空视为基底。
    """
    combo = AutoWidthComboBox()
    _populate_view_combo(combo, scene_key, selected_view)
    form.addRow(tr_label('视图'), combo)
    return combo


def _populate_view_combo(combo: QComboBox, scene_key: str, selected_view: str):
    """填充视图下拉框：无多视图则清空并禁用"""
    combo.blockSignals(True)
    combo.clear()
    views = get_scene_views(scene_key)
    if not views:
        combo.addItem(tr("单视图"), userData="")
        combo.setEnabled(False)
    else:
        combo.setEnabled(True)
        for v in views:
            combo.addItem(v.name, userData=v.key)
            is_base = v.key == BASE_VIEW_KEY
            if v.key == selected_view or (not selected_view and is_base):
                combo.setCurrentIndex(combo.count() - 1)
    combo.blockSignals(False)


def connect_scene_view_sync(scene_combo: QComboBox, view_combo: QComboBox | None):
    """连接场景切换信号，同步更新视图下拉框"""
    if view_combo is None:
        return

    def _on_scene_changed(index: int):
        new_scene_key = scene_combo.currentData()
        if new_scene_key:
            _populate_view_combo(view_combo, new_scene_key, "")

    scene_combo.currentIndexChanged.connect(_on_scene_changed)


def combo_view_value(combo: QComboBox | None, fallback: str) -> str:
    """从视图下拉框取归属视图 key（基底归一化为空串），无下拉框时用 fallback"""
    if combo is None:
        view = fallback
    else:
        view = combo.currentData() or ""
    return "" if view == BASE_VIEW_KEY else view


# ─── 多视图归属 ──────────────────────────────────────────

class ViewChecklist(QListWidget):
    """归属视图多选清单。

    同一个按钮出现在多个视图是常态（``close_btn`` 在结果视图和返还视图都在）。
    坐标只有一份、跟布局走，所以多归属不影响坐标，只影响编辑器里哪个视图下
    看得见它。
    """

    def __init__(self, scene_key: str, selected: list[str] | None = None,
                 parent=None):
        super().__init__(parent)
        self.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.setMaximumHeight(120)
        self.repopulate(scene_key, selected or [])

    def repopulate(self, scene_key: str, selected: list[str]) -> None:
        self.clear()
        views = get_scene_views(scene_key)
        self._multi = bool(views)
        if not views:
            item = QListWidgetItem(tr("单视图"))
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.addItem(item)
            self.setEnabled(False)
            return
        self.setEnabled(True)
        chosen = {v or BASE_VIEW_KEY for v in selected} or {BASE_VIEW_KEY}
        for v in views:
            item = QListWidgetItem(v.name)
            item.setData(Qt.ItemDataRole.UserRole, v.key)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if v.key in chosen
                               else Qt.CheckState.Unchecked)
            self.addItem(item)

    def values(self) -> list[str]:
        """选中的视图 key 列表；未开启多视图返回空列表（= 基底）。"""
        if not getattr(self, "_multi", False):
            return []
        out = []
        for i in range(self.count()):
            item = self.item(i)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                out.append(str(item.data(Qt.ItemDataRole.UserRole)))
        return out


def add_views_checklist_row(
    form: QFormLayout, scene_key: str, selected: list[str],
) -> ViewChecklist:
    """向表单添加「视图」多选行。"""
    widget = ViewChecklist(scene_key, selected)
    form.addRow(tr_label('视图'), widget)
    return widget


def connect_scene_views_sync(scene_combo: QComboBox,
                             checklist: ViewChecklist | None) -> None:
    """场景切换时重填视图清单（跨场景迁移会换一套视图）。"""
    if checklist is None:
        return

    def _on_scene_changed(_index: int):
        new_scene_key = scene_combo.currentData()
        if new_scene_key:
            checklist.repopulate(new_scene_key, [])

    scene_combo.currentIndexChanged.connect(_on_scene_changed)


def checklist_views_value(checklist: ViewChecklist | None,
                          fallback: str) -> list[str]:
    """取归属视图列表；无清单或一个都没勾时退回 fallback。

    一个都不勾等于"哪个视图下都看不见"，那是误操作而不是意图，所以退回。
    """
    if checklist is None:
        return [fallback] if fallback else []
    values = checklist.values()
    if values:
        return values
    return [fallback] if fallback else []


# ─── 跨场景 area 引用 ───────────────────────────────────

class _SceneAreaItemDelegate(QStyledItemDelegate):
    """引用场景 area 的可勾选圆角卡片委托。"""

    _ROW_HEIGHT = 42
    _NAME_ROLE = Qt.ItemDataRole.UserRole + 1
    _KEY_ROLE = Qt.ItemDataRole.UserRole + 2
    _IS_REGION_ROLE = Qt.ItemDataRole.UserRole + 3

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:  # noqa: N802
        return QSize(0, self._ROW_HEIGHT)

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index) -> None:  # noqa: N802
        if painter is None:
            return
        name = index.data(self._NAME_ROLE)
        if name is None:
            super().paint(painter, option, index)
            return

        t = current_tokens()
        key_text = str(index.data(self._KEY_ROLE) or "")
        is_region = bool(index.data(self._IS_REGION_ROLE))
        checked = index.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        card = QRectF(option.rect.adjusted(2, 2, -2, -2))
        if checked:
            fill = QColor(t.accent)
            fill.setAlpha(20 if not t.is_dark else 38)
            border_color = QColor(t.accent)
            border_color.setAlpha(150)
            border_width = 1.2
        elif hovered:
            fill = QColor(t.surface_hover)
            border_color = QColor(t.border_strong)
            border_width = 1.0
        else:
            fill = QColor(t.surface)
            border_color = QColor(t.border)
            border_color.setAlpha(140)
            border_width = 1.0

        painter.setPen(QPen(border_color, border_width))
        painter.setBrush(fill)
        painter.drawRoundedRect(card, 6.0, 6.0)

        inner = option.rect.adjusted(12, 0, -12, 0)
        style = option.widget.style() if option.widget is not None else None
        box_opt = QStyleOptionButton()
        box_opt.state = QStyle.StateFlag.State_Enabled
        box_opt.state |= (
            QStyle.StateFlag.State_On if checked else QStyle.StateFlag.State_Off
        )
        cb_w = style.pixelMetric(QStyle.PixelMetric.PM_IndicatorWidth, box_opt, option.widget) if style else 16
        cb_h = style.pixelMetric(QStyle.PixelMetric.PM_IndicatorHeight, box_opt, option.widget) if style else 16
        cb_y = inner.top() + (inner.height() - cb_h) // 2
        box_opt.rect = QRect(inner.left(), cb_y, cb_w, cb_h)
        if style is not None:
            style.drawPrimitive(
                QStyle.PrimitiveElement.PE_IndicatorCheckBox, box_opt, painter, option.widget
            )

        left_edge = inner.left() + cb_w + 10
        kind_text = tr("区域") if is_region else tr("坐标")
        pill_font = QFont(option.font)
        pill_font.setPointSizeF(8.5)
        pill_fm = QFontMetrics(pill_font)
        pill_w = pill_fm.horizontalAdvance(kind_text) + 12
        pill_h = 20
        pill_rect = QRectF(left_edge, inner.top() + (inner.height() - pill_h) // 2, pill_w, pill_h)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(t.info_surface if is_region else t.surface_alt))
        painter.drawRoundedRect(pill_rect, 4.0, 4.0)
        painter.setFont(pill_font)
        painter.setPen(QColor(t.info if is_region else t.text_muted))
        painter.drawText(pill_rect, int(Qt.AlignmentFlag.AlignCenter), kind_text)
        left_edge += pill_w + 8

        key_font = QFont(option.font)
        key_font.setPointSizeF(8.5)
        key_fm = QFontMetrics(key_font)
        avail = max(80, inner.right() - left_edge)
        max_key_w = min(int(avail * 0.48), key_fm.horizontalAdvance(key_text)) if key_text else 0
        elided_key = key_fm.elidedText(key_text, Qt.TextElideMode.ElideRight, max_key_w) if max_key_w else ""
        right_edge = inner.right()
        if elided_key:
            key_rect = QRect(right_edge - max_key_w, inner.top(), max_key_w, inner.height())
            painter.setFont(key_font)
            painter.setPen(QColor(t.text_muted))
            painter.drawText(
                key_rect,
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                elided_key,
            )
            right_edge = key_rect.left() - 10

        name_font = QFont(option.font)
        name_font.setPointSizeF(9.5)
        if checked:
            name_font.setWeight(QFont.Weight.Medium)
        name_fm = QFontMetrics(name_font)
        name_w = max(40, right_edge - left_edge)
        elided_name = name_fm.elidedText(str(name), Qt.TextElideMode.ElideRight, name_w)
        painter.setFont(name_font)
        painter.setPen(QColor(t.text))
        painter.drawText(
            QRect(left_edge, inner.top(), name_w, inner.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided_name,
        )
        painter.restore()


class SceneAreaReferenceBatchPicker(QWidget):
    """引用来源：分组 + 场景 + 视图筛选，下方列表多选。

    一次要引十几个 area 是常态（通用控件、公共弹窗），一条一条开对话框
    不现实。所以筛选与选取分开：上面三个下拉只管**缩小范围**，下面的
    列表才是选取，勾几个就一次加几个。

    列表里区域和坐标混排——它们本质都是 area，``add_scene_reference``
    也一视同仁，按类型拆成两处只会让人来回切。
    """

    def __init__(self, current_scene: str, taken_keys: set[str], parent=None):
        super().__init__(parent)
        self._registry = get_registry()
        self._taken = taken_keys
        self._current_scene = current_scene
        self._scenes = self._collect_scenes()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        filters = QHBoxLayout()
        self.group = AutoWidthComboBox()
        self.scene = AutoWidthComboBox()
        self.view = AutoWidthComboBox()
        self.group.setToolTip(tr("分组"))
        self.scene.setToolTip(tr("场景"))
        self.view.setToolTip(tr("视图"))
        for widget, stretch in ((self.group, 2), (self.scene, 3), (self.view, 2)):
            filters.addWidget(widget, stretch)
        layout.addLayout(filters)

        self.items = QListWidget()
        self.items.setItemDelegate(_SceneAreaItemDelegate(self.items))
        self.items.setFrameShape(QFrame.Shape.NoFrame)
        self.items.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.items.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.items.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.items.setMouseTracking(True)
        self.items.setSpacing(2)
        self.items.setStyleSheet(
            "QListWidget { background: transparent; border: none; outline: none; }"
            "QListWidget::item { background: transparent; border: none; padding: 0px; }"
            "QListWidget::item:selected { background: transparent; }"
            "QListWidget::item:hover { background: transparent; }"
        )
        self.items.setMinimumHeight(240)
        self.items.itemClicked.connect(self._toggle_item)
        layout.addWidget(self.items, 1)

        self._summary = QLabel()
        self._summary.setStyleSheet("color: palette(mid); font-size: 11px;")
        row = QHBoxLayout()
        btn_all = QPushButton(tr("全选"))
        btn_none = QPushButton(tr("全不选"))
        for button, checked in ((btn_all, True), (btn_none, False)):
            apply_button_style(button)
            button.clicked.connect(lambda _c, v=checked: self._set_all(v))
            row.addWidget(button)
        row.addWidget(self._summary, 1)
        layout.addLayout(row)

        for group_key, group_name in self._registry.get_groups():
            if any(scene_key in self._scenes for scene_key in
                   self._registry.get_group_scenes(group_key)):
                self.group.addItem(group_name, userData=group_key)
        self.group.currentIndexChanged.connect(self._on_group_changed)
        self.scene.currentIndexChanged.connect(self._on_scene_changed)
        self.view.currentIndexChanged.connect(self._fill_items)
        self.items.itemChanged.connect(lambda _item: self._refresh_summary())
        self._on_group_changed(self.group.currentIndex())

    def _collect_scenes(self) -> dict[str, list]:
        """候选场景 → 可引用的 area 列表（区域在前，坐标在后）。

        同名 key 会与本场景定义抢命名空间，直接不给选——引用项的 key 恒等于
        源实体 key，改不了。
        """
        visible = {
            scene_key
            for group_key, _name in self._registry.get_groups()
            for scene_key in self._registry.get_group_scenes(group_key)
        }
        found: dict[str, list] = {}
        for scene_key, scene in self._registry.all_scenes().items():
            if (scene_key not in visible or scene_key == self._current_scene
                    or scene.is_subscene):
                continue
            candidates: list[RegionDef | PointDef] = [*scene.regions, *scene.points]
            areas = [item for item in candidates if item.key not in self._taken]
            if areas:
                found[scene_key] = areas
        return found

    @property
    def has_candidates(self) -> bool:
        return bool(self._scenes)

    def _on_group_changed(self, _index: int) -> None:
        self.scene.blockSignals(True)
        self.scene.clear()
        for scene_key in self._registry.get_group_scenes(self.group.currentData()):
            if scene_key not in self._scenes:
                continue
            scene = self._registry.get_scene(scene_key)
            if scene is None:
                continue
            self.scene.addItem(scene.name, userData=scene_key)
            self.scene.setItemData(self.scene.count() - 1, scene_key,
                                   Qt.ItemDataRole.ToolTipRole)
        self.scene.blockSignals(False)
        self._on_scene_changed(self.scene.currentIndex())

    def _on_scene_changed(self, _index: int) -> None:
        """换场景要重填视图下拉：每个场景有自己的一套视图。"""
        self.view.blockSignals(True)
        self.view.clear()
        self.view.addItem(tr("全部视图"), userData="")
        scene_key = self.scene.currentData()
        views = get_scene_views(scene_key) if scene_key else []
        for view in views:
            self.view.addItem(view.name, userData=view.key)
        self.view.setEnabled(bool(views))
        self.view.blockSignals(False)
        self._fill_items()

    def _fill_items(self) -> None:
        self.items.blockSignals(True)
        self.items.clear()
        scene_key = self.scene.currentData()
        current_view = str(self.view.currentData() or "")
        for area in self._scenes.get(scene_key, []):
            if not is_view_visible(area.views, current_view):
                continue
            is_region = hasattr(area, "is_clickable")
            item = QListWidgetItem(area.name)
            item.setData(Qt.ItemDataRole.UserRole, (scene_key, area.key))
            item.setData(_SceneAreaItemDelegate._NAME_ROLE, area.name)
            item.setData(_SceneAreaItemDelegate._KEY_ROLE, area.key)
            item.setData(_SceneAreaItemDelegate._IS_REGION_ROLE, is_region)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            item.setToolTip(f"{scene_key}.{area.key}")
            self.items.addItem(item)
        self.items.blockSignals(False)
        self._refresh_summary()

    def _toggle_item(self, item: QListWidgetItem) -> None:
        new_state = (
            Qt.CheckState.Unchecked
            if item.checkState() == Qt.CheckState.Checked
            else Qt.CheckState.Checked
        )
        item.setCheckState(new_state)

    def _set_all(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.items.blockSignals(True)
        for index in range(self.items.count()):
            item = self.items.item(index)
            if item is not None:
                item.setCheckState(state)
        self.items.blockSignals(False)
        self._refresh_summary()

    def _refresh_summary(self) -> None:
        total = self.items.count()
        if not total:
            self._summary.setText(tr("该场景在此视图下没有可引用的 area"))
            return
        self._summary.setText(
            tr("已选 {n}/{total}").format(n=len(self.values()), total=total))

    def values(self) -> list[tuple[str, str]]:
        """勾选的 (场景 key, 实体 key) 列表，按列表顺序。"""
        chosen = []
        for index in range(self.items.count()):
            item = self.items.item(index)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                scene_key, entity = item.data(Qt.ItemDataRole.UserRole)
                chosen.append((str(scene_key), str(entity)))
        return chosen


def prompt_scene_area_references(
    parent, scene_key: str, current_view: str, taken_keys: set[str],
    *, title: str,
) -> list[tuple[str, str, list[str]]]:
    """弹出引用选择对话框，返回 (源场景, 实体, 归属视图) 列表。

    取消或没勾任何一项都返回空列表。归属视图对本次选中的全部条目共用——
    一次引十几个 area 时它们几乎总是落在同一个视图，逐条问反而更烦；个别
    要挪的，加完在列表里双击那一行改。
    """
    from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QMessageBox

    from ..widgets.button_styles import apply_dialog_button_box_style

    picker = SceneAreaReferenceBatchPicker(scene_key, taken_keys)
    if not picker.has_candidates:
        QMessageBox.information(
            parent, title,
            tr("没有可引用的 area：一级场景中同名的 key 已被本场景占用。"))
        return []

    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(560, 520)
    form = QFormLayout(dialog)
    form.addRow(tr_label('来源'), picker)
    view_list = add_views_checklist_row(form, scene_key, [current_view])
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok
        | QDialogButtonBox.StandardButton.Cancel)
    apply_dialog_button_box_style(buttons)
    form.addRow(buttons)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return []
    views = checklist_views_value(view_list, current_view)
    return [(source, entity, list(views)) for source, entity in picker.values()]


def prompt_reference_views(parent, scene_key: str,
                           current: list[str], ref=None) -> list[str] | None:
    """只改归属视图的小对话框；取消返回 None。"""
    from PyQt6.QtWidgets import QDialog, QDialogButtonBox

    from ..widgets.button_styles import apply_dialog_button_box_style

    dialog = QDialog(parent)
    dialog.setWindowTitle(tr("引用的归属视图"))
    form = QFormLayout(dialog)
    note = QLabel(tr("坐标、类型与名字都在源场景，这里可改跳转行为及它在本场景的哪些"
                      "视图下看得见。"))
    note.setWordWrap(True)
    note.setStyleSheet("color: palette(mid); font-size: 11px;")
    form.addRow(note)
    checklist = add_views_checklist_row(form, scene_key, list(current))
    override = None
    if ref is not None:
        from PyQt6.QtWidgets import QCheckBox
        override = QCheckBox(tr("覆盖引用的跳转行为"))
        override.setChecked(ref.to is not None or ref.navigation is not None)
        form.addRow(override)
        transition = add_transition_row(form, scene_key, ref.to or "", ref.navigation or "")
        transition.setEnabled(override.isChecked())
        override.toggled.connect(transition.setEnabled)

    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok
        | QDialogButtonBox.StandardButton.Cancel)
    apply_dialog_button_box_style(buttons)
    form.addRow(buttons)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    if override is not None:
        ref.to = transition.value() if override.isChecked() else None
        ref.navigation = transition.navigation_value() if override.isChecked() else None
    return checklist_views_value(checklist, current[0] if current else "")


# ─── 转移目标（页面切换契约） ────────────────────────────

_NO_TRANSITION = "\u2014"   # 破折号表示"不产生页面切换"


class TransitionPicker(QWidget):
    """选择点击该 area 后到达的场景/视图。

    三级级联：**分组 → 场景 → 视图**。不平铺全部场景视图——29 个场景已经能凑出
    上百个组合，平铺的下拉框选起来找不到东西，而且场景只会越加越多。

    选定场景后视图默认基底；选「不跳转」时后两级禁用。

    只声明不驱动执行：现有 wf 与 Python 编排不读它。它的价值是让"点这个按钮
    会去哪"从散落在代码里变成可校验、可展示的契约。
    """

    _NONE = "\u2014"        # 分组栏的"不跳转"占位

    def __init__(self, current_scene: str, value: str = "", parent=None):
        super().__init__(parent)
        self._current_scene = current_scene
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        layout.addLayout(row)
        self._local_views_button = QPushButton(tr("本场景视图"))
        self._local_views_button.setToolTip(
            tr("快速选择当前场景内的目标视图"))
        apply_button_style(self._local_views_button, variant="neutral")
        self._group = AutoWidthComboBox()
        self._scene = AutoWidthComboBox()
        self._view = AutoWidthComboBox()
        for combo, stretch in ((self._group, 2), (self._scene, 3),
                               (self._view, 2)):
            row.addWidget(combo, stretch)

        self._available_from = QLineEdit()
        self._navigation = AutoWidthComboBox()
        for label, nav_value in [("未声明行为", ""), ("打开（记录调用方）", "open"), ("页内切换（保留调用方）", "switch"), ("替换当前页面", "replace")]:
            self._navigation.addItem(tr(label), nav_value)
        layout.addWidget(self._navigation)
        self._group.addItem(tr("不跳转"), userData=self._NONE)
        self._group.addItem(tr("调用方"), userData="@caller")
        registry = get_registry()
        for gk, gname in registry.get_groups():
            self._group.addItem(gname, userData=gk)
        self._group.currentIndexChanged.connect(self._on_group_changed)
        self._scene.currentIndexChanged.connect(self._on_scene_changed)
        self._build_local_views_menu()
        self.set_value(value)

    # ─── 级联 ────────────────────────────────────────────

    def _build_local_views_menu(self) -> None:
        views = get_scene_views(self._current_scene)
        menu = QMenu(self._local_views_button)
        for view in views:
            action = menu.addAction(view.name)
            assert action is not None
            action.setData(view.key)
            action.triggered.connect(
                lambda _checked=False, key=view.key:
                self._select_local_view(key)
            )
        self._local_views_button.setMenu(menu)
        self._local_views_button.setEnabled(bool(views))

    def _select_local_view(self, view_key: str) -> None:
        registry = get_registry()
        group_key = next(
            (key for key, _name in registry.get_groups()
             if self._current_scene in registry.get_group_scenes(key)), None)
        group_index = self._group.findData(group_key) if group_key else -1
        if group_index < 0:
            return
        self._group.setCurrentIndex(group_index)
        scene_index = self._scene.findData(self._current_scene)
        if scene_index < 0:
            return
        self._scene.setCurrentIndex(scene_index)
        view_index = self._view.findData(view_key)
        if view_index >= 0:
            self._view.setCurrentIndex(view_index)

    def _on_group_changed(self, _index: int) -> None:
        gk = self._group.currentData()
        self._scene.blockSignals(True)
        self._scene.clear()
        enabled = gk not in (self._NONE, "@caller")
        if enabled:
            registry = get_registry()
            for scene_key in registry.get_group_scenes(gk):
                scene = registry.get_scene(scene_key)
                if scene is None or scene.is_subscene:
                    continue
                self._scene.addItem(f"{scene.name} ({scene_key})",
                                    userData=scene_key)
        self._scene.blockSignals(False)
        self._scene.setEnabled(enabled)
        self._navigation.setEnabled(enabled)
        self._on_scene_changed(0)

    def _on_scene_changed(self, _index: int) -> None:
        scene_key = self._scene.currentData()
        self._view.blockSignals(True)
        self._view.clear()
        views = get_scene_views(scene_key) if scene_key else []
        if views:
            for v in views:
                self._view.addItem(v.name, userData=v.key)
            self._view.setCurrentIndex(0)     # 选了场景默认基底
        elif scene_key:
            self._view.addItem(tr("单视图"), userData="")
        self._view.blockSignals(False)
        self._view.setEnabled(bool(views))

    # ─── 取值 / 赋值 ─────────────────────────────────────

    def set_value(self, value: str) -> None:
        text = str(value or "").strip()
        if text == "@caller":
            self._group.setCurrentIndex(self._group.findData("@caller"))
            self._on_group_changed(0)
            return
        if not text:
            self._group.setCurrentIndex(0)
            self._on_group_changed(0)
            return
        scene_key, _, view_key = text.partition("/")
        scene_key = scene_key.strip() or self._current_scene
        registry = get_registry()
        group_key = next(
            (gk for gk, _ in registry.get_groups()
             if scene_key in registry.get_group_scenes(gk)), None)
        idx = self._group.findData(group_key) if group_key else -1
        self._group.setCurrentIndex(idx if idx >= 0 else 0)
        self._on_group_changed(0)
        idx = self._scene.findData(scene_key)
        if idx >= 0:
            self._scene.setCurrentIndex(idx)
            self._on_scene_changed(0)
        idx = self._view.findData(view_key.strip())
        if idx >= 0:
            self._view.setCurrentIndex(idx)

    def value(self) -> str:
        if self._group.currentData() == "@caller":
            return "@caller"
        if self._group.currentData() == self._NONE:
            return ""
        scene_key = self._scene.currentData()
        if not scene_key:
            return ""
        view_key = self._view.currentData() or ""
        if scene_key == self._current_scene:
            # 本场景内跳转必须带视图：空串是"不跳转"，两者不能混。
            return f"/{view_key}" if view_key else ""
        # 跨场景且目标是基底时省掉 "/base"，与不带视图的写法归一到同一个串。
        # 否则没动过转移的 area 一经编辑就会把 to: bag_detail 改写成
        # to: bag_detail/base，制造纯噪声 diff。
        if not view_key or view_key == BASE_VIEW_KEY:
            return scene_key
        return f"{scene_key}/{view_key}"

    def available_from_value(self) -> list[str]:
        return [s.strip() for s in self._available_from.text().split(",") if s.strip()] if self.value() not in ("", "@caller") else []

    def navigation_value(self) -> str:
        return self._navigation.currentData() if self.value() not in ("", "@caller") else ""

    def set_transition_enabled(self, enabled: bool) -> None:
        """按实体是否可点击控制跳转；快捷按钮位于父表单，需单独同步。"""
        self.setEnabled(enabled)
        self._available_from.setEnabled(enabled)
        menu = self._local_views_button.menu()
        self._local_views_button.setEnabled(
            enabled and menu is not None and bool(menu.actions()))


def add_transition_row(form: QFormLayout, current_scene: str,
                       value: str = "", navigation: str = "",
                       available_from: list[str] | None = None) -> TransitionPicker:
    picker = TransitionPicker(current_scene, value)
    picker._navigation.setCurrentIndex(max(0, picker._navigation.findData(navigation)))
    form.addRow(tr_label('跳转'), picker)
    picker._available_from.setText(", ".join(available_from or []))
    picker._available_from.setPlaceholderText(tr("留空为本地入口；* 为全局，或逗号分隔场景 key"))
    form.addRow(tr_label('入口作用范围'), picker._available_from)
    return picker


bind_package_scope(ViewChecklist)
bind_package_scope(SceneAreaReferenceBatchPicker)
bind_package_scope(TransitionPicker)
