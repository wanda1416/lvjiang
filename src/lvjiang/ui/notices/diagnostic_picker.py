"""诊断包筛选与选择对话框：在独立窗口中按类型、用户、任务与目录筛选会话。"""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QBrush, QColor, QDesktopServices
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from ...i18n import tr
from ...runtime.task_diagnostics_bundle import (
    MAX_UPLOAD_BYTES,
    DiagnosticSessionInfo,
    format_byte_size,
    format_session_time,
    list_diagnostic_sessions,
    write_thin_session,
)
from ...runtime.task_diagnostics_dump import (
    SESSION_KIND_BATCH,
    SESSION_KIND_MEMORY_EXPORT,
    SESSION_KIND_SINGLE,
)
from ..widgets.button_styles import apply_button_style, apply_compact_button_style
from ..widgets.combo_box import AutoWidthComboBox, ComboWidthMode
from .diagnostic_preview import DiagnosticBundlePreviewDialog


class DiagnosticBundlePickerDialog(QDialog):
    """独立诊断包筛选与选择弹窗。"""

    def __init__(
        self,
        *,
        dump_root: Path,
        diagnostics=None,
        current_selection: Path | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle(tr("选择诊断包"))
        self.resize(820, 520)
        self.setMinimumSize(660, 420)

        self._dump_root = Path(dump_root)
        self._diagnostics = diagnostics
        self._selected_path: Path | None = Path(current_selection) if current_selection else None
        self._sessions: list[DiagnosticSessionInfo] = []
        self._by_path: dict[str, DiagnosticSessionInfo] = {}

        self._build_ui()
        self.refresh_sessions(keep_path=self._selected_path)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        # ── 顶部筛选栏 ──
        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)

        self._category_combo = AutoWidthComboBox(width_mode=ComboWidthMode.FULL)
        for value, label in (
            ("all", tr("全部类型")),
            ("single", tr("单次任务")),
            ("batch", tr("批量诊断")),
            ("memory_export", tr("缓存导出")),
        ):
            self._category_combo.addItem(label, value)
        self._category_combo.currentIndexChanged.connect(self._apply_filter)
        filter_row.addWidget(self._category_combo)

        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText(tr("按用户、任务或目录筛选…"))
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(self._apply_filter)
        filter_row.addWidget(self._search_edit, 1)

        self._show_old_check = QCheckBox(tr("显示旧格式"))
        self._show_old_check.setChecked(False)
        self._show_old_check.toggled.connect(self._apply_filter)
        filter_row.addWidget(self._show_old_check)

        self._refresh_btn = QPushButton(tr("刷新"))
        self._refresh_btn.clicked.connect(lambda: self.refresh_sessions(keep_path=self._current_path()))
        apply_compact_button_style(self._refresh_btn, variant="neutral")
        filter_row.addWidget(self._refresh_btn)

        self._export_btn = QPushButton(tr("导出当前缓存"))
        self._export_btn.clicked.connect(self._export_cache)
        apply_compact_button_style(self._export_btn, variant="neutral")
        filter_row.addWidget(self._export_btn)
        layout.addLayout(filter_row)

        # ── 会话列表 ──
        self._table = QTreeWidget()
        self._table.setColumnCount(5)
        self._table.setHeaderLabels([
            tr("任务 / 类型"),
            tr("记录时间"),
            tr("帧数 / 体积"),
            tr("状态"),
            tr("目录"),
        ])
        self._table.setRootIsDecorated(False)
        self._table.setAlternatingRowColors(True)
        self._table.setUniformRowHeights(True)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        header = self._table.header()
        if header is not None:
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
            self._table.setColumnWidth(0, 230)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self._table.itemSelectionChanged.connect(self._on_selection_changed)
        self._table.itemDoubleClicked.connect(lambda _item, _col: self._accept_selected())
        layout.addWidget(self._table, 1)

        self._empty_label = QLabel()
        self._empty_label.setWordWrap(True)
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setStyleSheet("color: palette(mid); padding: 16px;")
        self._empty_label.setVisible(False)
        layout.addWidget(self._empty_label)

        self._hint_label = QLabel()
        self._hint_label.setWordWrap(True)
        self._hint_label.setStyleSheet("color: palette(mid); font-size: 12px;")
        layout.addWidget(self._hint_label)

        # ── 底栏按钮 ──
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self._preview_btn = QPushButton(tr("预览画面"))
        self._preview_btn.setEnabled(False)
        self._preview_btn.clicked.connect(self._preview_selected)
        self._open_dir_btn = QPushButton(tr("打开目录"))
        self._open_dir_btn.setEnabled(False)
        self._open_dir_btn.clicked.connect(self._open_selected_dir)
        self._thin_btn = QPushButton(tr("改为只提交最后一段"))
        self._thin_btn.setVisible(False)
        self._thin_btn.clicked.connect(self._thin_selected)
        apply_button_style(self._preview_btn)
        apply_button_style(self._open_dir_btn, self._thin_btn, variant="neutral")
        bottom.addWidget(self._preview_btn)
        bottom.addWidget(self._open_dir_btn)
        bottom.addWidget(self._thin_btn)
        bottom.addStretch(1)

        self._ok_btn = QPushButton(tr("确定"))
        self._ok_btn.setDefault(True)
        self._ok_btn.setEnabled(False)
        self._ok_btn.clicked.connect(self._accept_selected)
        self._cancel_btn = QPushButton(tr("取消"))
        self._cancel_btn.clicked.connect(self.reject)
        apply_button_style(self._ok_btn)
        apply_button_style(self._cancel_btn, variant="neutral")
        bottom.addWidget(self._ok_btn)
        bottom.addWidget(self._cancel_btn)
        layout.addLayout(bottom)

    def _active_writing_dir(self) -> Path | None:
        diagnostics = self._diagnostics
        if diagnostics is None:
            return None
        dumper = getattr(diagnostics, "dumper", None)
        if dumper is None or not getattr(dumper, "active", False):
            return None
        return getattr(dumper, "session_dir", None)

    def _sync_export_enabled(self) -> None:
        diagnostics = self._diagnostics
        has_frames = False
        if diagnostics is not None:
            history = getattr(diagnostics, "latest", None)
            has_frames = bool(history is not None and history.frames())
        self._export_btn.setEnabled(has_frames)
        self._export_btn.setToolTip(
            "" if has_frames else tr("当前没有可导出的内存帧")
        )

    def refresh_sessions(self, *, keep_path: Path | None = None) -> None:
        writing = self._active_writing_dir()
        self._sessions = list_diagnostic_sessions(
            self._dump_root, writing_dir=writing, include_old=True,
        )
        self._by_path = {str(info.path): info for info in self._sessions}
        self._sync_export_enabled()
        self._apply_filter(keep_path=keep_path)

    def _matches_filter(self, info: DiagnosticSessionInfo) -> bool:
        if info.old_format and not self._show_old_check.isChecked():
            return False
        category = str(self._category_combo.currentData() or "all")
        if category == "batch":
            if info.old_format or info.session_kind != SESSION_KIND_BATCH:
                return False
        elif category == "single":
            if info.old_format or info.session_kind != SESSION_KIND_SINGLE:
                return False
        elif category == "memory_export":
            if info.old_format or info.session_kind != SESSION_KIND_MEMORY_EXPORT:
                return False
        keyword = self._search_edit.text().strip().lower()
        if keyword:
            task_tokens = " ".join(
                f"{t.get('username', '')} {t.get('task_name', '')} {t.get('task_id', '')} {t.get('task_run_id', '')}"
                for t in info.tasks
            )
            haystack = " ".join((
                info.label,
                info.username,
                info.task_name,
                info.task_id,
                info.task_run_id,
                info.path.name,
                format_session_time(info.started_at),
                task_tokens,
            )).lower()
            if keyword not in haystack:
                return False
        return True

    @staticmethod
    def _status_text(info: DiagnosticSessionInfo) -> str:
        if info.old_format:
            return tr("旧格式，不支持")
        marks: list[str] = []
        if info.writing:
            marks.append(tr("仍在写入"))
        if info.over_upload_limit:
            marks.append(tr("超过 64MB"))
        if info.truncated:
            marks.append(tr("已截断"))
        if info.mid_start:
            marks.append(tr("中途开启"))
        return " · ".join(marks) if marks else tr("可上传")

    def _apply_filter(self, *_args, keep_path: Path | None = None) -> None:
        target = keep_path or self._current_path() or self._selected_path
        target_key = self._resolve_str(target) if target is not None else ""
        self._table.clear()

        filtered = [info for info in self._sessions if self._matches_filter(info)]
        has_any_new = any(not item.old_format for item in self._sessions)
        self._table.setVisible(bool(filtered))
        self._empty_label.setVisible(not filtered)
        if not filtered:
            if not has_any_new and not self._show_old_check.isChecked():
                self._empty_label.setText(tr(
                    "本地还没有可上传的诊断包。若要留下任务识别画面，请先在「工具 → 任务诊断」"
                    "开启内存记录或落盘后再回来。"
                ))
            else:
                self._empty_label.setText(tr("没有符合筛选条件的诊断包。"))

        matched_item: QTreeWidgetItem | None = None
        dim = QBrush(QColor("#888888"))
        for info in filtered:
            size_col = (
                "-"
                if info.old_format
                else tr("{n} 帧 · {size}").format(
                    n=info.frame_count, size=format_byte_size(info.nbytes),
                )
            )
            item = QTreeWidgetItem([
                info.label,
                format_session_time(info.started_at) or info.path.name,
                size_col,
                self._status_text(info),
                info.path.name,
            ])
            item.setData(0, Qt.ItemDataRole.UserRole, str(info.path))
            for col in range(5):
                item.setToolTip(col, str(info.path))
                if not info.selectable:
                    item.setForeground(col, dim)
            self._table.addTopLevelItem(item)
            if target_key and self._resolve_str(info.path) == target_key:
                matched_item = item

        if matched_item is not None:
            self._table.setCurrentItem(matched_item)
        elif self._table.topLevelItemCount() > 0:
            self._table.setCurrentItem(self._table.topLevelItem(0))
        self._on_selection_changed()

    @staticmethod
    def _resolve_str(path: Path) -> str:
        try:
            return str(path.resolve())
        except OSError:
            return str(path)

    def _current_path(self) -> Path | None:
        item = self._table.currentItem()
        if item is None:
            return None
        val = item.data(0, Qt.ItemDataRole.UserRole)
        return Path(val) if val else None

    def _current_info(self) -> DiagnosticSessionInfo | None:
        path = self._current_path()
        if path is None:
            return None
        return self._by_path.get(str(path))

    def _on_selection_changed(self) -> None:
        info = self._current_info()
        can_preview = bool(
            info is not None and not info.old_format and info.frame_count > 0
        )
        self._preview_btn.setEnabled(can_preview)
        self._open_dir_btn.setEnabled(bool(info is not None and info.path.exists()))
        self._thin_btn.setVisible(bool(info is not None and info.over_upload_limit))
        self._ok_btn.setEnabled(bool(info is not None and info.selectable))

        if info is None:
            self._hint_label.setText("")
        elif info.old_format:
            self._hint_label.setText(tr("旧格式目录不支持作为诊断包上传"))
        elif info.writing:
            self._hint_label.setText(tr("仍在写入，结束后或停止落盘后再附上"))
        elif info.over_upload_limit:
            self._hint_label.setText(tr("诊断包超过 64MB，可点「改为只提交最后一段」生成瘦包后再选"))
        elif len(info.tasks) > 1:
            parts: list[str] = []
            for t in info.tasks[:5]:
                who = "-".join(
                    p for p in (str(t.get("username") or "").strip(), str(t.get("task_name") or t.get("task_id") or "").strip()) if p
                ) or str(t.get("task_run_id") or "-")
                parts.append(f"{who}(#{t.get('start_index', '?')}-{t.get('end_index', '?')})")
            if len(info.tasks) > 5:
                parts.append("…")
            self._hint_label.setText(
                tr("包含 {n} 段任务：{tasks} · 目录：{path}").format(
                    n=len(info.tasks), tasks="、".join(parts), path=str(info.path),
                )
            )
        else:
            self._hint_label.setText(
                tr("目录：{path}").format(path=str(info.path))
            )

    def _export_cache(self) -> None:
        diagnostics = self._diagnostics
        if diagnostics is None:
            self._hint_label.setText(tr("当前没有可导出的内存帧"))
            return
        path = diagnostics.export_memory()
        if path is None:
            self._hint_label.setText(tr("当前没有可导出的内存帧"))
            self._sync_export_enabled()
            return
        self.refresh_sessions(keep_path=path)
        self._hint_label.setText(tr("已导出当前缓存：{name}").format(name=path.name))

    def _preview_selected(self) -> None:
        info = self._current_info()
        if info is None or info.old_format or not info.path.exists():
            return
        dialog = DiagnosticBundlePreviewDialog(info.path, self)
        dialog.exec()

    def _open_selected_dir(self) -> None:
        info = self._current_info()
        if info is not None and info.path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(info.path)))

    def _thin_selected(self) -> None:
        info = self._current_info()
        if info is None:
            return
        try:
            path = write_thin_session(info.path, max_bytes=MAX_UPLOAD_BYTES)
        except (OSError, ValueError) as exc:
            self._hint_label.setText(tr("瘦包失败：{error}").format(error=exc))
            return
        self.refresh_sessions(keep_path=path)
        self._hint_label.setText(tr("已生成只保留最后一段的瘦包：{name}").format(name=path.name))

    def _accept_selected(self) -> None:
        info = self._current_info()
        if info is None or not info.selectable:
            return
        self._selected_path = info.path
        self.accept()

    def selected_path(self) -> Path | None:
        return self._selected_path
