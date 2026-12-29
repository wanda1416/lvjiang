"""场景编辑器 —— 独立任务包（任务场景）加载与退出混入。

提供主场景 ↔ 任务场景双模式切换：
- 点击「加载任务场景」：选择独立任务包，通过 ContextVar 切入该任务包专属的
  ConfigResolver、SceneRegistry 与截图隔离目录（纯切根，不合并全局主场景）。
- 点击「退出任务场景」或关闭窗口：恢复原 ContextVar 作用域，还原主场景布局与 Tab。
"""
from __future__ import annotations

import functools
import inspect
import types
from contextlib import contextmanager
from typing import TYPE_CHECKING

from loguru import logger
from PyQt6.QtCore import QRect, QRectF, QSize, Qt
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
)

from ...core.config.resolver import LAYER_LOCAL
from ...core.layout.manager import LayoutConfigManager
from ...i18n import tr
from ...workflows.package import (
    TaskPackage,
    build_package_registry,
    create_package_resolver,
    discover_task_packages,
)
from ..widgets.button_styles import apply_button_style, apply_dialog_button_box_style
from ..widgets.theme import current_tokens
from ._host import _SceneEditorMixinBase
from .context import SceneEditorContext

if TYPE_CHECKING:

    from ...core.layout.models import Layout


def _format_package_subtitle(pkg: TaskPackage) -> str:
    """拼装副标题：路径为主，仅当 id 与目录末段不同才补充，避免重复。"""
    path_hint = (pkg.rel_dir or str(pkg.primary_dir)).replace("\\", "/")
    tail = path_hint.rstrip("/").rsplit("/", 1)[-1]
    parts = [path_hint]
    if pkg.id and pkg.id != tail:
        parts.append(pkg.id)
    desc_raw = (pkg.description or "").strip()
    if desc_raw:
        parts.append(desc_raw.splitlines()[0].strip())
    return "  ·  ".join(parts)


