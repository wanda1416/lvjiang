"""Application-wide theme support (light, paper, and dark).

The theme layer owns neutral UI colours.  Business colours (equipment quality,
success/warning/error states) may still be supplied by individual widgets, but
neutral backgrounds, borders, and text should come from the Qt palette or the
semantic dynamic properties styled here.
"""
from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass
from typing import Literal, cast

from loguru import logger
from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QApplication, QWidget

ThemeName = Literal["light", "paper", "dark"]
DEFAULT_THEME: ThemeName = "light"


@dataclass(frozen=True)
class ThemeTokens:
    is_dark: bool
    window: str
    surface: str
    surface_alt: str
    surface_hover: str
    surface_pressed: str
    border: str
    border_strong: str
    text: str
    text_muted: str
    text_disabled: str
    accent: str
    accent_hover: str
    accent_pressed: str
    selection_bg: str
    selection_text: str
    danger: str
    danger_surface: str
    warning: str
    warning_surface: str
    info: str
    info_surface: str
    success: str
    success_surface: str


LIGHT = ThemeTokens(
    is_dark=False,
    window="#f5f6f8",
    surface="#ffffff",
    surface_alt="#f0f2f4",
    surface_hover="#e7ebef",
    surface_pressed="#dce2e7",
    border="#d4d9de",
    border_strong="#aeb7c0",
    text="#202124",
    text_muted="#5f6368",
    text_disabled="#9aa0a6",
    accent="#0078d4",
    accent_hover="#106ebe",
    accent_pressed="#005a9e",
    selection_bg="#0078d4",
    selection_text="#ffffff",
    danger="#c62828",
    danger_surface="#ffebee",
    warning="#9a5a00",
    warning_surface="#fff3e0",
    info="#1557a0",
    info_surface="#e3f2fd",
    success="#247a3b",
    success_surface="#e8f5e9",
)

PAPER = ThemeTokens(
    is_dark=False,
    window="#f5f3ee",
    surface="#ffffff",
    surface_alt="#efece5",
    surface_hover="#e6e1d6",
    surface_pressed="#dad3c5",
    border="#dcd6ca",
    border_strong="#bdb5a6",
    text="#1c1b18",
    text_muted="#635f56",
    text_disabled="#9e988d",
    accent="#b45309",
    accent_hover="#9a4507",
    accent_pressed="#7c3705",
    selection_bg="#b45309",
    selection_text="#ffffff",
    danger="#be123c",
    danger_surface="#fce7ec",
    warning="#c2410c",
    warning_surface="#fef3e2",
    info="#0369a1",
    info_surface="#e6f4fb",
    success="#15803d",
    success_surface="#e7f6ec",
)

DARK = ThemeTokens(
    is_dark=True,
    window="#141418",
    surface="#1c1c22",
    surface_alt="#24242c",
    surface_hover="#2d2d37",
    surface_pressed="#363642",
    border="#32323d",
    border_strong="#4d4d5c",
    text="#edeae2",
    text_muted="#9b968c",
    text_disabled="#66635c",
    accent="#e5a93b",
    accent_hover="#f0be5e",
    accent_pressed="#c98f24",
    selection_bg="#7a4c12",
    selection_text="#f5f2ea",
    danger="#f87171",
    danger_surface="#3b1c22",
    warning="#fb923c",
    warning_surface="#3a2515",
    info="#38bdf8",
    info_surface="#162d3d",
    success="#34d399",
    success_surface="#153226",
)

@dataclass(frozen=True)
class ThemeSpec:
    key: ThemeName
    label: str
    icon: str
    tokens: ThemeTokens


THEME_SPECS: tuple[ThemeSpec, ...] = (
    ThemeSpec("light", "纯白", "☀", LIGHT),
    ThemeSpec("paper", "宣纸", "❖", PAPER),
    ThemeSpec("dark", "玄墨", "☾", DARK),
)
THEME_ORDER: tuple[ThemeName, ...] = tuple(spec.key for spec in THEME_SPECS)
THEMES: dict[ThemeName, ThemeTokens] = {spec.key: spec.tokens for spec in THEME_SPECS}
_SPECS_BY_KEY: dict[ThemeName, ThemeSpec] = {spec.key: spec for spec in THEME_SPECS}


def normalize_theme(value: object) -> ThemeName:
    """Return a supported theme name, falling back safely for old configs."""
    return cast(ThemeName, value) if value in THEMES else DEFAULT_THEME


def get_theme_spec(theme: object) -> ThemeSpec:
    """Return the normalized ThemeSpec for a theme key."""
    return _SPECS_BY_KEY[normalize_theme(theme)]


