"""装备卡片组件 —— 槽位卡片、背包装备卡片、状态标签栏。

从 status_tab.py 拆出，仅包含 UI 卡片组件及其依赖的常量/样式。
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from functools import partial
from math import ceil
from typing import Literal

from PyQt6.QtCore import QRect, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QPainter,
    QPaintEvent,
    QPalette,
    QPen,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from ......i18n import tr, tr_label
from ......ui.widgets.button_styles import (
    apply_compact_button_style,
    apply_dialog_button_box_style,
)
from ......ui.widgets.presentation import make_tag
from ......ui.widgets.theme import current_tokens
from ....core.affix_cap import affix_dict_cap_pct, equip_affix_cap_pcts
from ....core.equip_parser.constants import ASSUME_CHENGYIN_KEY
from ....core.equip_parser.dingyin_parser import (
    DINGYIN_NORMAL,
    DINGYIN_SLOT_NOTICE,
    DINGYIN_TYPES,
    DINGYIN_ZHIGE,
    DINGYIN_ZHIGE_KEY,
    can_switch_dingyin,
    dingyin_notice,
    has_normal_dingyin,
    has_zhige_dingyin,
    resolve_dingyin_type,
)
from ....core.equip_validator import illegal_reasons_of
from ....core.equipment_cooldown import next_cooldown_expiry
from ....core.loadout.models import EQUIPMENT_LAST_SEEN_AT
from ....core.loadout.transmute import TARGET_NAME_KEY, TARGET_VALUE_KEY
from ...theme import (
    affix_cap_color,
    quality_bg,
    quality_border,
    status_tag_color,
    yellow_stat_color,
)
from ...theme import (
    transmute_target_color as _theme_transmute_target_color,
)


class _ElidedLabel(QLabel):
    """单行文本可收缩的 QLabel —— 空间不足时以省略号截断。

    默认 QLabel 的 minimumSizeHint 等于完整文本宽度（不换行），
    会把父布局/网格列的最小宽度钉死在文字宽度上。宽度不足时
    网格无法收缩导致溢出。本类重写 paintEvent 绘制省略号，
    并压低 minimumSizeHint 使所在列可收缩到小于文字宽度。
    """

    def minimumSizeHint(self):  # type: ignore[override]
        # 保留一个最小可读宽度（约 3 个汉字 / 6 个字符宽），
        # 避免 stretch 项被压缩到 0 导致文字与兄弟控件重叠。
        # 仍允许比完整文字更窄，使网格在宽度不足时能等分收缩。
        size = super().minimumSizeHint()
        fm = self.fontMetrics()
        min_width = fm.horizontalAdvance("中") * 3
        # 取当前完整文字宽度与最小可读宽度的较小者（不强制撑到 min_width）
        size.setWidth(min(min_width, size.width()))
        return size

    def paintEvent(self, event: QPaintEvent | None):  # type: ignore[override]
        # 富文本（含内联 <span> 颜色）无法用 elidedText 直接省略，回退默认绘制
        if self.textFormat() == Qt.TextFormat.RichText:
            super().paintEvent(event)
            return
        # 手动绘制省略号：样式表颜色/字号会反映到 palette 与字体上
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        fm = painter.fontMetrics()
        text = self.text()
        avail = self.width() - self.margin() * 2 - 4
        elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(1, avail))
        color = self.palette().color(self.foregroundRole())
        if self.isEnabled():
            painter.setPen(color)
        else:
            painter.setPen(self.palette().color(
                QPalette.ColorGroup.Disabled, self.foregroundRole()))
        # 垂直对齐：QLabel 默认居中；水平由 alignment 决定
        flags = int(self.alignment())
        rect = self.rect().adjusted(self.margin(), 0, -self.margin(), 0)
        painter.drawText(rect, flags, elided)
        painter.end()


# 槽位卡片样式
_SLOT_STYLE_EMPTY = (
    "_SlotCard { background-color: palette(alternate-base); "
    "border: 2px dashed palette(mid); "
    "border-radius: 6px; }"
)


def _slot_style_normal(
    bg: str = "palette(base)", border: str = "palette(midlight)"
) -> str:
    return (
        f"_SlotCard {{ background-color: {bg}; border: 2px solid {border}; "
        "border-radius: 6px; }"
    )


def _slot_style_selected(bg: str = "palette(alternate-base)") -> str:
    return (
        f"_SlotCard {{ background-color: {bg}; border: 2px solid palette(highlight); "
        "border-radius: 7px; }"
    )


def _slot_style_hovered(bg: str = "palette(base)") -> str:
    return (
        f"_SlotCard {{ background-color: {bg}; border: 2px solid palette(mid); "
        "border-radius: 7px; }"
    )


def transmute_target_color(widget: QWidget | None = None) -> str:
    """转律目标的黄色：委托给 yysls 业务主题模块。"""
    del widget
    return _theme_transmute_target_color()


def _transmute_target_text(affix: dict) -> str:
    """词条上保存的转律目标 ``(目标名)``；没有或字段不完整时为空。"""
    name = str(affix.get(TARGET_NAME_KEY) or "").strip()
    try:
        value = float(affix.get(TARGET_VALUE_KEY) or 0)
    except (TypeError, ValueError):
        value = 0.0
    return f"({name})" if name and value > 0 else ""


def _transmute_target_tooltip(affix: dict) -> str:
    name = str(affix.get(TARGET_NAME_KEY) or "").strip()
    value = affix.get(TARGET_VALUE_KEY)
    if not name:
        return ""
    return tr("转律目标：{name} {value}（未承音按普通上限 100%，承音按承音上限；"
              "仅在勾选「模拟转律」时计入属性）").format(name=name, value=value)


# ── 标签样式 ──────────────────────────────────────────

def _set_quality(widget: QLabel, quality: str) -> None:
    """设置动态品质属性并刷新全局主题选择器。"""
    widget.setProperty("quality", quality)
    style = widget.style()
    assert style is not None
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def _show_illegal_reasons(parent, reasons: list[str]) -> None:
    """在事件循环里展示装备异常原因。

    与触发它的控件解耦（只收窗口与原因文本的副本），原因见
    :meth:`_IllegalBadge.mousePressEvent`。
    """
    if not reasons:
        return
    try:
        parent.isVisible()  # 触碰一下：窗口已销毁时 PyQt 抛 RuntimeError
    except RuntimeError:
        parent = None       # 绝不把已释放对象当 parent 递给模态框
    QMessageBox.warning(
        parent, tr("装备状态异常"),
        tr("该装备存在以下异常，游戏中不会出现这样的装备，"
           "通常是识别误读，请手工校正：") + "\n\n"
        + "\n".join(f"· {r}" for r in reasons),
    )


def _format_equipment_time(value) -> str:
    """ISO 时间转本地可读文本；无数据保持空，绝不使用 epoch 默认值。"""
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone()
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _parse_cooldown_time(value) -> datetime | None:
    """解析冷却到期时间，无时区历史值按 UTC 处理。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _cooldown_has_expired(value, *, now: datetime | None = None) -> bool:
    """有合法冷却时间且已到期。"""
    expires_at = _parse_cooldown_time(value)
    if expires_at is None:
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return expires_at <= current.astimezone(timezone.utc)


def _format_cooldown_remaining(
    value,
    *,
    now: datetime | None = None,
) -> str:
    """格式化为天/小时/分钟；不足一分钟向上取整。"""
    expires_at = _parse_cooldown_time(value)
    if expires_at is None:
        return ""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    seconds = max(
        0.0,
        (expires_at - current.astimezone(timezone.utc)).total_seconds(),
    )
    total_minutes = ceil(seconds / 60)
    days, remainder = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(remainder, 60)
    return tr("{days} 天 {hours} 小时 {minutes} 分钟").format(
        days=days, hours=hours, minutes=minutes)


def _format_card_cooldown(
    equip: dict,
    *,
    now: datetime | None = None,
) -> str:
    """生成装备卡片底部的冷却摘要；只在卡片刷新时计算。"""
    kind = str(equip.get("cooldown_kind") or "")
    state = str(equip.get("cooldown_state") or "")
    expires_at = equip.get("cooldown_expires_at")
    if not (kind or state or _parse_cooldown_time(expires_at)):
        return ""

    kind_label = {
        "reset": tr("重置调律"),
        "transmute": tr("词条转律"),
        "unknown": tr("调律"),
    }.get(kind, tr("调律"))
    if state == "completed" or _cooldown_has_expired(expires_at, now=now):
        return f"{kind_label}{tr('冷却完成')}"

    if state == "cooling" or _parse_cooldown_time(expires_at):
        remaining = _format_cooldown_remaining(expires_at, now=now)
        suffix = f"：{remaining}" if remaining else ""
        return f"{kind_label}{tr('冷却中')}{suffix}"
    return ""


def _refresh_card_cooldown(label: QLabel, equip: dict) -> None:
    text = _format_card_cooldown(equip)
    label.setText(text)
    label.setVisible(bool(text))


def _preserve_card_content_height(container: QWidget) -> None:
    """保持内容自然行高；卡片不足时让尾部由父控件裁切。"""
    container.setMinimumHeight(0)
    layout = container.layout()
    if layout is not None:
        layout.invalidate()
        layout.activate()
    container.setMinimumHeight(container.sizeHint().height())