class _TaskPackageItemDelegate(QStyledItemDelegate):
    """双行圆角卡片委托：第一行展示名称/来源胶囊/版本，第二行展示路径与元信息。"""

    _CARD_HEIGHT = 64

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:  # noqa: N802
        return QSize(0, self._CARD_HEIGHT)

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index) -> None:  # noqa: N802
        if painter is None:
            return
        pkg = index.data(Qt.ItemDataRole.UserRole)
        if not isinstance(pkg, TaskPackage):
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

        inner = option.rect.adjusted(16, 10, -16, -10)
        top_h = 22
        bot_h = 18

        # 右侧版本号
        ver_text = f"v{pkg.version}" if pkg.version else ""
        ver_font = QFont(option.font)
        ver_font.setPointSizeF(9.0)
        ver_fm = QFontMetrics(ver_font)
        ver_w = ver_fm.horizontalAdvance(ver_text) if ver_text else 0
        right_edge = inner.right()
        if ver_text:
            ver_rect = QRect(right_edge - ver_w, inner.top(), ver_w, top_h)
            painter.setFont(ver_font)
            painter.setPen(QColor(t.text_muted))
            painter.drawText(
                ver_rect,
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                ver_text,
            )
            right_edge = ver_rect.left() - 10

        # 来源胶囊尺寸预估
        is_local = pkg.layer == LAYER_LOCAL
        layer_text = tr("本地") if is_local else tr("系统")
        badge_font = QFont(option.font)
        badge_font.setPointSizeF(8.5)
        badge_fm = QFontMetrics(badge_font)
        badge_w = badge_fm.horizontalAdvance(layer_text) + 14
        badge_h = 19

        # 第一行左侧：加粗任务名称
        title_font = QFont(option.font)
        title_font.setPointSizeF(10.5)
        title_font.setWeight(QFont.Weight.DemiBold)
        title_fm = QFontMetrics(title_font)
        max_title_w = max(40, right_edge - inner.left() - badge_w - 8)
        elided_title = title_fm.elidedText(
            pkg.name, Qt.TextElideMode.ElideRight, max_title_w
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

        # 来源胶囊紧跟任务名称右侧
        badge_x = inner.left() + actual_title_w + 8
        badge_y = inner.top() + (top_h - badge_h) // 2
        badge_rect = QRectF(badge_x, badge_y, badge_w, badge_h)
        badge_bg = QColor(t.info_surface if is_local else t.surface_alt)
        badge_fg = QColor(t.info if is_local else t.text_muted)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(badge_bg)
        painter.drawRoundedRect(badge_rect, 4.0, 4.0)
        painter.setFont(badge_font)
        painter.setPen(badge_fg)
        painter.drawText(
            badge_rect,
            int(Qt.AlignmentFlag.AlignCenter),
            layer_text,
        )

        # 第二行：路径与辅助信息（自动省略号，绝不溢出）
        sub_font = QFont(option.font)
        sub_font.setPointSizeF(9.0)
        sub_fm = QFontMetrics(sub_font)
        subtitle = _format_package_subtitle(pkg)
        elided_sub = sub_fm.elidedText(
            subtitle, Qt.TextElideMode.ElideRight, inner.width()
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


class _TaskPackagePickerDialog(QDialog):
    """选择要加载到场景管理的独立任务包。"""

    def __init__(self, packages: list[TaskPackage], parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("加载任务场景"))
        self.setMinimumSize(540, 420)
        self.resize(580, 460)
        self._selected: TaskPackage | None = None

        t = current_tokens()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 14)
        layout.setSpacing(10)

        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 2, 0)
        hint = QLabel(tr("选择独立任务包以查看和编辑其场景与布局"))
        hint.setStyleSheet(f"color: {t.text_muted}; font-size: 9.5pt;")
        header.addWidget(hint)
        header.addStretch()
        count_lbl = QLabel(tr("共 {n} 个").format(n=len(packages)))
        count_lbl.setStyleSheet(f"color: {t.text_muted}; font-size: 9pt;")
        header.addWidget(count_lbl)
        layout.addLayout(header)

        self._list = QListWidget()
        self._list.setItemDelegate(_TaskPackageItemDelegate(self._list))
        self._list.setFrameShape(QFrame.Shape.NoFrame)
        self._list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._list.setMouseTracking(True)
        self._list.setSpacing(2)
        self._list.setStyleSheet(
            "QListWidget { background: transparent; border: none; outline: none; }"
            "QListWidget::item { background: transparent; border: none; padding: 0px; }"
            "QListWidget::item:selected { background: transparent; }"
            "QListWidget::item:hover { background: transparent; }"
        )
        for pkg in packages:
            layer_tag = tr("本地") if pkg.layer == LAYER_LOCAL else tr("系统")
            ver = f" v{pkg.version}" if pkg.version else ""
            path_hint = (pkg.rel_dir or str(pkg.primary_dir)).replace("\\", "/")
            item = QListWidgetItem(pkg.name)
            item.setData(Qt.ItemDataRole.UserRole, pkg)
            tip_lines = [
                f"{pkg.name}{ver}  [{layer_tag}]",
                f"ID: {pkg.id}",
                f"路径: {path_hint}",
            ]
            if (pkg.description or "").strip():
                tip_lines.append((pkg.description or "").strip())
            item.setToolTip("\n".join(tip_lines))
            self._list.addItem(item)
        if self._list.count():
            self._list.setCurrentRow(0)
        self._list.itemDoubleClicked.connect(lambda _item: self._accept_current())
        layout.addWidget(self._list, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        apply_dialog_button_box_style(buttons)
        buttons.accepted.connect(self._accept_current)
        buttons.rejected.connect(self.reject)
        btn_row.addWidget(buttons)
        layout.addLayout(btn_row)

    def _accept_current(self) -> None:
        item = self._list.currentItem()
        if item is None:
            return
        self._selected = item.data(Qt.ItemDataRole.UserRole)
        self.accept()

    def selected_package(self) -> TaskPackage | None:
        return self._selected

class TaskPackageOpsMixin(_SceneEditorMixinBase):
    """场景编辑器主场景 / 任务场景双模式切换混入。"""

    _active_task_package: TaskPackage | None
    _editor_context: SceneEditorContext | None
    _saved_main_state: dict | None

    def _init_task_package_state(self) -> None:
        self._active_task_package = None
        self._editor_context = None
        self._saved_main_state = None

    @property
    def _package_scope_state(self) -> tuple[object, object, object] | None:
        ctx = getattr(self, "_editor_context", None)
        if ctx is None:
            return None
        return (ctx.resolver, ctx.registry, ctx.screenshots_dir)

    @contextmanager
    def _package_scope(self):
        """在本次操作期间切到任务包作用域，操作结束立刻还原为全局。

        ContextVar 是线程级状态：常驻会把整个主线程（主窗口的运行页、批量页、
        脚本发现）一起切走，表现为「打开任务场景后所有脚本都不见了」。所以作用域
        只在编辑器的调用栈内存在，退出即归还。
        """
        ctx = self._editor_context
        if ctx is None:
            yield
            return
        with ctx.activate():
            yield

    @property
    def active_task_package(self) -> TaskPackage | None:
        return self._active_task_package

    def _on_toggle_task_package(self) -> None:
        """顶栏右上角按钮回调：主场景模式下加载任务场景，任务模式下退出任务场景。"""
        if self._active_task_package is not None:
            self._exit_task_package_mode(restore_ui=True)
            return

        packages = discover_task_packages()
        if not packages:
            QMessageBox.information(
                self,  # type: ignore[arg-type]
                tr("未找到独立任务包"),
                tr(
                    "当前 workflows 目录下未发现包含 manifest.yaml 的独立任务包。\n"
                    "请将任务包文件夹放入 config/local/workflows/ 或 config/system/workflows/ 下后重试。"
                ),
            )
            return

        picker = _TaskPackagePickerDialog(packages, self)
        if picker.exec() != QDialog.DialogCode.Accepted:
            return
        pkg = picker.selected_package()
        if pkg is not None:
            self._enter_task_package_mode(pkg)

    def _enter_task_package_mode(self, pkg: TaskPackage) -> bool:
        """切入指定独立任务包的场景编辑模式。"""
        if not self._confirm_discard_changes(tr("加载任务场景")):
            return False

        # 先完整构造新包对象，失败时完全不影响当前所处模式与作用域
        try:
            pkg_resolver = create_package_resolver(pkg)
            pkg_registry = build_package_registry(pkg, pkg_resolver)
            from ...core.layout.screenshots import SCREENSHOTS_DIR
            pkg_screenshots = SCREENSHOTS_DIR / "packages" / pkg.id
        except Exception as exc:  # noqa: BLE001
            logger.exception("加载任务场景失败")
            # Mixin 宿主实际是 QDialog，静态视角下 self 只是本 mixin 类型
            QMessageBox.warning(self, tr("加载任务场景失败"), str(exc))  # type: ignore[arg-type]
            return False

        if self._saved_main_state is None:
            self._saved_main_state = {
                "manager": self._manager,
                "layout_key": self._current_layout.key if self._current_layout else "",
                "scene_key": self._get_current_scene_key(),
            }

        # 新包就绪后替换作用域；作用域不常驻，只在编辑器各次操作期间按需生效
        self._editor_context = SceneEditorContext(
            pkg_resolver, pkg_registry, pkg_screenshots
        )
        self._active_task_package = pkg

        self._manager = LayoutConfigManager()

        self._mark_all_scenes_clean()
        self._img_cache.clear()
        self._loaded_scenes.clear()
        self._scene_layout_paths.clear()
        self._current_layout: Layout | None = None

        self._rebuild_group_tabs()
        self._auto_load_active("")
        self._update_info_label()
        self._result_text.clear()

        self._btn_task_package.setText(tr("退出任务场景"))
        self._btn_task_package.setToolTip(tr("退出当前任务场景并返回全局主场景"))
        apply_button_style(self._btn_task_package, variant="danger")
        self.setWindowTitle(f"{tr('场景管理')} [{tr('任务场景')}：{pkg.name}]")
        self._status_bar.showMessage(
            tr("已加载任务场景：{name}").format(name=pkg.name)
        )
        logger.info("场景管理已切入任务场景模式: {} ({})", pkg.name, pkg.id)
        return True

    def _release_task_scope_tokens(self) -> None:
        self._editor_context = None
        for tab in getattr(self, "_tabs", {}).values():
            tab._editor_context = None
            tab._canvas._editor_context = None


    def _exit_task_package_mode(
        self, *, restore_ui: bool = True,
    ) -> bool:
        """退出任务场景模式，恢复主场景作用域与界面状态。"""
        if self._active_task_package is None:
            return True
        if restore_ui and not self._confirm_discard_changes(tr("退出任务场景")):
            return False

        exited_pkg = self._active_task_package
        self._active_task_package = None
        self._release_task_scope_tokens()

        saved = self._saved_main_state
        self._saved_main_state = None
        if saved is not None and saved.get("manager") is not None:
            self._manager = saved["manager"]

        if not restore_ui:
            logger.info("场景管理关闭时已释放任务场景作用域: {}", exited_pkg.id)
            return True

        self._mark_all_scenes_clean()
        self._img_cache.clear()
        self._loaded_scenes.clear()
        self._scene_layout_paths.clear()
        self._current_layout = None

        self._btn_task_package.setText(tr("加载任务场景"))
        self._btn_task_package.setToolTip(tr("加载独立任务包的场景与布局进行查看和调试"))
        apply_button_style(self._btn_task_package, variant="neutral")
        self.setWindowTitle(tr("场景管理"))

        prev_layout = str((saved or {}).get("layout_key") or "")
        prev_scene = str((saved or {}).get("scene_key") or "")
        self._rebuild_group_tabs()
        self._auto_load_active(prev_layout)
        if prev_scene:
            self._select_scene(prev_scene)
        self._update_info_label()
        self._result_text.clear()
        self._status_bar.showMessage(tr("已退出任务场景，恢复主场景"))
        logger.info("场景管理已退出任务场景模式: {} ({})", exited_pkg.name, exited_pkg.id)
        return True


#: 这些方法自己管理作用域（进入/退出/toggle），不能再包一层
_SCOPE_FREE = frozenset({
    "_enter_task_package_mode",
    "_exit_task_package_mode",
    "_on_toggle_task_package",
    "_init_task_package_state",
    "_package_scope",
    "_release_task_scope_tokens",
})


def scope_owner(widget):
    """向上找到持有任务包作用域的编辑器；没有则返回 None。"""
    visited: list[object] = []
    seen: set[int] = set()
    node = widget
    while node is not None and id(node) not in seen:
        # 持有强引用，防止 PyQt 临时包装对象（如两层 QTabWidget 的内部 QStackedWidget）
        # 在遍历期间被 GC 立刻回收并复用同一 id()，导致误判成环提前终止。
        visited.append(node)
        seen.add(id(node))
        if (
            callable(getattr(node, "_package_scope", None))
            and (
                getattr(node, "_editor_context", None) is not None
                or getattr(node, "_package_scope_state", None) is not None
            )
        ):
            return node
        node = node.parentWidget() if hasattr(node, "parentWidget") else None
    return None


def _in_package_scope(method):
    # PyQt 会把信号参数一并转发给槽函数，多余参数原本由 Qt 截断；包了 *args
    # 之后这一层变透明，必须自己按原方法的形参个数截断，否则
    # `x.clicked` 传进来的 checked 会把无参槽打成 TypeError。
    params = list(inspect.signature(method).parameters.values())
    variadic = any(p.kind is p.VAR_POSITIONAL for p in params)
    positional = sum(
        1 for p in params
        if p.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    )
    limit = None if variadic else max(positional - 1, 0)   # 减去 self

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        if limit is not None and len(args) > limit:
            args = args[:limit]
        owner = scope_owner(self)
        if owner is None:
            return method(self, *args, **kwargs)
        with owner._package_scope():
            return method(self, *args, **kwargs)

    return wrapper


def bind_package_scope(cls):
    """把编辑器的每个方法包进任务包作用域（无任务场景模式时零开销）。

    场景管理只改自己作用域：任务场景模式下它读写的都是包内解析器/注册表，
    调用结束立刻还原，主线程其余部分永远看到全局配置。
    """
    for name, attr in list(vars(cls).items()):
        if name in _SCOPE_FREE or name.startswith("__"):
            continue
        if not isinstance(attr, types.FunctionType):
            continue
        setattr(cls, name, _in_package_scope(attr))
    return cls