def current_tokens() -> ThemeTokens:
    """Safely return active ThemeTokens, falling back to LIGHT outside QApplication."""
    app = QApplication.instance()
    return LIGHT if not isinstance(app, QApplication) else get_theme_manager(app).tokens


def _palette(tokens: ThemeTokens) -> QPalette:
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: tokens.window,
        QPalette.ColorRole.WindowText: tokens.text,
        QPalette.ColorRole.Base: tokens.surface,
        QPalette.ColorRole.AlternateBase: tokens.surface_alt,
        QPalette.ColorRole.ToolTipBase: tokens.surface,
        QPalette.ColorRole.ToolTipText: tokens.text,
        QPalette.ColorRole.Text: tokens.text,
        QPalette.ColorRole.Button: tokens.surface_alt,
        QPalette.ColorRole.ButtonText: tokens.text,
        QPalette.ColorRole.BrightText: tokens.selection_text,
        QPalette.ColorRole.Highlight: tokens.selection_bg,
        QPalette.ColorRole.HighlightedText: tokens.selection_text,
        QPalette.ColorRole.Link: tokens.accent,
        QPalette.ColorRole.Mid: tokens.text_muted,
        QPalette.ColorRole.Midlight: tokens.border,
        QPalette.ColorRole.Dark: tokens.border_strong,
        QPalette.ColorRole.Shadow: tokens.window,
        QPalette.ColorRole.PlaceholderText: tokens.text_muted,
    }
    for role, colour in roles.items():
        palette.setColor(role, QColor(colour))
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(
            QPalette.ColorGroup.Disabled, role, QColor(tokens.text_disabled)
        )
    palette.setColor(
        QPalette.ColorGroup.Disabled,
        QPalette.ColorRole.Highlight,
        QColor(tokens.surface_pressed),
    )
    palette.setColor(
        QPalette.ColorGroup.Disabled,
        QPalette.ColorRole.HighlightedText,
        QColor(tokens.text_disabled),
    )
    return palette


