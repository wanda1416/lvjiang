"""单任务运行进度展示组件与多处紧凑文本格式化工具。

严格遵循两层 + 兜底展示规则：
- ``explicit``：脚本声明 ``provides: [progress]`` 且上报了 ``total > 0``，显示真实进度条（主色）与剩余时间。
- ``historical``：未声明显式进度且有效历史样本达标，显示推算进度条（浅色/超时警告色，封顶 95%）与 ``~`` 剩余时间。
- ``none``：轨道留空，右侧只展示已运行时间；阶段说明放在悬停提示里。
"""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...i18n import tr
from ...workflows.progress import ProgressView, format_duration_ms
from ..widgets.theme import get_theme_manager


def format_target_state_progress(state_text: str, view: ProgressView | None) -> str:
    """多目标列表「状态」列的紧凑进度文案。"""
    if view is None or view.mode == "none":
        return state_text
    if view.mode == "explicit":
        if view.total is not None and view.total > 0:
            return f"{state_text} {view.current}/{view.total}"
        if view.ratio is not None:
            return f"{state_text} {int(view.ratio * 100)}%"
        return state_text
    if view.mode == "historical":
        if view.overtime_ms > 0:
            return f"{state_text} +{format_duration_ms(view.overtime_ms)}"
        if view.ratio is not None:
            return f"{state_text} ~{int(view.ratio * 100)}%"
    return state_text


def format_batch_cell_progress(status_text: str, view: ProgressView | None) -> str:
    """批量进度表「状态」列的紧凑单任务进度文案。"""
    return format_target_state_progress(status_text, view)


def format_progress_tooltip(
    task_name: str,
    view: ProgressView | None,
    *,
    paused: bool = False,
) -> str:
    """悬停提示：简明展示阶段、明细、均时与耗时。"""
    if view is None:
        return task_name
    lines: list[str] = []
    if task_name and view.stage:
        lines.append(f"{task_name} · {view.stage}")
    elif task_name or view.stage:
        lines.append(task_name or view.stage)
    if view.detail:
        lines.append(view.detail)
    if view.mode == "explicit" and view.total is not None and view.total > 0:
        pct = int((view.ratio or 0.0) * 100)
        unit_suffix = f" {view.unit}" if view.unit else ""
        lines.append(f"{view.current}/{view.total}{unit_suffix} ({pct}%)")
    elif view.mode == "historical":
        pct = int((view.ratio or 0.0) * 100)
        lines.append(
            tr("~{pct}%（均时 {est}）").format(
                pct=pct,
                est=format_duration_ms(view.estimated_ms or 0),
            )
        )
    elapsed_str = format_duration_ms(view.elapsed_ms)
    if paused:
        lines.append(f"{elapsed_str} · {tr('已暂停')}")
    elif view.overtime_ms > 0:
        lines.append(
            f"{elapsed_str} · "
            + tr("超时 +{time}").format(time=format_duration_ms(view.overtime_ms))
        )
    elif view.eta_ms is not None:
        eta_key = "剩 ~{time}" if view.mode == "historical" else "剩 {time}"
        lines.append(
            f"{elapsed_str} · "
            + tr(eta_key).format(time=format_duration_ms(view.eta_ms))
        )
    else:
        lines.append(elapsed_str)
    return "\n".join(lines)