#: 行渲染的私有开关，只在 _add_affix_rows → _add_affix_row 之间传递，
#: 绝不写进装备数据。
_SWITCHABLE_KEY = "_dingyin_switchable"


def _dingyin_slot_text(equip: dict, key: str) -> str:
    """属性页里一个定音槽的展示文本；没有数据时明说未记录。

    该槽自己的核对说明一并跟上——数值是 0 时，用户最需要知道的就是它为什么
    是 0。
    """
    slot = equip.get(key)
    if not isinstance(slot, dict) or not slot.get("name"):
        return tr("未记录")
    name = str(slot["name"])
    value = slot.get("value")
    notice = str(slot.get(DINGYIN_SLOT_NOTICE) or "")
    if isinstance(value, (int, float)):
        name = f"{name} {value}{str(slot.get('unit') or '%')}"
    return f"{name}（{notice}）" if notice else name


def _opposite_dingyin_kind(kind: str) -> str:
    """返回当前定音的另一个展示槽。"""
    return DINGYIN_NORMAL if kind == DINGYIN_ZHIGE else DINGYIN_ZHIGE


def _dingyin_switch_text(target_kind: str) -> str:
    """明确展示切换目标，避免“切换定音”语义不清。"""
    target = (tr("普通定音") if target_kind == DINGYIN_NORMAL
              else tr("止戈定音"))
    return tr("切换") + target


def _add_dingyin_switch_action(
    menu: QMenu,
    equip: dict,
    current_kind: str,
    callback: Callable[[str], None],
):
    """两种定音都存在时，在菜单中增加明确的目标切换动作。"""
    if not can_switch_dingyin(equip):
        return None
    current = (current_kind if current_kind in DINGYIN_TYPES
               else resolve_dingyin_type(equip))
    target = _opposite_dingyin_kind(current)
    action = menu.addAction(_dingyin_switch_text(target))
    assert action is not None
    action.setToolTip(tr("切换卡片当前展示的定音"))
    action.triggered.connect(
        lambda _checked=False, kind=target: callback(kind))
    return action


def _season_assume_chengyin_available(equip: dict) -> bool:
    """「假设同级承音」只对本赛季等级、且尚未承音的装备开放。"""
    if bool(equip.get("is_chengyin")):
        return False
    from ....core.config import get_game_config
    season_level = get_game_config().current_equip_level()
    if not season_level:
        return False
    try:
        return int(equip.get("level") or 0) == int(season_level)
    except (TypeError, ValueError):
        return False


def _equipment_property_rows(
    equip: dict,
    referenced_plans: list[str] | tuple[str, ...] = (),
) -> list[tuple[str, str]]:
    """构建所有装备卡片共用的属性行。"""
    is_mock = bool((equip.get("_extra") or {}).get("is_mock"))
    source = tr("模拟") if is_mock else tr("扫描")
    lock_status = {
        "locked": tr("已锁定"),
        "unlock": tr("未锁定"),
    }.get(str(equip.get("lock_status") or ""), "")
    cooldown_kind = {
        "reset": tr("重置调律"),
        "transmute": tr("词条转律"),
        "unknown": tr("未知"),
    }.get(str(equip.get("cooldown_kind") or ""), "")
    cooldown_state = {
        "cooling": tr("冷却中"),
        "completed": tr("冷却完成"),
    }.get(str(equip.get("cooldown_state") or ""), "")
    from ....core.config import get_game_config
    set_name = get_game_config().equipment_set_name(
        str(equip.get("equipment_set") or ""))
    rows = [
        (tr("来源"), source),
        (tr("指纹"), str(equip.get("_fp") or "")),
        (tr("状态"), lock_status),
    ]
    if _season_assume_chengyin_available(equip):
        rows.append((tr("计算设置"), tr("按照满承音装备计算")))
    rows.extend([
        (tr("引用方案"), "、".join(referenced_plans) or tr("无")),
        (tr("装备套装"), set_name or tr("未记录")),
        (tr("普通定音"), _dingyin_slot_text(equip, "dingyin")),
        (tr("止戈定音"), _dingyin_slot_text(equip, DINGYIN_ZHIGE_KEY)),
        (tr("冷却类型"), cooldown_kind),
        (tr("冷却状态"), cooldown_state),
        (tr("原始等级"), str(int(equip.get("original_level") or 0))),
        (tr("冷却时间"), _format_equipment_time(
            equip.get("cooldown_expires_at"))),
        (tr("创建时间"), _format_equipment_time(equip.get("created_at"))),
        (tr("更新时间"), _format_equipment_time(equip.get("updated_at"))),
        (tr("扫描时间"), _format_equipment_time(
            equip.get(EQUIPMENT_LAST_SEEN_AT) or equip.get("updated_at"))),
    ])
    return rows


def _equipment_properties_text(
    equip: dict,
    referenced_plans: list[str] | tuple[str, ...] = (),
) -> str:
    """构建所有装备卡片共用的属性文本。"""
    return "\n".join(f"{name}：{value}" for name, value in
                     _equipment_property_rows(equip, referenced_plans))


class _DingyinCandidateDelegate(QStyledItemDelegate):
    """互换定音候选装备的双行圆角卡片委托。"""

    _CARD_HEIGHT = 64
    _DISPLAY_ROLE = Qt.ItemDataRole.UserRole + 1

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:  # noqa: N802
        return QSize(0, self._CARD_HEIGHT)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:  # noqa: N802
        meta = index.data(self._DISPLAY_ROLE)
        if not isinstance(meta, dict):
            super().paint(painter, option, index)
            return

        t = current_tokens()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        card = QRectF(option.rect.adjusted(2, 3, -2, -3))
        if selected:
            fill = QColor(t.accent)
            fill.setAlpha(28 if not t.is_dark else 48)
            border_color = QColor(t.accent)
            border_width = 1.5
        elif hovered:
            fill = QColor(t.surface_hover)
            border_color = QColor(t.border_strong)
            border_width = 1.0
        else:
            fill = QColor(t.surface)
            border_color = QColor(t.border)
            border_color.setAlpha(150)
            border_width = 1.0

        painter.setPen(QPen(border_color, border_width))
        painter.setBrush(fill)
        painter.drawRoundedRect(card, 7.0, 7.0)

        inner = option.rect.adjusted(14, 10, -14, -10)
        top_h = 22
        bot_h = 18

        right_text = str(meta.get("meta") or "")
        right_font = QFont(option.font)
        right_font.setPointSizeF(9.0)
        right_fm = QFontMetrics(right_font)
        right_w = right_fm.horizontalAdvance(right_text) if right_text else 0
        right_edge = inner.right()
        if right_text:
            right_rect = QRect(right_edge - right_w, inner.top(), right_w, top_h)
            painter.setFont(right_font)
            painter.setPen(QColor(t.text_muted))
            painter.drawText(
                right_rect,
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                right_text,
            )
            right_edge = right_rect.left() - 10

        is_mock = bool(meta.get("is_mock"))
        source_text = str(meta.get("source") or "")
        badge_font = QFont(option.font)
        badge_font.setPointSizeF(8.5)
        badge_fm = QFontMetrics(badge_font)
        badge_w = badge_fm.horizontalAdvance(source_text) + 14 if source_text else 0
        badge_h = 19

        name_text = str(meta.get("name") or "")
        title_font = QFont(option.font)
        title_font.setPointSizeF(10.5)
        title_font.setWeight(QFont.Weight.DemiBold)
        title_fm = QFontMetrics(title_font)
        max_title_w = max(40, right_edge - inner.left() - (badge_w + 8 if badge_w else 0))
        elided_title = title_fm.elidedText(
            name_text, Qt.TextElideMode.ElideRight, max_title_w
        )
        actual_title_w = min(title_fm.horizontalAdvance(elided_title), max_title_w)

        title_rect = QRect(inner.left(), inner.top(), actual_title_w + 2, top_h)
        painter.setFont(title_font)
        painter.setPen(QColor(t.text))
        painter.drawText(
            title_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided_title,
        )

        if source_text:
            badge_x = inner.left() + actual_title_w + 8
            badge_y = inner.top() + (top_h - badge_h) // 2
            badge_rect = QRectF(badge_x, badge_y, badge_w, badge_h)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(t.info_surface if is_mock else t.surface_alt))
            painter.drawRoundedRect(badge_rect, 4.0, 4.0)
            painter.setFont(badge_font)
            painter.setPen(QColor(t.info if is_mock else t.text_muted))
            painter.drawText(badge_rect, int(Qt.AlignmentFlag.AlignCenter), source_text)

        sub_font = QFont(option.font)
        sub_font.setPointSizeF(9.0)
        sub_fm = QFontMetrics(sub_font)
        dingyin_text = str(meta.get("dingyin") or "")
        elided_sub = sub_fm.elidedText(
            dingyin_text, Qt.TextElideMode.ElideRight, inner.width()
        )
        sub_rect = QRect(inner.left(), inner.bottom() - bot_h, inner.width(), bot_h)
        painter.setFont(sub_font)
        painter.setPen(QColor(t.text_muted))
        painter.drawText(
            sub_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided_sub,
        )
        painter.restore()