def _stylesheet(t: ThemeTokens) -> str:
    """Build the global QSS. Qt QSS has no variables, so tokens are rendered."""
    seg_track = t.window if t.is_dark else t.surface_alt
    seg_active_bg = t.surface_hover if t.is_dark else t.surface
    seg_active_border = t.border_strong if t.is_dark else t.border
    return f"""
QWidget {{
    color: {t.text};
}}
QMainWindow, QDialog {{
    background-color: {t.window};
}}
QGroupBox {{
    border: 1px solid {t.border};
    border-radius: 6px;
    margin-top: 8px;
    padding-top: 6px;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 8px;
    padding: 0 4px;
}}
QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox,
QComboBox, QListView, QTreeView, QTableView, QListWidget, QTableWidget {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.border};
    border-radius: 4px;
    selection-background-color: {t.selection_bg};
    selection-color: {t.selection_text};
}}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QSpinBox:focus,
QDoubleSpinBox:focus, QComboBox:focus, QListView:focus, QTreeView:focus,
QTableView:focus {{
    border-color: {t.accent};
}}
QComboBox QAbstractItemView {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.border_strong};
    selection-background-color: {t.selection_bg};
    selection-color: {t.selection_text};
}}
QPushButton, QToolButton {{
    background-color: {t.surface_alt};
    color: {t.text};
    border: 1px solid {t.border};
    border-radius: 4px;
}}
QPushButton:hover, QToolButton:hover {{
    background-color: {t.surface_hover};
}}
QPushButton:pressed, QToolButton:pressed {{
    background-color: {t.surface_pressed};
}}
QPushButton:disabled, QToolButton:disabled {{
    color: {t.text_disabled};
    border-color: {t.border};
}}
QDialogButtonBox QPushButton {{
    padding: 6px 18px;
}}
QPushButton[btnVariant="action"] {{
    background-color: transparent;
    border: 1px solid {t.accent};
    color: {t.accent};
    border-radius: 5px;
    padding: 5px 11px;
    font-weight: 600;
}}
QPushButton[btnVariant="action"]:hover {{
    background-color: {t.surface_hover};
}}
QPushButton[btnVariant="action"]:pressed, QPushButton[btnVariant="action"]:checked {{
    background-color: {t.surface_pressed};
}}
QPushButton[btnVariant="action"]:disabled {{
    color: {t.text_disabled};
    border-color: {t.border};
}}
QPushButton[btnVariant="neutral"] {{
    background-color: {t.surface_alt};
    color: {t.text};
    border: 1px solid {t.border_strong};
    border-radius: 5px;
    padding: 5px 11px;
    font-weight: 600;
}}
QPushButton[btnVariant="neutral"]:hover {{
    background-color: {t.surface_hover};
}}
QPushButton[btnVariant="neutral"]:pressed, QPushButton[btnVariant="neutral"]:checked {{
    background-color: {t.surface_pressed};
}}
QPushButton[btnVariant="neutral"]:disabled {{
    color: {t.text_disabled};
    border-color: {t.border};
}}
QPushButton[btnVariant="danger"] {{
    background-color: {t.surface_alt};
    color: {t.danger};
    border: 1px solid {t.danger};
    border-radius: 5px;
    padding: 5px 11px;
    font-weight: 600;
}}
QPushButton[btnVariant="danger"]:hover {{
    background-color: {t.danger_surface};
}}
QPushButton[btnVariant="danger"]:pressed {{
    background-color: {t.danger};
    color: {t.selection_text};
}}
QPushButton[btnVariant="danger"]:disabled {{
    color: {t.text_disabled};
    border-color: {t.border};
}}
QPushButton[btnDensity="compact"] {{
    border-radius: 4px;
    padding: 4px 10px;
}}
/* 上面的 QWidget 规则给所有控件写死了 color，它会盖掉调色板里的 Disabled 分组，
   于是禁用的勾选框、单选和说明文字仍是常态色——看起来像「点不到」而不是「不可用」。
   按钮早就单独补过 :disabled，这里把其余带文字的控件一并补上。 */
QCheckBox:disabled, QRadioButton:disabled, QLabel:disabled,
QGroupBox:disabled, QGroupBox::title:disabled {{
    color: {t.text_disabled};
}}
QListWidget[navigation="true"] {{
    font-size: 14px;
    padding: 4px;
}}
QListWidget[navigation="true"]::item {{
    min-height: 24px;
    padding: 5px 10px;
    border-radius: 4px;
}}
QListWidget[navigation="true"]::item:hover {{
    background-color: {t.surface_hover};
}}
QListWidget[navigation="true"]::item:selected {{
    background-color: {t.selection_bg};
    color: {t.selection_text};
}}
/* 预设列表：没有这条规则时条目只有纯文字高度（实测 12px），上下零留白，
   一屏十几条挤成一团。行高与队列表格对齐，勾选框也才有地方落。 */
QListWidget[presetList="true"]::item {{
    min-height: 22px;
    padding: 3px 8px;
    border-radius: 4px;
}}
QListWidget[presetList="true"]::item:hover {{
    background-color: {t.surface_hover};
}}
/* 不在此处设置 color：Qt6 Fusion 下 ::item:selected 的 color 会覆盖条目 Text 角色，
   导致选中行的复选框勾选符号也被刷成 selection_text（浅色/纸墨主题为白色，在白底框里消失）；
   选中文字色由上方 QListWidget 的 selection-color 正常提供。 */
QListWidget[presetList="true"]::item:selected {{
    background-color: {t.selection_bg};
}}
/* 版本列表：行里只留「版本 + 来源 + 标记」，时间与大小走 tooltip，所以每行可以比
   导航列表更高更宽。一屏最多十几行，密度不重要——字小了反而要凑近看。 */
QListWidget[versionList="true"] {{
    font-size: 15px;
    padding: 6px;
    border: 1px solid {t.border};
    border-radius: 6px;
    background-color: {t.surface};
}}
QListWidget[versionList="true"]::item {{
    min-height: 34px;
    padding: 7px 14px;
    border-radius: 6px;
}}
QListWidget[versionList="true"]::item:hover {{
    background-color: {t.surface_hover};
}}
QListWidget[versionList="true"]::item:selected {{
    background-color: {t.selection_bg};
    color: {t.selection_text};
}}
/* 差异正文：读差异的是眼睛，不是滚动条。字号比默认大 2 号，行间也松一点；
   语义色由 render_diff_html 的内联样式给，这里只管字号与留白。 */
QTextBrowser[diffPreview="true"] {{
    font-size: 15px;
    padding: 6px;
}}
QTabWidget::pane {{
    border: 1px solid {t.border};
    background-color: {t.window};
}}
QTabBar::tab {{
    background-color: {t.surface_alt};
    color: {t.text_muted};
    border: 1px solid {t.border};
    padding: 6px 12px;
}}
QTabBar::tab:selected {{
    background-color: {t.surface};
    color: {t.text};
    border-bottom-color: {t.surface};
}}
QTabBar::tab:hover:!selected {{
    background-color: {t.surface_hover};
}}
QMenuBar {{
    background-color: {t.window};
    color: {t.text};
}}
QMenuBar::item {{
    padding: 6px 16px;
    background: transparent;
}}
QMenuBar::item:selected {{
    background-color: {t.surface_hover};
}}
QMenu {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.border_strong};
}}
QMenu::item {{ padding: 8px 32px; }}
QMenu::item:selected {{
    background-color: {t.selection_bg};
    color: {t.selection_text};
}}
QMenu::item:disabled {{
    background-color: transparent;
    color: {t.text_disabled};
}}
QMenu::separator {{
    height: 1px;
    background-color: {t.border};
    margin: 4px 8px;
}}
QToolTip {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.border_strong};
}}
QHeaderView::section {{
    background-color: {t.surface_alt};
    color: {t.text};
    border: none;
    border-right: 1px solid {t.border};
    border-bottom: 1px solid {t.border};
    padding: 4px;
}}
QStatusBar {{
    background-color: {t.window};
    color: {t.text_muted};
}}
QFrame[surface="card"] {{
    background-color: {t.surface};
    border: 1px solid {t.border};
    border-radius: 6px;
}}
QLabel[tone="muted"] {{ color: {t.text_muted}; }}
QLabel[tone="danger"] {{ color: {t.danger}; }}
QLabel[tone="warning"] {{ color: {t.warning}; }}
QLabel[tone="success"] {{ color: {t.success}; }}
QLabel[status="info"], QFrame[status="info"], QWidget[status="info"] {{
    color: {t.info}; background-color: {t.info_surface};
}}
QLabel[status="warning"], QFrame[status="warning"], QWidget[status="warning"] {{
    color: {t.warning}; background-color: {t.warning_surface};
}}
QLabel[status="danger"], QFrame[status="danger"], QWidget[status="danger"] {{
    color: {t.danger}; background-color: {t.danger_surface};
}}
QLabel[status="success"], QFrame[status="success"], QWidget[status="success"] {{
    color: {t.success}; background-color: {t.success_surface};
}}
QToolButton#themeToggleButton {{
    background: transparent;
    border: none;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 13px;
}}
QToolButton#themeToggleButton::menu-indicator {{
    image: none;
    width: 0px;
}}
QToolButton#themeToggleButton:hover {{ background-color: {t.surface_hover}; }}
QFrame[segmentedTrack="true"] {{
    background-color: {seg_track};
    border: 1px solid {t.border};
    border-radius: 6px;
}}
QPushButton[segmentedItem="true"] {{
    background-color: transparent;
    color: {t.text_muted};
    border: 1px solid transparent;
    border-radius: 4px;
    padding: 4px 10px;
    font-weight: 500;
}}
QPushButton[segmentedItem="true"]:hover:!checked:!disabled {{
    color: {t.text};
    background-color: {t.surface_hover};
}}
QPushButton[segmentedItem="true"]:checked {{
    background-color: {seg_active_bg};
    color: {t.accent};
    border: 1px solid {seg_active_border};
    font-weight: 700;
}}
QPushButton[segmentedItem="true"]:disabled {{
    color: {t.text_disabled};
}}
QPushButton[segmentedItem="true"]:checked:disabled {{
    background-color: {seg_active_bg};
    color: {t.text_disabled};
    border: 1px solid {t.border};
}}
"""