class TaskProgressWidget(QFrame):
    """左侧页签上方的固定进度条。空闲也占同一高度，不随任务有无伸缩。"""

    def __init__(self, parent: QWidget | None = None, *, compact: bool = False) -> None:
        super().__init__(parent)
        del compact
        self._last_mode: str = "none"
        self._last_overtime: bool = False
        self._last_paused: bool = False
        self._title_full = ""
        self.setObjectName("TaskProgressWidget")
        self.setFrameShape(QFrame.Shape.NoFrame)

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(4)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        self._title_label = self._text_label()
        self._metric_label = self._text_label(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        self._metric_label.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed,
        )
        top.addWidget(self._title_label, 1)
        top.addWidget(self._metric_label, 0)
        root.addLayout(top)

        self._bar = QProgressBar()
        self._bar.setRange(0, 1000)
        self._bar.setValue(0)
        self._bar.setTextVisible(False)
        self._bar.setFixedHeight(6)
        self._bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        root.addWidget(self._bar)

        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(8)
        self._detail_label = self._text_label()
        self._time_label = self._text_label(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        self._time_label.setSizePolicy(
            QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed,
        )
        bottom.addWidget(self._detail_label, 1)
        bottom.addWidget(self._time_label, 0)
        root.addLayout(bottom)

        self._apply_theme()
        self._lock_height()
        get_theme_manager().theme_changed.connect(self._on_theme_changed)
        self.clear()

    def _on_theme_changed(self, _theme: str) -> None:
        self._apply_theme()

    def _apply_theme(self) -> None:
        t = get_theme_manager().tokens
        if self._last_paused:
            chunk_color = t.text_disabled
        elif self._last_mode == "explicit":
            chunk_color = t.accent
        elif self._last_mode == "historical":
            chunk_color = t.warning if self._last_overtime else t.info
        else:
            chunk_color = t.accent
        self.setStyleSheet(
            f"QFrame#TaskProgressWidget {{"
            f"  background-color: {t.surface_alt};"
            f"  border: 1px solid {t.border};"
            f"  border-radius: 6px;"
            f"}}"
            f"QProgressBar {{"
            f"  background-color: {t.border};"
            f"  border: none;"
            f"  border-radius: 2px;"
            f"}}"
            f"QProgressBar::chunk {{"
            f"  background-color: {chunk_color};"
            f"  border-radius: 2px;"
            f"}}"
        )
        self._title_label.setStyleSheet(f"color: {t.text}; font-weight: 600;")
        metric_color = t.warning if self._last_overtime else t.text
        self._metric_label.setStyleSheet(f"color: {metric_color};")
        self._detail_label.setStyleSheet(f"color: {t.text_muted};")
        time_color = t.warning if self._last_overtime else t.text_muted
        self._time_label.setStyleSheet(f"color: {time_color};")

    def _text_label(self, alignment: Qt.AlignmentFlag | None = None) -> QLabel:
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(False)
        label.setMinimumWidth(0)
        label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        if alignment is not None:
            label.setAlignment(alignment)
        return label

    def _lock_height(self) -> None:
        """按实际行高钉死外框。样式边框算在内，父布局不能再把它压扁。"""
        self.ensurePolished()
        labels = (
            self._title_label, self._metric_label,
            self._detail_label, self._time_label,
        )
        for label in labels:
            label.ensurePolished()
            label.setFixedHeight(max(label.sizeHint().height(), label.fontMetrics().height()))
        lay = self.layout()
        assert lay is not None
        lay.activate()
        height = lay.sizeHint().height() + 2
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._elide_title()

    def _set_title(self, text: str) -> None:
        self._title_full = text
        self._elide_title()

    def _elide_title(self) -> None:
        width = self._title_label.width()
        if width <= 0:
            self._title_label.setText(self._title_full)
            return
        self._title_label.setText(self._title_label.fontMetrics().elidedText(
            self._title_full, Qt.TextElideMode.ElideRight, width,
        ))

    def clear(self, *, others: int = 0) -> None:
        """回到空闲文案。高度不变，轨道留在原处。"""
        self._last_mode = "none"
        self._last_overtime = False
        self._last_paused = False
        self._apply_theme()
        title = tr("就绪")
        if others > 0:
            title = f"{title} · " + tr("另有 {count} 个任务运行").format(count=others)
        self._set_title(title)
        self._metric_label.setText("")
        self._detail_label.setText("")
        self._time_label.setText("")
        self._bar.setValue(0)
        self.setToolTip("")

    def update_progress(
        self,
        view: ProgressView | None,
        *,
        task_name: str = "",
        paused: bool = False,
        others: int = 0,
    ) -> None:
        """根据 ProgressView 刷新顶栏。``others`` 是当前目标以外仍在运行的数量。"""
        if view is None:
            self.clear(others=others)
            return

        overtime = view.overtime_ms > 0
        need_restyle = (
            (view.mode != self._last_mode)
            or (overtime != self._last_overtime)
            or (paused != self._last_paused)
        )
        self._last_mode = view.mode
        self._last_overtime = overtime
        self._last_paused = paused
        if need_restyle:
            self._apply_theme()

        title = task_name or tr("运行中")
        if view.stage:
            title = f"{title} · {view.stage}" if task_name else view.stage
        if others > 0:
            title = f"{title} · " + tr("另有 {count} 个任务运行").format(count=others)
        self._set_title(title)
        self._metric_label.setText(_metric_text(view))
        self._detail_label.setText(view.detail)
        self._time_label.setText(_time_tail(view, paused=paused) or format_duration_ms(view.elapsed_ms))
        if view.mode == "explicit":
            ratio = max(0.0, min(1.0, float(view.ratio or 0.0)))
        elif view.mode == "historical":
            ratio = max(0.0, min(0.95, float(view.ratio or 0.0)))
        else:
            ratio = 0.0
        self._bar.setValue(int(round(ratio * 1000)))
        self.setToolTip(format_progress_tooltip(task_name, view, paused=paused))


def _metric_text(view: ProgressView) -> str:
    """右上角只放步数或比例。剩余、超时和暂停在固定的底行。"""
    if view.mode == "explicit":
        if view.total is not None and view.total > 0:
            return f"{view.current}/{view.total}"
        if view.ratio is not None:
            return f"{int(float(view.ratio) * 100)}%"
    elif view.mode == "historical":
        return f"~{int(float(view.ratio or 0.0) * 100)}%"
    return ""


def _time_tail(view: ProgressView, *, paused: bool) -> str:
    if paused:
        return tr("已暂停")
    if view.overtime_ms > 0:
        return tr("超时 +{time}").format(time=format_duration_ms(view.overtime_ms))
    if view.eta_ms is None:
        return ""
    key = "剩 ~{time}" if view.mode == "historical" else "剩 {time}"
    return tr(key).format(time=format_duration_ms(view.eta_ms))
