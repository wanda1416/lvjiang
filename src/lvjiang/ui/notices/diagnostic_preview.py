"""诊断包画面预览。复用任务诊断里的 WebP 解码，不另做第三套查看器。"""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
)

from ...i18n import tr
from ...runtime.task_diagnostics_bundle import (
    format_byte_size,
    inspect_session,
    session_frames,
)
from ..widgets.button_styles import (
    apply_compact_button_style,
    apply_dialog_button_box_style,
)


class DiagnosticBundlePreviewDialog(QDialog):
    """按 meta.jsonl 的 frame 行翻页浏览画面与元数据。"""

    def __init__(self, session_dir: Path, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("预览画面"))
        self.resize(720, 540)
        self._session_dir = session_dir
        self._info = inspect_session(session_dir)
        self._frames = session_frames(session_dir)
        self._index = max(0, len(self._frames) - 1)
        self._current_pixmap: QPixmap | None = None

        layout = QVBoxLayout(self)
        self._summary = QLabel(self._summary_text())
        self._summary.setWordWrap(True)
        layout.addWidget(self._summary)

        self._image = QLabel(tr("暂无画面"))
        self._image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._image.setMinimumSize(320, 200)
        self._image.setStyleSheet(
            "QLabel { background-color: #1e1e1e; color: #bdbdbd; border-radius: 4px; }"
        )
        layout.addWidget(self._image, 1)

        self._meta = QLabel("")
        self._meta.setWordWrap(True)
        layout.addWidget(self._meta)

        nav = QHBoxLayout()
        self._prev = QPushButton("<")
        self._next = QPushButton(">")
        apply_compact_button_style(self._prev, self._next, variant="neutral")
        self._slider = QSlider(Qt.Orientation.Horizontal)
        self._slider.setMinimum(0)
        self._slider.setMaximum(max(0, len(self._frames) - 1))
        self._index_label = QLabel("0 / 0")
        nav.addWidget(self._prev)
        nav.addWidget(self._slider, 1)
        nav.addWidget(self._next)
        nav.addWidget(self._index_label)
        layout.addLayout(nav)

        notice = QLabel(tr("请自行检查截图是否包含敏感信息。"))
        notice.setStyleSheet("color: #b06a00; font-size: 12px;")
        layout.addWidget(notice)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        apply_dialog_button_box_style(buttons)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._prev.clicked.connect(self._step_prev)
        self._next.clicked.connect(self._step_next)
        self._slider.valueChanged.connect(self._on_slider)
        self._render()

    def _summary_text(self) -> str:
        info = self._info
        if info is None:
            return tr("无法阅读该诊断包")
        parts = [
            info.label,
            tr("{n} 帧").format(n=info.frame_count),
            format_byte_size(info.nbytes),
            tr("目录 {name}").format(name=info.path.name),
        ]
        if info.truncated:
            parts.append(tr("已截断"))
        if info.mid_start:
            parts.append(tr("中途开启"))
        if not info.closed:
            parts.append(tr("未正常封口"))
        return " · ".join(parts)

    def _step_prev(self) -> None:
        if self._index > 0:
            self._index -= 1
            self._render()

    def _step_next(self) -> None:
        if self._index + 1 < len(self._frames):
            self._index += 1
            self._render()

    def _on_slider(self, value: int) -> None:
        self._index = value
        self._render()

    def _render(self) -> None:
        total = len(self._frames)
        self._slider.blockSignals(True)
        self._slider.setValue(self._index if total else 0)
        self._slider.setEnabled(total > 1)
        self._slider.blockSignals(False)
        self._prev.setEnabled(self._index > 0)
        self._next.setEnabled(self._index + 1 < total)
        self._index_label.setText(f"{self._index + 1 if total else 0} / {total}")
        if not total:
            self._current_pixmap = None
            self._image.setText(tr("暂无画面"))
            self._image.setPixmap(QPixmap())
            self._meta.setText("")
            return
        record = self._frames[self._index]
        path = record.get("path")
        pixmap = None
        if path is not None and path.is_file():
            from ..task_diagnostics_dialog import _decode_webp_pixmap

            pixmap = _decode_webp_pixmap(path.read_bytes())
        if pixmap is None or pixmap.isNull():
            self._current_pixmap = None
            self._image.setText(tr("画面无法解码"))
            self._image.setPixmap(QPixmap())
        else:
            self._current_pixmap = pixmap
            self._scale_pixmap()
        meta_text = tr("序号 {index}  ·  frame_seq={seq}  ·  source={source}  ·  {name}").format(
            index=record.get("index", self._index + 1),
            seq=record.get("frame_seq", ""),
            source=record.get("source", ""),
            name=record.get("filename", ""),
        )
        task_label = "-".join(
            p for p in (
                str(record.get("username") or "").strip(),
                str(record.get("task_name") or record.get("task_id") or "").strip(),
            ) if p
        )
        if task_label:
            meta_text = f"{meta_text}  ·  {task_label}"
        self._meta.setText(meta_text)

    def _scale_pixmap(self) -> None:
        if self._current_pixmap is None or self._current_pixmap.isNull():
            return
        avail = self._image.contentsRect().size()
        if avail.width() <= 1 or avail.height() <= 1:
            self._image.setText("")
            self._image.setPixmap(self._current_pixmap)
            return
        self._image.setText("")
        self._image.setPixmap(
            self._current_pixmap.scaled(
                avail,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self._scale_pixmap()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._scale_pixmap()