def _extension_stylesheet(tokens: ThemeTokens) -> str:
    """渲染已注册 app 的 QSS；单个扩展失败不影响基础主题。"""

    from ...runtime.plugins import get_plugin_host

    chunks: list[str] = []
    builders = get_plugin_host().theme_stylesheet_builders()
    for builder in builders:
        try:
            chunk = builder(tokens)
            if chunk:
                chunks.append(str(chunk))
        except Exception:  # noqa: BLE001
            logger.exception("app 主题扩展渲染失败")
    return "\n".join(chunks)


_DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1 = 19
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_BORDER_COLOR = 34
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36

_dwm_set_attr = None


def _dwm_set_window_attribute():
    """懒初始化 DwmSetWindowAttribute 绑定与 ctypes 签名。"""
    global _dwm_set_attr
    if _dwm_set_attr is None:
        fn = ctypes.windll.dwmapi.DwmSetWindowAttribute
        fn.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
        fn.restype = ctypes.c_long
        _dwm_set_attr = fn
    return _dwm_set_attr


def _colorref(hex_color: str) -> int:
    """将 #RRGGBB 转换为 Windows GDI/DWM 使用的 0x00BBGGRR COLORREF。"""
    color = QColor(hex_color)
    return (color.blue() << 16) | (color.green() << 8) | color.red()