class _DingyinSwapDialog(QDialog):
    """选择一件同部位装备，与当前装备互换指定定音槽。"""

    def __init__(
        self,
        current: dict,
        candidates: list[dict],
        kind: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._kind = kind
        self.setWindowTitle(tr("互换普通定音"))
        self.setMinimumSize(560, 400)
        self.resize(620, 440)

        t = current_tokens()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 14)
        layout.setSpacing(10)
        current_name = str(current.get("name") or tr("未命名装备"))
        explanation = QLabel(tr(
            "选择一件同类型装备，互换两者的普通定音属性。"
            "装备展示的定音类别和备战方案引用不会改变。"))
        explanation.setWordWrap(True)
        explanation.setStyleSheet(f"color: {t.text_muted}; font-size: 9.5pt;")
        layout.addWidget(explanation)
        current_label = QLabel(tr("当前装备：{name}").format(name=current_name))
        current_label.setStyleSheet(f"color: {t.text}; font-weight: 600;")
        layout.addWidget(current_label)

        self._candidates = QListWidget()
        self._candidates.setItemDelegate(_DingyinCandidateDelegate(self._candidates))
        self._candidates.setFrameShape(QFrame.Shape.NoFrame)
        self._candidates.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._candidates.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._candidates.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self._candidates.setMouseTracking(True)
        self._candidates.setSpacing(2)
        self._candidates.setStyleSheet(
            "QListWidget { background: transparent; border: none; outline: none; }"
            "QListWidget::item { background: transparent; border: none; padding: 0px; }"
            "QListWidget::item:selected { background: transparent; }"
            "QListWidget::item:hover { background: transparent; }"
        )
        slot_key = "dingyin" if kind == DINGYIN_NORMAL else DINGYIN_ZHIGE_KEY
        ordered = sorted(
            candidates,
            key=lambda equip: (
                str(equip.get("type") or ""),
                str(equip.get("name") or ""),
                str(equip.get("_fp") or ""),
            ),
        )
        for equip in ordered:
            fp = str(equip.get("_fp") or "")
            if not fp:
                continue
            is_mock = bool((equip.get("_extra") or {}).get("is_mock"))
            source = tr("模拟") if is_mock else tr("扫描")
            name = str(equip.get("name") or tr("未命名装备"))
            equip_type = str(equip.get("type") or tr("未知类型"))
            level = int(equip.get("level") or 0)
            dingyin = _dingyin_slot_text(equip, slot_key)
            item = QListWidgetItem(name)
            item.setData(Qt.ItemDataRole.UserRole, fp)
            item.setData(
                _DingyinCandidateDelegate._DISPLAY_ROLE,
                {
                    "name": name,
                    "source": source,
                    "is_mock": is_mock,
                    "meta": tr("{type} · {level}级").format(type=equip_type, level=level),
                    "dingyin": dingyin,
                },
            )
            item.setToolTip(_equipment_properties_text(equip))
            self._candidates.addItem(item)
        if self._candidates.count() == 0:
            empty = QListWidgetItem(tr("没有其他具有普通定音的同类型装备"))
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self._candidates.addItem(empty)
        layout.addWidget(self._candidates, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        apply_dialog_button_box_style(buttons)
        swap_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        assert swap_button is not None
        self._swap_button: QPushButton = swap_button
        self._swap_button.setText(tr("互换定音"))
        self._swap_button.setEnabled(False)
        cancel_button = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_button is not None:
            cancel_button.setText(tr("取消"))
        self._candidates.currentItemChanged.connect(
            lambda current_item, _previous: self._swap_button.setEnabled(
                current_item is not None
                and bool(current_item.data(Qt.ItemDataRole.UserRole))))
        self._candidates.itemDoubleClicked.connect(
            lambda item: self.accept()
            if item.data(Qt.ItemDataRole.UserRole) else None)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @property
    def selected_fingerprint(self) -> str:
        item = self._candidates.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole) or "") if item else ""


