"""单任务运行进度展示组件与多处紧凑文本格式化工具。

严格遵循两层 + 兜底展示规则：
- ``explicit``：脚本声明 ``provides: [progress]`` 且上报了 ``total > 0``，显示真实进度条（主色）与剩余时间。
- ``historical``：未声明显式进度且有效历史样本达标，显示推算进度条（浅色/超时警告色，封顶 95%）与 ``~`` 剩余时间。
- ``none``：不显示进度条和剩余时间，仅展示已运行时间与可选阶段说明。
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


def format_status_bar_progress(
    task_name: str,
    view: ProgressView | None,
    *,
    paused: bool = False,
) -> str:
    """主窗口底部状态栏使用的单行紧凑摘要。"""
    head = task_name or tr("运行中")
    if paused:
        return f"{tr('已暂停')} · {head}" if task_name else tr("已暂停")
    if view is None:
        return head
    parts = [head]
    if view.stage:
        parts.append(view.stage)
    if view.mode == "explicit":
        if view.total is not None and view.total > 0:
            parts.append(f"{view.current}/{view.total}")
        elif view.ratio is not None:
            parts.append(f"{int(view.ratio * 100)}%")
        if view.eta_ms is not None:
            parts.append(tr("剩 {time}").format(time=format_duration_ms(view.eta_ms)))
    elif view.mode == "historical":
        if view.overtime_ms > 0:
            parts.append(format_duration_ms(view.elapsed_ms))
            parts.append(
                tr("超时 +{time}").format(time=format_duration_ms(view.overtime_ms))
            )
        else:
            pct = int((view.ratio or 0.0) * 100)
            parts.append(f"~{pct}%")
            if view.eta_ms is not None:
                parts.append(
                    tr("剩 ~{time}").format(time=format_duration_ms(view.eta_ms))
                )
    else:
        parts.append(format_duration_ms(view.elapsed_ms))
    return " · ".join(parts)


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
    """紧凑的单任务运行进度卡片，用于日常页与批量进度页。"""

    def __init__(self, parent: QWidget | None = None, *, compact: bool = False) -> None:
        super().__init__(parent)
        self._compact = compact
        self._last_mode: str = "none"
        self._last_overtime: bool = False
        self._last_paused: bool = False
        self.setObjectName("TaskProgressWidget")
        self.setFrameShape(QFrame.Shape.StyledPanel)

        root = QVBoxLayout(self)
        margin_v = 5 if compact else 7
        margin_h = 8 if compact else 10
        root.setContentsMargins(margin_h, margin_v, margin_h, margin_v)
        root.setSpacing(4)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)
        self._title_label = QLabel()
        self._title_label.setTextFormat(Qt.TextFormat.PlainText)
        self._title_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred,
        )
        self._metric_label = QLabel()
        self._metric_label.setTextFormat(Qt.TextFormat.PlainText)
        self._metric_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        top.addWidget(self._title_label, 1)
        top.addWidget(self._metric_label, 0)
        root.addLayout(top)

        self._bar = QProgressBar()
        self._bar.setRange(0, 1000)
        self._bar.setValue(0)
        self._bar.setTextVisible(False)
        self._bar.setFixedHeight(5)
        bar_sp = self._bar.sizePolicy()
        bar_sp.setRetainSizeWhenHidden(True)
        self._bar.setSizePolicy(bar_sp)
        self._bar.hide()
        root.addWidget(self._bar)

        self._bottom_row = QWidget(self)
        bottom_sp = self._bottom_row.sizePolicy()
        bottom_sp.setRetainSizeWhenHidden(True)
        self._bottom_row.setSizePolicy(bottom_sp)
        bottom = QHBoxLayout(self._bottom_row)
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(6)
        self._detail_label = QLabel()
        self._detail_label.setTextFormat(Qt.TextFormat.PlainText)
        self._detail_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred,
        )
        self._time_label = QLabel()
        self._time_label.setTextFormat(Qt.TextFormat.PlainText)
        self._time_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        bottom.addWidget(self._detail_label, 1)
        bottom.addWidget(self._time_label, 0)
        self._bottom_row.hide()
        root.addWidget(self._bottom_row)

        self._apply_theme()
        get_theme_manager().theme_changed.connect(self._on_theme_changed)
        self.hide()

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
        self._metric_label.setStyleSheet(f"color: {t.text};")
        self._detail_label.setStyleSheet(f"color: {t.text_muted}; font-size: 12px;")
        time_color = t.warning if self._last_overtime else t.text_muted
        self._time_label.setStyleSheet(f"color: {time_color}; font-size: 12px;")

    def clear(self) -> None:
        """清空进度并隐藏组件。"""
        self._last_mode = "none"
        self._last_overtime = False
        self._last_paused = False
        self._title_label.setText("")
        self._metric_label.setText("")
        self._detail_label.setText("")
        self._time_label.setText("")
        self._bar.setValue(0)
        self._bar.hide()
        self._bottom_row.hide()
        self.setToolTip("")
        self.hide()

    def update_progress(
        self,
        view: ProgressView | None,
        *,
        task_name: str = "",
        paused: bool = False,
    ) -> None:
        """根据 ProgressView 刷新卡片内容与配色。"""
        if view is None:
            self.clear()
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
        self._title_label.setText(title)

        elapsed_str = format_duration_ms(view.elapsed_ms)

        if view.mode == "explicit":
            ratio = max(0.0, min(1.0, float(view.ratio or 0.0)))
            pct = int(ratio * 100)
            self._bar.setValue(int(round(ratio * 1000)))
            self._bar.show()
            if view.total is not None and view.total > 0:
                self._metric_label.setText(f"{view.current}/{view.total}")
            else:
                self._metric_label.setText(f"{pct}%")
            self._detail_label.setText(view.detail or elapsed_str)
            if paused:
                self._time_label.setText(tr("已暂停"))
            elif view.eta_ms is not None:
                self._time_label.setText(
                    tr("剩 {time}").format(time=format_duration_ms(view.eta_ms))
                )
            else:
                self._time_label.setText("")
            self._bottom_row.show()

        elif view.mode == "historical":
            ratio = max(0.0, min(0.95, float(view.ratio or 0.0)))
            pct = int(ratio * 100)
            self._bar.setValue(int(round(ratio * 1000)))
            self._bar.show()
            self._metric_label.setText(f"~{pct}%")
            self._detail_label.setText(view.detail or elapsed_str)
            if paused:
                self._time_label.setText(tr("已暂停"))
            elif view.overtime_ms > 0:
                self._time_label.setText(
                    tr("超时 +{time}").format(time=format_duration_ms(view.overtime_ms))
                )
            elif view.eta_ms is not None:
                self._time_label.setText(
                    tr("剩 ~{time}").format(time=format_duration_ms(view.eta_ms))
                )
            else:
                self._time_label.setText("")
            self._bottom_row.show()

        else:
            self._bar.hide()
            self._metric_label.setText(tr("已暂停") if paused else elapsed_str)
            if view.detail:
                self._detail_label.setText(view.detail)
                self._time_label.setText(elapsed_str if paused else "")
                self._bottom_row.show()
            else:
                self._detail_label.setText("")
                self._time_label.setText("")
                self._bottom_row.hide()

        self.setToolTip(format_progress_tooltip(task_name, view, paused=paused))
        self.show()