def _apply_win32_titlebar(widget: QWidget, tokens: ThemeTokens) -> None:
    """同步 Windows 原生顶层窗口标题栏配色（Win11 精确着色，Win10 同步深浅）。"""
    if sys.platform != "win32":
        return
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return
    if app.platformName() in {"offscreen", "minimal"}:
        return
    if not isinstance(widget, QWidget) or not widget.isWindow():
        return
    flags = widget.windowFlags()
    if flags & Qt.WindowType.FramelessWindowHint:
        return
    if (flags & Qt.WindowType.WindowType_Mask) in (
        Qt.WindowType.Popup,
        Qt.WindowType.ToolTip,
    ):
        return
    if not widget.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
        return

    try:
        hwnd = int(widget.winId())
        if not hwnd:
            return
        dwm_set = _dwm_set_window_attribute()
        hwnd_ptr = ctypes.c_void_p(hwnd)
        dark = ctypes.c_int(1 if tokens.is_dark else 0)
        hr = dwm_set(
            hwnd_ptr,
            _DWMWA_USE_IMMERSIVE_DARK_MODE,
            ctypes.byref(dark),
            ctypes.sizeof(dark),
        )
        if hr != 0:
            dwm_set(
                hwnd_ptr,
                _DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1,
                ctypes.byref(dark),
                ctypes.sizeof(dark),
            )
        for attr, hex_color in (
            (_DWMWA_BORDER_COLOR, tokens.border_strong),
            (_DWMWA_CAPTION_COLOR, tokens.window),
            (_DWMWA_TEXT_COLOR, tokens.text),
        ):
            val = ctypes.c_uint32(_colorref(hex_color))
            dwm_set(hwnd_ptr, attr, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:  # noqa: BLE001 - 非关键装饰，绝不阻塞窗口显示
        pass


class ThemeManager(QObject):
    """Apply and broadcast application theme changes."""

    theme_changed = pyqtSignal(str)

    def __init__(self, app: QApplication):
        super().__init__(app)
        self._theme: ThemeName = DEFAULT_THEME
        # Fusion consistently honours custom palettes on Windows/Linux/macOS.
        app.setStyle("Fusion")
        app.installEventFilter(self)

    def eventFilter(self, watched, event):  # noqa: N802 - Qt override
        if watched is None or sip.isdeleted(watched):
            return False
        if (
            event is not None
            and event.type() in (QEvent.Type.Show, QEvent.Type.WinIdChange)
            and isinstance(watched, QWidget)
            and watched.isWindow()
        ):
            _apply_win32_titlebar(watched, self.tokens)
        return super().eventFilter(watched, event)

    @property
    def current(self) -> ThemeName:
        return self._theme

    @property
    def tokens(self) -> ThemeTokens:
        return THEMES[self._theme]

    def apply(self, theme: object) -> ThemeName:
        app = QApplication.instance()
        if not isinstance(app, QApplication):
            raise RuntimeError("Cannot apply a theme without QApplication")
        normalized = normalize_theme(theme)
        changed = normalized != self._theme
        self._theme = normalized
        app.setProperty("lvjiangTheme", normalized)
        app.setPalette(_palette(THEMES[normalized]))
        tokens = THEMES[normalized]
        app.setStyleSheet(_stylesheet(tokens) + _extension_stylesheet(tokens))
        for widget in app.topLevelWidgets():
            _apply_win32_titlebar(widget, tokens)
        if changed:
            self.theme_changed.emit(normalized)
        return normalized

    def toggle(self) -> ThemeName:
        index = THEME_ORDER.index(self._theme)
        return self.apply(THEME_ORDER[(index + 1) % len(THEME_ORDER)])


_manager: ThemeManager | None = None


def get_theme_manager(app: QApplication | None = None) -> ThemeManager:
    global _manager
    target_app = app or QApplication.instance()
    if _manager is not None and (
        sip.isdeleted(_manager)
        or (
            isinstance(target_app, QApplication)
            and _manager.parent() is not target_app
        )
    ):
        _manager = None
    if _manager is None:
        if not isinstance(target_app, QApplication):
            raise RuntimeError("ThemeManager requires a QApplication")
        _manager = ThemeManager(target_app)
    return _manager


def reset_theme_manager() -> None:
    """Drop the singleton reference and restore default app palette/stylesheet."""
    global _manager
    if _manager is not None:
        app = QApplication.instance()
        if isinstance(app, QApplication) and not sip.isdeleted(app):
            if not sip.isdeleted(_manager):
                app.removeEventFilter(_manager)
            app.setProperty("lvjiangTheme", None)
            app.setStyleSheet("")
            style = app.style()
            if style is not None:
                app.setPalette(style.standardPalette())
        _manager = None