class _EquipmentPropertiesDialog(QDialog):
    """不触发系统消息提示音的装备属性只读对话框。"""

    def __init__(
        self,
        equip: dict,
        parent: QWidget | None = None,
        cooldown_changed: Callable[[str], bool] | None = None,
        dingyin_changed: Callable[[str], bool] | None = None,
        equipment_set_changed: Callable[[str], bool] | None = None,
        assume_chengyin_changed: Callable[[bool], bool] | None = None,
        dingyin_swap_candidates: Callable[[str], list[dict]] | None = None,
        dingyin_swapped: Callable[[str, str], dict | None] | None = None,
        dingyin_kind: str = "",
        referenced_plans: list[str] | tuple[str, ...] = (),
    ):
        super().__init__(parent)
        self._equip = dict(equip)
        self._cooldown_changed = cooldown_changed
        # 调用方决定这次切换写到哪儿：装备栏写方案槽位选择，背包写装备自身的
        # 展示状态。对话框只负责问「切到哪一种」，不知道也不该知道写到哪。
        self._dingyin_changed = dingyin_changed
        self._equipment_set_changed = equipment_set_changed
        self._assume_chengyin_changed = assume_chengyin_changed
        self._dingyin_swap_candidates = dingyin_swap_candidates
        self._dingyin_swapped = dingyin_swapped
        self._dingyin_kind = (
            dingyin_kind if dingyin_kind in DINGYIN_TYPES
            else resolve_dingyin_type(self._equip))
        self.setObjectName("equipmentPropertiesDialog")
        self.setWindowTitle(tr("装备属性"))
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        layout.setSpacing(16)
        form = QFormLayout()
        form.setHorizontalSpacing(24)
        form.setVerticalSpacing(12)
        self._value_labels: dict[str, QLabel] = {}
        self._swap_dingyin_buttons: dict[str, QPushButton] = {}
        for name, value in _equipment_property_rows(
                self._equip, referenced_plans):
            field_name = QLabel(f"{name}：")
            field_name.setStyleSheet("color: palette(mid); font-weight: 600;")
            field_value = QLabel(value)
            field_value.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            field_value.setWordWrap(True)
            self._value_labels[name] = field_value
            if name == tr("计算设置"):
                assume_row = QHBoxLayout()
                assume_row.setContentsMargins(0, 0, 0, 0)
                self._assume_chengyin_check = QCheckBox(value)
                self._assume_chengyin_check.setChecked(
                    bool(self._equip.get(ASSUME_CHENGYIN_KEY)))
                self._assume_chengyin_check.setToolTip(tr(
                    "勾选后，满承音假设会把本件当作承音装备计算；"
                    "只影响计算，不改变装备的承音状态"))
                if self._assume_chengyin_changed is None:
                    # 新入口不接回调时禁用它，避免勾选后只在副本里生效。
                    self._assume_chengyin_check.setEnabled(False)
                    self._assume_chengyin_check.setToolTip(
                        tr("当前入口不支持修改计算设置"))
                self._assume_chengyin_check.toggled.connect(
                    self._set_assume_chengyin)
                assume_row.addWidget(self._assume_chengyin_check, 1)
                form.addRow(field_name, assume_row)
                continue
            if name == tr("装备套装"):
                self._equipment_set_value_label = field_value
                set_row = QHBoxLayout()
                set_row.setContentsMargins(0, 0, 0, 0)
                set_row.addWidget(field_value, 1)
                self._switch_equipment_set_button = QPushButton(tr("切换套装"))
                self._switch_equipment_set_button.clicked.connect(
                    self._switch_equipment_set)
                apply_compact_button_style(
                    self._switch_equipment_set_button, variant="neutral")
                set_row.addWidget(self._switch_equipment_set_button)
                form.addRow(field_name, set_row)
                continue
            if name in (tr("普通定音"), tr("止戈定音")):
                kind = (DINGYIN_NORMAL if name == tr("普通定音")
                        else DINGYIN_ZHIGE)
                dingyin_row = QHBoxLayout()
                dingyin_row.setContentsMargins(0, 0, 0, 0)
                dingyin_row.addWidget(field_value, 1)
                swap_button = QPushButton(tr("互换定音"))
                swap_button.clicked.connect(
                    lambda _checked=False, target_kind=kind:
                    self._swap_dingyin(target_kind))
                apply_compact_button_style(swap_button, variant="neutral")
                dingyin_row.addWidget(swap_button)
                self._swap_dingyin_buttons[kind] = swap_button
                form.addRow(field_name, dingyin_row)
                continue
            form.addRow(field_name, field_value)

            if name == tr("冷却时间"):
                self._remaining_name = QLabel(f"{tr('剩余时间')}：")
                self._remaining_name.setStyleSheet(
                    "color: palette(mid); font-weight: 600;")
                self._remaining_value = QLabel("")
                self._remaining_value.setObjectName("cooldownRemainingText")
                self._remaining_value.setStyleSheet(
                    f"color: {yellow_stat_color()}; font-weight: 600;")
                form.addRow(self._remaining_name, self._remaining_value)
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        clear_cooldown_button = buttons.addButton(
            tr("清除冷却时间"), QDialogButtonBox.ButtonRole.ActionRole)
        reset_cooldown_button = buttons.addButton(
            tr("重置冷却时间"), QDialogButtonBox.ButtonRole.ActionRole)
        assert clear_cooldown_button is not None
        assert reset_cooldown_button is not None
        self._clear_cooldown_button: QPushButton = clear_cooldown_button
        self._reset_cooldown_button: QPushButton = reset_cooldown_button
        apply_dialog_button_box_style(buttons)
        close_button = buttons.button(QDialogButtonBox.StandardButton.Close)
        if close_button is not None:
            close_button.setText(tr("关闭"))
        switch_button = buttons.addButton(
            tr("切换定音"), QDialogButtonBox.ButtonRole.ActionRole)
        assert switch_button is not None
        self._switch_dingyin_button: QPushButton = switch_button
        self._clear_cooldown_button.clicked.connect(self._clear_cooldown)
        self._reset_cooldown_button.clicked.connect(self._reset_cooldown)
        self._switch_dingyin_button.clicked.connect(self._switch_dingyin)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._refresh_cooldown()
        self._refresh_dingyin()
        self._refresh_dingyin_swap_buttons()
        self._refresh_equipment_set()

    def _equipment_set_options(self) -> list[tuple[str, str]]:
        """按装备侧返回全部可选套装。"""
        from ....core.config import get_game_config
        from ....core.equip_parser.constants import infer_category

        side = "right" if infer_category(self._equip.get("type")) == "armor" else "left"
        return [
            (key, str(entry.get("name") or key))
            for key, entry in get_game_config().get_equipment_sets(side).items()
        ]

    def _refresh_equipment_set(self) -> None:
        from ....core.config import get_game_config

        key = str(self._equip.get("equipment_set") or "")
        name = get_game_config().equipment_set_name(key)
        self._equipment_set_value_label.setText(name or tr("未记录"))
        enabled = self._equipment_set_changed is not None
        self._switch_equipment_set_button.setEnabled(enabled)
        self._switch_equipment_set_button.setToolTip(
            tr("当前入口不支持修改套装") if not enabled else "")

    def _set_assume_chengyin(self, checked: bool) -> None:
        """写入「假设同级承音」；回调拒绝时把复选框还原。"""
        enabled = bool(checked)
        if (self._assume_chengyin_changed is not None
                and not self._assume_chengyin_changed(enabled)):
            self._assume_chengyin_check.blockSignals(True)
            self._assume_chengyin_check.setChecked(
                bool(self._equip.get(ASSUME_CHENGYIN_KEY)))
            self._assume_chengyin_check.blockSignals(False)
            return
        if enabled:
            self._equip[ASSUME_CHENGYIN_KEY] = True
        else:
            self._equip.pop(ASSUME_CHENGYIN_KEY, None)

    def _switch_equipment_set(self) -> None:
        if self._equipment_set_changed is None:
            return
        menu = QMenu(self)
        current = str(self._equip.get("equipment_set") or "")
        empty_action = menu.addAction(tr("未记录"))
        assert empty_action is not None
        empty_action.setData("")
        empty_action.setCheckable(True)
        empty_action.setChecked(not current)
        menu.addSeparator()
        for key, name in self._equipment_set_options():
            action = menu.addAction(name)
            assert action is not None
            action.setData(key)
            action.setCheckable(True)
            action.setChecked(key == current)
        chosen = menu.exec(self._switch_equipment_set_button.mapToGlobal(
            self._switch_equipment_set_button.rect().bottomLeft()))
        if chosen is None:
            return
        key = str(chosen.data() or "")
        if key == current or not self._equipment_set_changed(key):
            return
        if key:
            self._equip["equipment_set"] = key
        else:
            self._equip.pop("equipment_set", None)
        self._refresh_equipment_set()

    # ── 定音切换 ──

    def _refresh_dingyin_swap_buttons(self) -> None:
        normal = self._swap_dingyin_buttons[DINGYIN_NORMAL]
        normal_supported = (
            self._dingyin_swap_candidates is not None
            and self._dingyin_swapped is not None)
        normal.setEnabled(normal_supported and has_normal_dingyin(self._equip))
        if not has_normal_dingyin(self._equip):
            normal.setToolTip(tr("该装备没有普通定音"))
        elif not normal_supported:
            normal.setToolTip(tr("当前入口不支持互换定音，请在装备页操作"))
        else:
            normal.setToolTip(tr("与另一件同类型装备互换普通定音属性"))

        zhige = self._swap_dingyin_buttons[DINGYIN_ZHIGE]
        zhige.setEnabled(False)
        zhige.setToolTip(tr("止戈定音具体类型尚未配置，暂不支持互换"))

    def _swap_dingyin(self, kind: str) -> None:
        if (kind != DINGYIN_NORMAL
                or self._dingyin_swap_candidates is None
                or self._dingyin_swapped is None):
            return
        try:
            candidates = self._dingyin_swap_candidates(kind)
        except Exception as exc:
            QMessageBox.critical(self, tr("加载失败"), str(exc))
            return
        dialog = _DingyinSwapDialog(self._equip, candidates, kind, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        target_fp = dialog.selected_fingerprint
        if not target_fp:
            return
        updated = self._dingyin_swapped(kind, target_fp)
        if updated is None:
            return
        self._equip = dict(updated)
        self._value_labels[tr("普通定音")].setText(
            _dingyin_slot_text(self._equip, "dingyin"))
        self._refresh_dingyin()
        self._refresh_dingyin_swap_buttons()

    def _refresh_dingyin(self) -> None:
        """按两个槽的实际数据决定能不能切。

        只有一种定音时禁用而不是隐藏：功能是存在的，只是这件装备当前不具备
        条件，说清原因比让按钮消失更有用。
        """
        supported = self._dingyin_changed is not None
        switchable = supported and can_switch_dingyin(self._equip)
        self._switch_dingyin_button.setEnabled(switchable)
        target_kind = _opposite_dingyin_kind(self._dingyin_kind)
        self._switch_dingyin_button.setText(
            _dingyin_switch_text(target_kind))
        # 两种禁用原因必须分开说：装备只有一种定音，和这个入口不提供切换，
        # 是完全不同的事。合成一句会对着两种定音都有的装备说假话。
        if switchable:
            reason = tr("切换到") + (
                tr("普通定音") if target_kind == DINGYIN_NORMAL
                else tr("止戈定音"))
        elif not supported:
            reason = tr("当前入口不支持切换定音，请在装备页操作")
        else:
            reason = tr("该装备只扫描到一种定音，无法切换")
        self._switch_dingyin_button.setToolTip(reason)
        for key in (tr("普通定音"), tr("止戈定音")):
            label = self._value_labels.get(key)
            if label is None:
                continue
            current = (key == tr("止戈定音")) == (
                self._dingyin_kind == DINGYIN_ZHIGE)
            label.setStyleSheet(
                "font-weight: 600;" if current else "color: palette(mid);")

    def _switch_dingyin(self) -> None:
        kind = _opposite_dingyin_kind(self._dingyin_kind)
        if self._dingyin_changed is None or not self._dingyin_changed(kind):
            return
        self._dingyin_kind = kind
        self._refresh_dingyin()

    def _set_cooldown(self, value: str) -> None:
        if (self._cooldown_changed is not None
                and not self._cooldown_changed(value)):
            return
        self._equip["cooldown_expires_at"] = value
        # 与仓储一致：改时间不改已有冷却类型，仅空类型时默认转律
        self._equip["cooldown_kind"] = (
            (self._equip.get("cooldown_kind") or "transmute") if value else "")
        self._equip["cooldown_state"] = "cooling" if value else ""
        self._refresh_cooldown()

    def _clear_cooldown(self) -> None:
        self._set_cooldown("")

    def _reset_cooldown(self) -> None:
        from ....core.config import get_game_config

        game_config = get_game_config()
        self._set_cooldown(next_cooldown_expiry(
            self._equip.get("cooldown_expires_at"),
            days=game_config.get_equipment_cooldown_days(),
            carryover=game_config.is_equipment_cooldown_carryover_enabled(),
        ))

    def _refresh_cooldown(self) -> None:
        value = self._equip.get("cooldown_expires_at")
        formatted = _format_equipment_time(value)
        self._value_labels[tr("冷却时间")].setText(formatted)
        remaining = _format_cooldown_remaining(value)
        visible = bool(remaining)
        self._remaining_name.setVisible(visible)
        self._remaining_value.setVisible(visible)
        self._remaining_value.setText(f"（{remaining}）" if remaining else "")
        # 冷却完成态没有到期时间但仍带 kind/state，冷却管理器会把它列出来；
        # 只看时间会让它「看得见、清不掉」，只剩重置一条路反而再加一轮冷却。
        self._clear_cooldown_button.setEnabled(bool(
            _parse_cooldown_time(value)
            or self._equip.get("cooldown_kind")
            or self._equip.get("cooldown_state")))


def _show_equipment_properties(
    parent,
    equip: dict,
    cooldown_changed: Callable[[str], bool] | None = None,
    dingyin_changed: Callable[[str], bool] | None = None,
    equipment_set_changed: Callable[[str], bool] | None = None,
    assume_chengyin_changed: Callable[[bool], bool] | None = None,
    dingyin_swap_candidates: Callable[[str], list[dict]] | None = None,
    dingyin_swapped: Callable[[str, str], dict | None] | None = None,
    dingyin_kind: str = "",
    referenced_plans: list[str] | tuple[str, ...] = (),
) -> None:
    try:
        parent.isVisible()
    except (AttributeError, RuntimeError):
        parent = None
    _EquipmentPropertiesDialog(
        equip, parent, cooldown_changed=cooldown_changed,
        dingyin_changed=dingyin_changed,
        equipment_set_changed=equipment_set_changed,
        assume_chengyin_changed=assume_chengyin_changed,
        dingyin_swap_candidates=dingyin_swap_candidates,
        dingyin_swapped=dingyin_swapped,
        dingyin_kind=dingyin_kind,
        referenced_plans=referenced_plans).exec()


class _IllegalBadge(QLabel):
    """装备状态异常提醒「!」

    只在装备被合法性判定器标记时显示（``_extra.illegal_equip`` 非空）。
    点击弹出全部异常原因，提示用户手工校正——这类数据基本来自 OCR 误读，
    程序不替用户猜正确值。
    """

    def __init__(self, parent=None):
        super().__init__("!", parent)
        self._reasons: list[str] = []
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedSize(16, 16)
        self.setStyleSheet(
            f"color: #ffffff; background: {status_tag_color('illegal')}; "
            "border-radius: 8px; font-weight: bold; font-size: 11px;")
        self.hide()

    def set_reasons(self, reasons: list[str]) -> None:
        self._reasons = list(reasons or [])
        if self._reasons:
            self.setToolTip(tr("装备状态异常，点击查看原因"))
            self.show()
        else:
            self.setToolTip("")
            self.hide()

    def mousePressEvent(self, event):  # type: ignore[override]
        # 必须吃掉事件：卡片本身响应点击做选中/详情，点「!」不应连带触发
        if event is not None:
            event.accept()
        if not self._reasons:
            return
        # 不能在事件处理里直接开模态框。模态框会跑嵌套事件循环，而扫描
        # 期间 equipment_changed 会在那个循环里重建装备网格，把本卡片连同
        # 本控件 deleteLater 掉——deleteLater 是在嵌套循环内发出的，同一个
        # 循环就会处理掉它。于是模态框的 parent 与当前调用栈上的 self 双双
        # 变成已释放对象，返回时即 Windows 0xc0000374 堆损坏。
        # 故：窗口与原因文本按值取出，排队到事件循环里再弹，不依赖 self 存活。
        QTimer.singleShot(
            0, partial(_show_illegal_reasons, self.window(), list(self._reasons)))


class _LockBadge(QWidget):
    """卡片右上角的小型锁形角标。"""

    _TOP = 6
    _RIGHT = 8

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFixedSize(18, 18)
        self.setToolTip(tr("装备已锁定"))
        self.setAccessibleName(tr("装备已锁定"))
        self.hide()

    def paintEvent(self, event: QPaintEvent | None):  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # 图标不依赖字体或 Emoji，在不同 DPI/主题下始终是同一个锁形。
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(status_tag_color("lock")))
        painter.drawEllipse(QRectF(0.5, 0.5, 17.0, 17.0))

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor("#FFFFFF"), 1.6))
        painter.drawArc(QRectF(5.0, 3.2, 8.0, 9.0), 0, 180 * 16)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#FFFFFF"))
        painter.drawRoundedRect(QRectF(4.1, 8.0, 9.8, 7.0), 1.5, 1.5)
        painter.end()

    @property
    def reserved_width(self) -> int:
        return self.width() + 4

    def reposition(self) -> None:
        parent = self.parentWidget()
        if parent is not None:
            self.move(
                max(0, parent.width() - self.width() - self._RIGHT),
                self._TOP,
            )
            self.raise_()

    def set_locked(self, locked: bool) -> None:
        self.setVisible(locked)
        if locked:
            self.reposition()


