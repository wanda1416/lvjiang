"""配置界面共用的尺寸与布局辅助函数。"""

from __future__ import annotations

from collections.abc import Sequence

from PyQt6.QtWidgets import (
    QBoxLayout,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QSizePolicy,
    QWidget,
)

from .button_styles import apply_dialog_button_box_style
from .combo_box import (
    combo_contents_width,
    fit_combo_popup_to_contents,
    fit_combo_to_contents,
)

#: 定义类对话框共用的默认尺寸与最小尺寸：数据模型定义与历史版本必须一样大，
#: 免得同一个功能两个窗口一大一小、来回切还跳。
DEFINITION_DIALOG_SIZE = (1180, 800)
DEFINITION_DIALOG_MIN = (980, 640)

__all__ = [
    "DEFINITION_DIALOG_MIN",
    "DEFINITION_DIALOG_SIZE",
    "add_dialog_footer",
    "card_frame",
    "dialog_hint",
    "combo_contents_width",
    "fit_combo_popup_to_contents",
    "fit_combo_to_contents",
    "mark_navigation_list",
    "mark_preset_list",
    "configure_navigation_list",
    "config_field_card",
    "navigation_width_for_chars",
    "set_status_tone",
]


def mark_navigation_list(nav: QListWidget) -> None:
    """打上 navigation 标记，并立即让样式表对它生效。

    主题样式表里有 ``QListWidget[navigation="true"] { font-size: 14px }``，
    这条规则要等两件事都成立才落到控件上：``navigation`` 属性已设、控件已被
    polish。在那之前 ``fontMetrics()`` 返回的还是应用默认字体，比最终字体小
    一号——拿它算出来的宽度会偏窄（8 个汉字：90px vs 99px）。

    所以凡是要按字数算宽度的导航列表，都得先过这里再量。
    """
    nav.setProperty("navigation", True)
    nav.ensurePolished()


def mark_preset_list(presets: QListWidget) -> None:
    """打上 presetList 标记并立即抛光，让主题里的条目行高规则生效。

    没有这条规则时列表项只有纯文字高度（实测 12px），上下零留白；规则要等
    ``presetList`` 属性已设且控件已 polish 才落到控件上。
    """
    presets.setProperty("presetList", True)
    presets.ensurePolished()


def configure_navigation_list(
    nav: QListWidget, *, minimum_width: int
) -> None:
    """Apply the shared spacious navigation-list presentation."""
    mark_navigation_list(nav)
    nav.setMinimumWidth(minimum_width)
    nav.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
    nav.setSpacing(2)


def card_frame() -> QFrame:
    """带交替底色的分组卡片，用于把「一处设置/一条待裁决项」框在一起。

    颜色取自 ``palette(alternate-base)``，所以亮暗主题都跟着走；不要在调用方
    再写死颜色。内容布局由调用方自己加到这张卡片上。
    """
    frame = QFrame()
    frame.setProperty("configFieldCard", True)
    frame.setStyleSheet(
        'QFrame[configFieldCard="true"] {'
        ' background-color: palette(alternate-base);'
        ' border-radius: 6px;'
        '}'
    )
    return frame


def config_field_card(
    label: str,
    editor: QWidget,
    *,
    label_width: int = 150,
) -> QFrame:
    """Create the spacious single-setting row used by configuration panels.

    A plain ``QFormLayout`` visually collapses several unrelated settings into
    one dense block.  The established game-config presentation gives every
    setting its own alternate-surface region, so labels remain easy to scan
    even when the editor contains many similarly named fields.
    """
    frame = card_frame()
    row = QHBoxLayout(frame)
    row.setContentsMargins(14, 9, 14, 9)
    row.setSpacing(18)

    title = QLabel(label)
    title.setMinimumWidth(label_width)
    row.addWidget(title)

    editor.setSizePolicy(
        QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    row.addWidget(editor, stretch=1)
    return frame


def navigation_width_for_chars(nav: QListWidget, count: int) -> int:
    """按全角汉字数量计算导航栏宽度，并计入条目内边距与边框。

    量的是控件**当前**字体，所以必须在 :func:`mark_navigation_list` 之后调用，
    否则量到的是默认字体，理由见那边的说明。
    """
    return nav.fontMetrics().horizontalAdvance("汉" * count) + 32


def set_status_tone(label: QLabel, text: str, tone: str = "muted") -> None:
    """统一设置行内状态/校验文案与语义色调，由全局主题 QSS 自动重抛光。"""
    label.setText(text)
    label.setProperty("tone", tone)
    style = label.style()
    if style is not None:
        style.unpolish(label)
        style.polish(label)


def dialog_hint(text: str, *, tone: str = "muted") -> QLabel:
    """对话框顶部的说明文案：自动换行 + 语义色调（颜色由全局主题给）。

    标题已经在窗口标题栏上，说明文案只解释「这里为什么会有这一步」；用
    ``tone`` 区分普通说明与破坏性提醒，不要再写死内联字体颜色。
    """
    label = QLabel(text)
    label.setWordWrap(True)
    set_status_tone(label, text, tone)
    return label


def add_dialog_footer(
    container: QBoxLayout | QFormLayout,
    buttons: QDialogButtonBox,
    *,
    leading_widgets: Sequence[QWidget] = (),
    status_label: QLabel | None = None,
    status_tone: str = "danger",
) -> QLabel:
    """添加统一对话框底部栏：左侧常驻语义状态标签 + 右侧标准样式按钮组。"""
    apply_dialog_button_box_style(buttons)
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    label = status_label if status_label is not None else QLabel()
    if status_label is None:
        label.setProperty("tone", status_tone)
    layout.addWidget(label)
    layout.addStretch(1)
    for widget in leading_widgets:
        layout.addWidget(widget)
    layout.addWidget(buttons)
    if isinstance(container, QFormLayout):
        container.addRow(row)
    else:
        container.addWidget(row)
    return label