# ── 状态标签栏 ──────────────────────────────────────────


class _StatusTagBar(QWidget):
    """名称行右侧的通用多状态标签容器。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(4)
        self._tags: dict[str, QLabel] = {}

    def define(self, key: str, text: str, bg: str | None = None) -> None:
        label = make_tag(text, status_tag_color(key) if bg is None else bg, self)
        label.setVisible(False)
        self._tags[key] = label
        self._layout.addWidget(label)

    def set_visible(self, key: str, visible: bool) -> None:
        self._tags[key].setVisible(visible)

    def is_visible(self, key: str) -> bool:
        return not self._tags[key].isHidden()


# ── 顶部：可点击槽位卡片 ──────────────────────────────


class _AffixRowsMixin:
    """词条区域的共同渲染：等级行、词条行、定音块、冷却行、清空。

    穿戴槽卡片与背包卡片只在头部/交互上不同，词条区域必须完全一致——
    转律目标黄字、⟳ 转律标记、上限占比配色、止戈定音提示都只写这一份。
    需要主类提供 ``affix_container`` / ``affix_layout`` / ``cooldown_label`` /
    ``_affix_fs`` / ``_level_fs``。
    """

    affix_container: QWidget
    affix_layout: QVBoxLayout
    cooldown_label: QLabel
    _affix_fs: int
    _level_fs: int

    # ── 等级行 ──

    def _apply_level_line(self, label: QLabel, equip_data: dict) -> None:
        """「Lv110 [承音]  87%」：等级、承音标记、词条平均上限占比。"""
        level = equip_data.get("level") or "?"
        tag = " [" + tr("承音") + "]" if equip_data.get("is_chengyin") else ""
        cap_pcts = equip_affix_cap_pcts(equip_data)
        if cap_pcts:
            avg_pct = sum(cap_pcts) / len(cap_pcts)
            pct_color = affix_cap_color(avg_pct)
            pct_html = (
                f'&nbsp;&nbsp;<span style="font-size:{self._affix_fs}px;'
                f'color:{pct_color};font-weight:bold;">{avg_pct:.0f}%</span>')
            label.setTextFormat(Qt.TextFormat.RichText)
            label.setText(f"Lv{level}{tag}{pct_html}")
        else:
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setText(f"Lv{level}{tag}")
        label.setStyleSheet(
            f"font-size: {self._level_fs}px; color: palette(mid); font-weight: bold;")

    # ── 词条行 ──

    def _add_affix_row(self, affix: dict, level=None, *, tooltip: str = "") -> None:
        value = affix.get("value", "")
        unit = affix.get("unit", "")
        cap_pct = affix_dict_cap_pct(affix, level)

        if isinstance(value, (int, float)):
            val_str = f"{value}%" if unit == "%" else (
                f"{value:.1f}" if isinstance(value, float) else str(value))
        else:
            val_str = str(value)

        val_color = affix_cap_color(cap_pct)
        transfer_mark = " ⟳" if affix.get("is_transferred", False) else ""
        if affix.get(_SWITCHABLE_KEY):
            transfer_mark += " ⇄"

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(2)

        lbl = _ElidedLabel(f"{affix['name']}{transfer_mark}")
        if tooltip:
            lbl.setToolTip(tooltip)
        lbl.setStyleSheet(
            f"font-size: {self._affix_fs}px; color: palette(mid); font-weight: bold;")
        row.addWidget(lbl, stretch=1)

        # 转律目标作为独立分段标签：_ElidedLabel 自绘纯文本，不解析富文本。
        target_text = _transmute_target_text(affix)
        if target_text:
            target = QLabel(target_text)
            target.setObjectName("transmuteTargetLabel")
            target.setToolTip(_transmute_target_tooltip(affix))
            target.setStyleSheet(
                f"font-size: {self._affix_fs}px; font-weight: bold; "
                f"color: {transmute_target_color(self)};")  # type: ignore[arg-type]
            row.addWidget(target)

        val = QLabel(val_str)
        val.setStyleSheet(
            f"font-size: {self._affix_fs}px; color: {val_color}; font-weight: bold;")
        row.addWidget(val, alignment=Qt.AlignmentFlag.AlignRight)

        self.affix_layout.addLayout(row)

    def _add_affix_rows(self, equip_data: dict, *,
                        dingyin_kind: str = "") -> None:
        """五条普通词条 + 定音块（虚线分隔）。

        ``dingyin_kind`` 由装备栏卡片传入该方案对这个槽位的选择；背包卡片不传，
        按装备自身的展示状态。一件装备两种定音都有时，名称后面挂一个可切换
        标记，与属性对话框里的切换按钮同一个判定。
        """
        equip_level = equip_data.get("level")
        for i in range(1, 6):
            affix = equip_data.get(f"affix_{i}")
            if not affix or not affix.get("name"):
                continue
            self._add_affix_row(affix, equip_level)

        if not (has_normal_dingyin(equip_data)
                or has_zhige_dingyin(equip_data)):
            return
        kind = (dingyin_kind if dingyin_kind in DINGYIN_TYPES
                else resolve_dingyin_type(equip_data))
        if kind == DINGYIN_ZHIGE and not has_zhige_dingyin(equip_data):
            kind = DINGYIN_NORMAL
        elif kind == DINGYIN_NORMAL and not has_normal_dingyin(equip_data):
            kind = DINGYIN_ZHIGE
        dash = QFrame()
        dash.setFrameShape(QFrame.Shape.NoFrame)
        dash.setStyleSheet("border: none; border-top: 1px dashed palette(mid);")
        dash.setFixedHeight(1)
        self.affix_layout.addWidget(dash)
        switchable = can_switch_dingyin(equip_data)
        # 提示取当前展示那一槽自己的，不能拿全局的——另一种定音的核对说明
        # 挂到这一行上只会误导。
        notice = dingyin_notice(equip_data, kind)
        row: dict = {"name": tr("<止戈定音>")}
        if kind != DINGYIN_ZHIGE:
            dingyin = equip_data.get("dingyin") or {}
            # 定音是百分比词条；数据里未必带 unit
            row = {**dingyin, "unit": dingyin.get("unit") or "%"}
        row.pop(DINGYIN_SLOT_NOTICE, None)
        if switchable:
            row = {**row, _SWITCHABLE_KEY: True}
            notice = notice or tr("该装备两种定音都有，可在装备属性中切换")
        self._add_affix_row(row, equip_level, tooltip=notice)

    # ── 清空 / 收尾 ──

    def _clear_affixes(self) -> None:
        self.affix_container.setMinimumHeight(0)
        while self.affix_layout.count() > 0:
            item = self.affix_layout.takeAt(0)
            if item is None:
                continue
            widget = item.widget()
            sub = item.layout()
            if widget is not None:
                if widget is self.cooldown_label:
                    self.cooldown_label.hide()
                else:
                    widget.deleteLater()
            elif sub is not None:
                while sub.count() > 0:
                    child = sub.takeAt(0)
                    child_widget = child.widget() if child is not None else None
                    if child_widget is not None:
                        child_widget.deleteLater()
                sub.deleteLater()

    def _finish_affixes(self, equip_data: dict) -> None:
        _refresh_card_cooldown(self.cooldown_label, equip_data)
        self.affix_layout.addWidget(self.cooldown_label)
        _preserve_card_content_height(self.affix_container)

    def refresh_affixes(self, *, dingyin_kind: str = "") -> None:
        """只重画词条与定音区，不重建整张卡片。

        切换定音只改这一块，没有理由让整页重载。
        """
        equip_data = getattr(self, "_equip_data", None) or {}
        if not equip_data:
            return
        self._clear_affixes()
        self._add_affix_rows(equip_data, dingyin_kind=dingyin_kind)
        self._finish_affixes(equip_data)


class _SlotCard(_AffixRowsMixin, QFrame):
    """可点击的装备槽位卡片，支持选中/取消选中"""

    def __init__(
        self,
        slot_key: str,
        display_name: str,
        filter_type: str,
        display_params: dict | None = None,
        parent=None,
        *,
        read_only: bool = False,
    ):
        super().__init__(parent)
        self.slot_key = slot_key
        self.filter_type = filter_type
        self._read_only = read_only
        self._selected = False
        self._hovered = False
        self._attention = False
        self._display_name = display_name
        self._equip_data: dict = {}

        dp = display_params or {}
        self._name_fs = dp.get("name_font_size", 13)
        self._level_fs = dp.get("level_font_size", 12)
        self._affix_fs = dp.get("affix_font_size", 11)
        self._card_h = dp.get("card_min_height", 160)

        self.setFixedHeight(self._card_h)
        if not read_only:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._quality_bg: str | None = None
        self._apply_style(_SLOT_STYLE_EMPTY)

        self.lock_badge = _LockBadge(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(3)

        self.hypothesis_label = QLabel("")
        self.hypothesis_label.setWordWrap(True)
        self.hypothesis_label.setStyleSheet(
            f"font-size: 10px; color: {yellow_stat_color()}; font-weight: 700;")
        self.hypothesis_label.setContentsMargins(
            0, 0, self.lock_badge.reserved_width, 0)
        self.hypothesis_label.setVisible(False)
        layout.addWidget(self.hypothesis_label)

        # 槽位名 + 标签序列
        header = QHBoxLayout()
        header.setContentsMargins(
            0, 0, self.lock_badge.reserved_width, 0)
        header.setSpacing(6)
        self.lbl_name = _ElidedLabel(display_name)
        self.lbl_name.setProperty("equipmentName", True)
        _set_quality(self.lbl_name, "")
        self.lbl_name.setStyleSheet(
            f"font-weight: bold; font-size: {self._name_fs}px;")
        header.addWidget(self.lbl_name, stretch=1)
        self.status_tags = _StatusTagBar()
        self.status_tags.define("filtered", tr("筛选"))
        self.status_tags.define("mock", tr("模拟"))
        header.addWidget(self.status_tags)
        self.illegal_badge = _IllegalBadge()
        header.addWidget(self.illegal_badge)
        layout.addLayout(header)

        # 等级行：套装独立靠右，不与等级文字拼接，避免长文本破坏对齐。
        level_row = QHBoxLayout()
        level_row.setContentsMargins(0, 0, 0, 0)
        level_row.setSpacing(8)
        self.lbl_info = QLabel("")
        self.lbl_info.setStyleSheet(
            f"font-size: {self._level_fs}px; color: palette(mid);")
        level_row.addWidget(self.lbl_info)
        level_row.addStretch(1)
        self.lbl_equipment_set = QLabel("")
        self.lbl_equipment_set.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.lbl_equipment_set.setStyleSheet(
            f"font-size: {self._level_fs}px; color: palette(mid); "
            "font-weight: 600;")
        level_row.addWidget(self.lbl_equipment_set)
        layout.addLayout(level_row)

        # 分割线
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setStyleSheet("color: palette(midlight);")
        line.setFixedHeight(1)
        layout.addWidget(line)

        # 词条区域
        self.affix_container = QWidget()
        self.affix_layout = QVBoxLayout(self.affix_container)
        self.affix_layout.setContentsMargins(0, 0, 0, 0)
        self.affix_layout.setSpacing(2)
        self.affix_container.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self.cooldown_label = _ElidedLabel("")
        self.cooldown_label.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.cooldown_label.setStyleSheet(
            f"font-size: {self._affix_fs}px; color: {yellow_stat_color()}; "
            "font-weight: 600;")
        self.cooldown_label.hide()
        self.affix_layout.addWidget(self.cooldown_label)
        layout.addWidget(self.affix_container)

        layout.addStretch()

    # ── 选中态 ──

    def _normal_border(self) -> str:
        """常态边框色：需要引起注意的卡片用强调色，其余按品质区分。"""
        if self._attention:
            return "palette(highlight)"
        return quality_border(bool(self._quality_bg))

    def set_attention(self, attention: bool) -> None:
        """用强调色边框标出这张卡片（如最优组合里需要更换的部位）。"""
        self._attention = attention
        if self._selected or self._hovered:
            return
        if self.lbl_info.text() == tr("未装备"):
            self._apply_style(_SLOT_STYLE_EMPTY)
        else:
            self._apply_style(_slot_style_normal(
                self._quality_bg or "palette(base)", self._normal_border()))

    def set_selected(self, selected: bool):
        self._selected = selected
        self.status_tags.set_visible("filtered", selected)
        bg = self._quality_bg or "palette(base)"
        if selected:
            self._apply_style(_slot_style_selected(bg))
        elif self.lbl_info.text() == tr("未装备"):
            self._apply_style(_SLOT_STYLE_EMPTY)
        else:
            self._apply_style(_slot_style_normal(bg, self._normal_border()))

    def resizeEvent(self, event):  # type: ignore[override]
        super().resizeEvent(event)
        self.lock_badge.reposition()

    def is_selected(self) -> bool:
        return self._selected

    def _apply_style(self, style: str):
        self.setStyleSheet(style)

    def enterEvent(self, event):
        if self._read_only:
            super().enterEvent(event)
            return
        self._hovered = True
        if not self._selected:
            self._apply_style(_slot_style_hovered(self._quality_bg or "palette(base)"))
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        if not self._selected:
            if self.lbl_info.text() == tr("未装备"):
                self._apply_style(_SLOT_STYLE_EMPTY)
            else:
                self._apply_style(_slot_style_normal(
                    self._quality_bg or "palette(base)", self._normal_border()
                ))
        super().leaveEvent(event)

    # ── 点击事件 ──

    def mousePressEvent(self, event):
        from .status_tab import EquipStatusTab
        # 只读卡片（分析对话框里的组合详情/转律建议）：对话框的父链能一路
        # 走到备战方案页，不拦下就会触发外面的部位筛选
        if self._read_only:
            if event is not None:
                event.accept()
            return
        # 仅左键触发部位筛选，右键留给 contextMenuEvent
        if event.button() == Qt.MouseButton.LeftButton:
            parent = self.parent()
            while parent and not isinstance(parent, EquipStatusTab):
                parent = parent.parent()
            if parent:
                parent._on_slot_clicked(self.slot_key)
        super().mousePressEvent(event)

    def contextMenuEvent(self, event):
        """右键菜单：已装备物品可卸载、养成或编辑，并可复制。"""
        from .status_tab import EquipStatusTab
        if self._read_only or not getattr(self, '_equip_data', None):
            event.ignore()
            return
        is_mock = (
            self._equip_data.get("_extra", {})
            .get("is_mock", False)
        )
        menu = QMenu(self)
        unequip_action = menu.addAction(tr("卸载"))
        edit_action = menu.addAction(tr("编辑") if is_mock else tr("养成"))
        edit_action.setToolTip(
            tr("编辑模拟装备数据") if is_mock
            else tr("记录扫描装备的转律、承音或培养"))
        copy_action = menu.addAction(tr("复制"))
        copy_action.setToolTip(tr("复制装备数据到创建对话框"))
        locked = self._equip_data.get("lock_status") == "locked"
        lock_action = menu.addAction(tr("解锁") if locked else tr("锁定"))
        lock_action.setToolTip(tr("解锁此装备") if locked else tr("锁定此装备"))
        properties_action = menu.addAction(tr("属性"))
        _add_dingyin_switch_action(
            menu, self._equip_data, self._dingyin_kind,
            self._request_dingyin_switch)
        clear_target_action = None
        if any(
            _transmute_target_text(self._equip_data.get(f"affix_{i}") or {})
            for i in range(1, 6)
        ):
            clear_target_action = menu.addAction(tr("清除转律目标"))
            clear_target_action.setToolTip(
                tr("删除该装备保存的模拟转律目标；影响所有引用此装备的方案"))
        action = menu.exec(event.globalPos())
        if clear_target_action is not None and action == clear_target_action:
            parent = self.parent()
            while parent and not isinstance(parent, EquipStatusTab):
                parent = parent.parent()
            if parent:
                parent._on_clear_transmute_target(self._equip_data)
        elif action == unequip_action:
            parent = self.parent()
            while parent and not isinstance(parent, EquipStatusTab):
                parent = parent.parent()
            if parent:
                parent._on_slot_unequip(self.slot_key)
        elif action == edit_action:
            parent = self.parent()
            while parent and not isinstance(parent, EquipStatusTab):
                parent = parent.parent()
            if parent:
                parent._on_slot_edit(self.slot_key)
        elif action == copy_action:
            parent = self.parent()
            while parent and not isinstance(parent, EquipStatusTab):
                parent = parent.parent()
            if parent:
                parent._on_copy_requested(self._equip_data, self._equip_data.get("_extra", {}).get("group_key", ""))
        elif action == lock_action:
            parent = self.parent()
            while parent and not isinstance(parent, EquipStatusTab):
                parent = parent.parent()
            if parent:
                parent._on_lock_requested(self._equip_data, not locked)
        elif action == properties_action:
            parent = self.parent()
            while parent and not isinstance(parent, EquipStatusTab):
                parent = parent.parent()
            if parent:
                parent._on_properties_requested(
                    self._equip_data, slot_key=self.slot_key)
        event.accept()

    def _request_dingyin_switch(self, kind: str) -> None:
        """装备槽右键切换只写当前备战方案的槽位选择。"""
        from .status_tab import EquipStatusTab

        parent = self.parent()
        while parent and not isinstance(parent, EquipStatusTab):
            parent = parent.parent()
        if isinstance(parent, EquipStatusTab):
            parent._on_dingyin_requested(
                self._equip_data, kind, slot_key=self.slot_key)

    # ── 数据填充 ──

    def set_empty(self):
        self.set_hypotheses([])
        self._quality_bg = None
        self._equip_data = {}
        self.lock_badge.set_locked(False)
        self.status_tags.set_visible("mock", False)
        self.illegal_badge.set_reasons([])
        self.lbl_name.setText(self._display_name)
        _set_quality(self.lbl_name, "")
        self.lbl_name.setStyleSheet(
            f"font-weight: bold; font-size: {self._name_fs}px;")
        self.lbl_info.setText(tr("未装备"))
        self.lbl_info.setStyleSheet(
            f"font-size: {self._level_fs}px; color: palette(mid);")
        self.lbl_equipment_set.clear()
        self._clear_affixes()
        self._finish_affixes({})
        if not self._selected:
            self._apply_style(_SLOT_STYLE_EMPTY)

    def set_equip(self, equip_data: dict, *, dingyin_kind: str = ""):
        self.set_hypotheses([])
        self._equip_data = equip_data
        self._dingyin_kind = dingyin_kind
        self.lock_badge.set_locked(
            equip_data.get("lock_status") == "locked")
        self.status_tags.set_visible(
            "mock", bool(equip_data.get("_extra", {}).get("is_mock", False)),
        )
        self.illegal_badge.set_reasons(illegal_reasons_of(equip_data))
        quality = equip_data.get("quality") or ""
        self._quality_bg = quality_bg(quality)

        name = equip_data.get("name", tr("未知"))
        self.lbl_name.setText(f"{self._display_name} · {name}")
        _set_quality(self.lbl_name, quality)
        self.lbl_name.setStyleSheet(
            f"font-weight: bold; font-size: {self._name_fs}px;")

        self._apply_level_line(self.lbl_info, equip_data)
        from ....core.config import get_game_config
        set_name = get_game_config().equipment_set_name(
            str(equip_data.get("equipment_set") or ""))
        self.lbl_equipment_set.setText(set_name)

        if not self._selected:
            bg = self._quality_bg or "palette(base)"
            self._apply_style(_slot_style_normal(bg, self._normal_border()))

        self._clear_affixes()
        self._add_affix_rows(equip_data, dingyin_kind=dingyin_kind)
        self._finish_affixes(equip_data)

    def update_lock_status(self, value: str) -> None:
        """原地更新单卡锁定状态，不重建卡片。"""
        self._equip_data["lock_status"] = value
        self.lock_badge.set_locked(value == "locked")

    def update_cooldown(self, value: str) -> None:
        """原地更新单卡冷却状态，不重建卡片。"""
        self._equip_data["cooldown_expires_at"] = value
        self._equip_data["cooldown_kind"] = (
            (self._equip_data.get("cooldown_kind") or "transmute")
            if value else "")
        self._equip_data["cooldown_state"] = "cooling" if value else ""
        _refresh_card_cooldown(self.cooldown_label, self._equip_data)
        _preserve_card_content_height(self.affix_container)

    def set_hypotheses(self, assumptions) -> None:
        """显示计算假设；装备数据本身始终保持原始值。"""
        labels = [str(value) for value in (assumptions or ()) if str(value)]
        self.set_note(tr_label('计算假设') + "、".join(labels) if labels else "")

    def set_note(self, text: str) -> None:
        """在卡片顶部显示一行说明文字（空则隐藏）。"""
        self.hypothesis_label.setText(text or "")
        self.hypothesis_label.setVisible(bool(text))


# ── 底部：背包装备卡片 ──────────────────────────────


class _CompactEquipCard(_AffixRowsMixin, QFrame):
    """紧凑装备卡片 —— 用于背包网格

    Signals:
        equip_requested(dict, str): 请求装备到槽位，参数为 (equip_data, group_key)
        edit_requested(dict, str): 请求编辑/养成装备，参数为 (equip_data, group_key)
        delete_requested(dict, str): 请求删除装备，参数为 (equip_data, group_key)
    """

    equip_requested = pyqtSignal(dict, str)
    edit_requested = pyqtSignal(dict, str)
    delete_requested = pyqtSignal(dict, str)
    copy_requested = pyqtSignal(dict, str)
    lock_requested = pyqtSignal(dict, bool)
    properties_requested = pyqtSignal(dict)
    dingyin_requested = pyqtSignal(dict, str)
    selection_changed = pyqtSignal(str, bool)

    def __init__(
        self,
        display_params: dict | None = None,
        parent=None,
        *,
        context_mode: Literal["full", "properties"] = "full",
        allow_dingyin_switch: bool = False,
    ):
        super().__init__(parent)
        self._context_mode = context_mode
        self._allow_dingyin_switch = allow_dingyin_switch
        dp = display_params or {}
        self._name_fs = dp.get("name_font_size", 13)
        self._level_fs = dp.get("level_font_size", 12)
        self._affix_fs = dp.get("affix_font_size", 11)

        # 装备数据和分组 key（用于右键菜单）
        self._equip_data: dict = {}
        self._group_key: str = ""
        self._quality_bg: str | None = None
        self._selection_mode = False
        self._selected = False

        self.setFrameShape(QFrame.Shape.StyledPanel)
        self._apply_card_style()
        self.setFixedHeight(dp.get("card_min_height", 180))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(tr("右键菜单"))

        self.lock_badge = _LockBadge(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(3)

        # 装备名 + 标签序列
        name_row = QHBoxLayout()
        name_row.setContentsMargins(
            0, 0, self.lock_badge.reserved_width, 0)
        name_row.setSpacing(6)
        self.selection_checkbox = QCheckBox()
        self.selection_checkbox.setToolTip(tr("选择要复制的模拟装备"))
        self.selection_checkbox.setVisible(False)
        self.selection_checkbox.toggled.connect(self._on_selection_toggled)
        name_row.addWidget(self.selection_checkbox)
        self.lbl_name = _ElidedLabel()
        self.lbl_name.setProperty("equipmentName", True)
        self.lbl_name.setProperty("quality", "")
        self.lbl_name.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.lbl_name.setStyleSheet(
            f"font-weight: bold; font-size: {self._name_fs}px;")
        name_row.addWidget(self.lbl_name, stretch=1)
        self.status_tags = _StatusTagBar()
        self.status_tags.define("mock", tr("模拟"))
        self.status_tags.define("loadout", tr("备战"))
        name_row.addWidget(self.status_tags)
        self.illegal_badge = _IllegalBadge()
        name_row.addWidget(self.illegal_badge)
        layout.addLayout(name_row)

        level_row = QHBoxLayout()
        level_row.setContentsMargins(0, 0, 0, 0)
        level_row.setSpacing(8)
        self.lbl_level = QLabel()
        self.lbl_level.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.lbl_level.setStyleSheet(
            f"font-size: {self._level_fs}px; color: palette(mid);")
        level_row.addWidget(self.lbl_level)
        level_row.addStretch(1)
        self.lbl_equipment_set = QLabel()
        self.lbl_equipment_set.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.lbl_equipment_set.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.lbl_equipment_set.setStyleSheet(
            f"font-size: {self._level_fs}px; color: palette(mid); "
            "font-weight: 600;")
        level_row.addWidget(self.lbl_equipment_set)
        layout.addLayout(level_row)

        line = QFrame()
        line.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        line.setFrameShape(QFrame.Shape.HLine)
        line.setStyleSheet("color: palette(midlight);")
        line.setFixedHeight(1)
        layout.addWidget(line)

        self.affix_container = QWidget()
        self.affix_container.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.affix_layout = QVBoxLayout(self.affix_container)
        self.affix_layout.setContentsMargins(0, 0, 0, 0)
        self.affix_layout.setSpacing(2)
        self.affix_container.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self.cooldown_label = _ElidedLabel("")
        self.cooldown_label.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.cooldown_label.setStyleSheet(
            f"font-size: {self._affix_fs}px; color: {yellow_stat_color()}; "
            "font-weight: 600;")
        self.cooldown_label.hide()
        self.affix_layout.addWidget(self.cooldown_label)
        layout.addWidget(self.affix_container)

        layout.addStretch()

    def resizeEvent(self, event):  # type: ignore[override]
        super().resizeEvent(event)
        self.lock_badge.reposition()

    def _apply_card_style(self, hovered: bool = False):
        selected = self._selection_mode and self._selected
        border = (
            "palette(highlight)" if selected
            else "palette(mid)" if hovered else "palette(midlight)"
        )
        width = 2 if hovered or selected else 1
        bg = self._quality_bg or "palette(base)"
        self.setStyleSheet(f"""
            _CompactEquipCard {{
                background-color: {bg};
                border: {width}px solid {border};
                border-radius: 6px;
                padding: 4px;
            }}
        """)

    def enterEvent(self, event):
        self._apply_card_style(hovered=True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._apply_card_style(hovered=False)
        super().leaveEvent(event)

    def contextMenuEvent(self, event):
        """右键菜单：所有装备卡片均弹出。"""
        if self._selection_mode:
            event.ignore()
            return
        if not self._equip_data:
            event.ignore()
            return
        self._show_context_menu(event.globalPos())
        event.accept()

    def mousePressEvent(self, event):
        if (self._selection_mode
                and event.button() == Qt.MouseButton.LeftButton):
            self.selection_checkbox.toggle()
            event.accept()
            return
        super().mousePressEvent(event)

    def set_selection_mode(self, enabled: bool, *, selected: bool = False) -> None:
        """切换批量选择模式；该模式下卡片只负责选中，不开放普通操作。"""
        self._selection_mode = enabled
        self.selection_checkbox.setVisible(enabled)
        self.selection_checkbox.blockSignals(True)
        self.selection_checkbox.setChecked(enabled and selected)
        self.selection_checkbox.blockSignals(False)
        self._selected = enabled and selected
        self.setToolTip(tr("点击选择要复制的装备") if enabled else tr("右键菜单"))
        self._apply_card_style()

    def _on_selection_toggled(self, checked: bool) -> None:
        self._selected = checked
        self._apply_card_style()
        fp = str(self._equip_data.get("_fp") or "")
        if fp:
            self.selection_changed.emit(fp, checked)

    def _show_context_menu(self, global_pos):
        """显示右键菜单：装备/编辑/复制/删除。

        用 popup() 而非 exec()：exec() 会跑嵌套事件循环，扫描期间
        equipment_changed 会在循环里重建网格并 deleteLater 掉本卡片，
        exec() 返回后对 self 的任何访问都落在已释放对象上（堆损坏）。
        popup() 立即返回；菜单是 self 的子对象，卡片没了菜单一起销毁，
        动作自然不会触发。装备数据按值捕获，避免期间被复用改写。
        """
        data = self._equip_data
        group = self._group_key
        is_mock = (data.get("_extra", {}) or {}).get("is_mock", False)

        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        entries = []
        if self._context_mode == "full":
            entries.append(
                (tr("装备"), tr("穿戴到对应槽位"), self.equip_requested))
            entries.append((
                tr("编辑") if is_mock else tr("养成"),
                tr("编辑模拟装备数据") if is_mock
                else tr("记录扫描装备的转律、承音或培养"),
                self.edit_requested,
            ))
            entries.append((tr("复制"), tr("复制装备数据到创建对话框"),
                            self.copy_requested))
            entries.append(
                (tr("删除"), tr("删除此装备"), self.delete_requested))
        for text, tip, signal in entries:
            action = menu.addAction(text)
            action.setToolTip(tip)
            action.triggered.connect(
                partial(self._emit_menu_action, signal, data, group))
        locked = data.get("lock_status") == "locked"
        lock_action = menu.addAction(
            tr("解锁") if locked else tr("锁定"))
        lock_action.setToolTip(
            tr("解锁此装备") if locked else tr("锁定此装备"))
        lock_action.triggered.connect(partial(
            self._emit_lock_action,
            self.lock_requested,
            data,
            not locked,
        ))
        properties_action = menu.addAction(tr("属性"))
        properties_action.setToolTip(tr("查看装备来源、指纹、原始等级和时间"))
        properties_action.triggered.connect(
            partial(self._emit_properties_action, self.properties_requested, data))
        if self._allow_dingyin_switch:
            _add_dingyin_switch_action(
                menu, data, resolve_dingyin_type(data),
                lambda kind: self.dingyin_requested.emit(data, kind))
        menu.popup(global_pos)

    @staticmethod
    def _emit_menu_action(signal, data, group, _checked=False) -> None:
        """菜单动作统一出口（triggered 会多传一个 checked 参数）。"""
        signal.emit(data, group)

    @staticmethod
    def _emit_properties_action(signal, data, _checked=False) -> None:
        signal.emit(data)

    @staticmethod
    def _emit_lock_action(signal, data, locked, _checked=False) -> None:
        signal.emit(data, locked)

    def set_equip(
        self, equip_data: dict, part_label: str,
        group_key: str = "", is_mock: bool = False,
        is_loadout: bool = False,
    ):
        # 存储装备数据和分组 key（用于右键菜单）
        self._equip_data = equip_data
        self._group_key = group_key
        self.lock_badge.set_locked(
            equip_data.get("lock_status") == "locked")

        quality = equip_data.get("quality") or ""
        self._quality_bg = quality_bg(quality)
        self._apply_card_style()

        name = equip_data.get("name", tr("未知"))
        self.lbl_name.setText(f"{part_label} · {name}")
        _set_quality(self.lbl_name, quality)
        self.lbl_name.setStyleSheet(
            f"font-weight: bold; font-size: {self._name_fs}px;")
        self.status_tags.set_visible(
            "mock",
            bool(is_mock or equip_data.get("_extra", {}).get("is_mock", False)),
        )
        self.status_tags.set_visible("loadout", is_loadout)
        self.illegal_badge.set_reasons(illegal_reasons_of(equip_data))

        self._apply_level_line(self.lbl_level, equip_data)
        from ....core.config import get_game_config
        set_name = get_game_config().equipment_set_name(
            str(equip_data.get("equipment_set") or ""))
        self.lbl_equipment_set.setText(set_name)

        self._clear_affixes()
        self._add_affix_rows(equip_data)
        self._finish_affixes(equip_data)

    def update_lock_status(self, value: str) -> None:
        """原地更新单卡锁定状态，不重建卡片。"""
        self._equip_data["lock_status"] = value
        self.lock_badge.set_locked(value == "locked")

    def update_cooldown(self, value: str) -> None:
        """原地更新单卡冷却状态，不重建卡片。"""
        self._equip_data["cooldown_expires_at"] = value
        self._equip_data["cooldown_kind"] = (
            (self._equip_data.get("cooldown_kind") or "transmute")
            if value else "")
        self._equip_data["cooldown_state"] = "cooling" if value else ""
        _refresh_card_cooldown(self.cooldown_label, self._equip_data)
        _preserve_card_content_height(self.affix_container)
