"""任务诊断「模拟运行」页签：统一目录（logs/sim/）下的录制开关、原地编译与离线回放。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from PyQt6.QtCore import Qt, QThread, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QFontDatabase, QPixmap
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .. import constants
from ..i18n import tr
from ..runtime.task_diagnostics import TaskDiagnostics
from .widgets.button_styles import apply_compact_button_style


def _sim_root() -> Path:
    return constants.PROJECT_ROOT / "logs" / "sim"


def _sim_runs_root() -> Path:
    return _sim_root() / "_runs"


def _sim_ocr_cache_root() -> Path:
    return _sim_root() / "_ocr_cache"


def _resolve_workflow_for_case(case_dir: Path) -> Path | None:
    """从录制/用例目录推断默认 .wf 路径。"""
    bundle_meta = case_dir / "workflow_bundle" / "bundle.json"
    if bundle_meta.is_file():
        try:
            meta = json.loads(bundle_meta.read_text(encoding="utf-8"))
            entry = meta.get("entry")
            if isinstance(entry, str) and entry:
                candidate = case_dir / "workflow_bundle" / "workflows" / entry
                if candidate.is_file():
                    return candidate
        except Exception:
            pass
    scenario_file = case_dir / "scenario.json"
    if scenario_file.is_file():
        try:
            spec = json.loads(scenario_file.read_text(encoding="utf-8"))
            wf_rel = spec.get("workflow")
            if isinstance(wf_rel, str) and wf_rel:
                candidate = (case_dir / wf_rel).resolve()
                if candidate.is_file():
                    return candidate
        except Exception:
            pass
    return None


def _latest_frame_in_case(case_dir: Path, state_id: str | None = None) -> Path | None:
    """返回指定状态帧或目录内最新一张 PNG 帧，用于右侧预览区展示。"""
    scenario_file = case_dir / "scenario.json"
    if state_id and scenario_file.is_file():
        try:
            spec = json.loads(scenario_file.read_text(encoding="utf-8"))
            rel = spec.get("states", {}).get(state_id, {}).get("frame")
            if isinstance(rel, str) and rel:
                candidate = (case_dir / rel).resolve()
                if candidate.is_file():
                    return candidate
        except Exception:
            pass
    frames_dir = case_dir / "frames"
    if frames_dir.is_dir():
        pngs = sorted(frames_dir.glob("*.png"))
        if pngs:
            return pngs[-1]
    return None


class _SimRunWorker(QThread):
    completed = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(
        self,
        *,
        case_dir: Path,
        workflow: Path | None,
        box_pad: int,
        use_ocr_cache: bool,
        timeout: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._case_dir = case_dir
        self._workflow = workflow
        self._box_pad = box_pad
        self._use_ocr_cache = use_ocr_cache
        self._timeout = timeout

    def run(self) -> None:
        try:
            from ..runtime.simulation.recording import compile_tape
            from ..runtime.simulation.runner import run_cases

            case_dir = self._case_dir.resolve()
            if (case_dir / "manifest.json").is_file():
                wf = self._workflow or _resolve_workflow_for_case(case_dir)
                if wf is None or not wf.is_file():
                    raise FileNotFoundError(
                        "未找到对应的 .wf 脚本，请手动选择目标 .wf 文件"
                    )
                # 录制与编译产物合在同一个目录（原地生成/更新 scenario.json，不拷贝 PNG）
                compile_tape(
                    case_dir,
                    None,
                    workflow=wf,
                    auto_chain=True,
                    box_pad=self._box_pad,
                )
            elif not (case_dir / "scenario.json").is_file():
                raise FileNotFoundError(
                    "所选目录既不包含 manifest.json，也不包含 scenario.json"
                )

            out_root = _sim_runs_root()
            out_root.mkdir(parents=True, exist_ok=True)
            cache_dir = _sim_ocr_cache_root() if self._use_ocr_cache else None
            results = run_cases(
                [case_dir],
                out_root,
                jobs=1,
                timeout=float(self._timeout),
                ocr_cache=cache_dir,
            )
            payload = dict(results[0]) if results else {"status": "failed"}
            payload["sim_case_dir"] = str(case_dir)
            self.completed.emit(payload)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class SimulationPanel(QWidget):
    """离线仿真录制开关 + 原地编译/回放控制台（统一目录 logs/sim/）。"""

    def __init__(
        self,
        diagnostics: TaskDiagnostics,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._diagnostics = diagnostics
        self._worker: _SimRunWorker | None = None
        self._last_case_dir: Path | None = None
        self._preview_pixmap: QPixmap | None = None

        root = QVBoxLayout(self)
        root.setSpacing(8)

        # ── 1. 真机录制开关 ──
        rec_group = QGroupBox(tr("1. 真机全量录制"))
        rec_row = QHBoxLayout(rec_group)
        rec_row.setSpacing(8)
        self.record_check = QCheckBox(
            tr("开启离线仿真全量录制（落盘到 logs/sim/<任务名_时间>/）")
        )
        self.record_check.setChecked(diagnostics.sim_record_enabled)
        self.record_check.setToolTip(
            tr(
                "勾选后，主界面执行单任务时会把无损 PNG、动作流与上下文落盘到 "
                "logs/sim/<任务名_时间>/，原地编译即可直接离线重放。"
            )
        )
        rec_row.addWidget(self.record_check, 1)

        self.btn_open_sim_dir = QPushButton(tr("打开目录"))
        apply_compact_button_style(self.btn_open_sim_dir, variant="neutral")
        rec_row.addWidget(self.btn_open_sim_dir)

        self.btn_refresh = QPushButton(tr("刷新列表"))
        apply_compact_button_style(self.btn_refresh, variant="neutral")
        rec_row.addWidget(self.btn_refresh)
        root.addWidget(rec_group)

        # ── 2. 选择用例并离线运行 ──
        run_group = QGroupBox(tr("2. 选择仿真用例并运行"))
        run_layout = QVBoxLayout(run_group)
        run_layout.setSpacing(6)

        src_row = QHBoxLayout()
        src_row.setSpacing(6)
        src_row.addWidget(QLabel(tr("仿真用例")))
        self.source_combo = QComboBox()
        self.source_combo.setEditable(True)
        self.source_combo.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        src_row.addWidget(self.source_combo, 1)
        self.btn_browse_source = QPushButton(tr("浏览..."))
        apply_compact_button_style(self.btn_browse_source, variant="neutral")
        src_row.addWidget(self.btn_browse_source)
        run_layout.addLayout(src_row)

        wf_row = QHBoxLayout()
        wf_row.setSpacing(6)
        wf_row.addWidget(QLabel(tr("目标 .wf")))
        self.workflow_edit = QLineEdit()
        self.workflow_edit.setPlaceholderText(
            tr("留空则自动使用录制包内的 workflow_bundle 入口脚本")
        )
        wf_row.addWidget(self.workflow_edit, 1)
        self.btn_browse_wf = QPushButton(tr("选择 .wf"))
        apply_compact_button_style(self.btn_browse_wf, variant="neutral")
        wf_row.addWidget(self.btn_browse_wf)
        run_layout.addLayout(wf_row)

        opt_row = QHBoxLayout()
        opt_row.setSpacing(10)
        opt_row.addWidget(QLabel(tr("容差扩边")))
        self.box_pad_spin = QSpinBox()
        self.box_pad_spin.setRange(0, 200)
        self.box_pad_spin.setValue(60)
        self.box_pad_spin.setSuffix(" px")
        self.box_pad_spin.setToolTip(
            tr("原地编译时在真机点击落点四周扩展的像素容差（覆盖真机点击随机偏移，0 为严格精确）")
        )
        opt_row.addWidget(self.box_pad_spin)

        opt_row.addWidget(QLabel(tr("超时")))
        self.timeout_spin = QSpinBox()
        self.timeout_spin.setRange(10, 600)
        self.timeout_spin.setValue(120)
        self.timeout_spin.setSuffix(" s")
        opt_row.addWidget(self.timeout_spin)

        self.ocr_cache_check = QCheckBox(tr("启用本地 OCR 缓存（加速复跑）"))
        self.ocr_cache_check.setChecked(True)
        self.ocr_cache_check.setToolTip(
            tr("本地快速复跑可开启；发版/CI 全量回归请取消勾选以执行真推理")
        )
        opt_row.addWidget(self.ocr_cache_check)
        opt_row.addStretch(1)

        self.btn_run = QPushButton(tr("模拟运行"))
        apply_compact_button_style(self.btn_run, variant="action")
        opt_row.addWidget(self.btn_run)

        self.btn_open_output = QPushButton(tr("打开输出"))
        self.btn_open_output.setEnabled(False)
        apply_compact_button_style(self.btn_open_output, variant="neutral")
        opt_row.addWidget(self.btn_open_output)
        run_layout.addLayout(opt_row)
        root.addWidget(run_group)

        # ── 3. 运行结果与画面预览 ──
        res_group = QGroupBox(tr("3. 运行结果与画面预览"))
        res_layout = QVBoxLayout(res_group)
        res_layout.setSpacing(6)

        self.status_label = QLabel(tr("就绪：选择仿真用例后点击「模拟运行」。"))
        self.status_label.setWordWrap(True)
        res_layout.addWidget(self.status_label)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.output_text = QPlainTextEdit()
        self.output_text.setReadOnly(True)
        self.output_text.setFont(
            QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        )
        self.output_text.setPlaceholderText(tr("模拟运行结果（result.json）将显示在这里"))
        splitter.addWidget(self.output_text)

        self.diff_label = QLabel(tr("暂无预览帧"))
        self.diff_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.diff_label.setFrameShape(QLabel.Shape.StyledPanel)
        self.diff_label.setStyleSheet(
            "QLabel { background-color: #1e1e1e; color: #bdbdbd; border-radius: 4px; }"
        )
        self.diff_label.setMinimumSize(260, 180)
        splitter.addWidget(self.diff_label)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        res_layout.addWidget(splitter, 1)
        root.addWidget(res_group, 1)

        # ── 信号绑定 ──
        self.record_check.toggled.connect(self._diagnostics.set_sim_record_enabled)
        self.btn_open_sim_dir.clicked.connect(self._open_sim_dir)
        self.btn_refresh.clicked.connect(self.refresh_sources)
        self.btn_browse_source.clicked.connect(self._browse_source)
        self.btn_browse_wf.clicked.connect(self._browse_workflow)
        self.source_combo.currentIndexChanged.connect(self._on_source_changed)
        self.btn_run.clicked.connect(self._start_run)
        self.btn_open_output.clicked.connect(self._open_output_dir)

        self.refresh_sources()

    def refresh_sources(self) -> None:
        """扫描 logs/sim/ 下的全部仿真用例目录（录制与编译合并在同一目录）。"""
        items: list[tuple[float, str, Path]] = []
        root_dir = _sim_root()
        if root_dir.is_dir():
            for child in root_dir.iterdir():
                if not child.is_dir() or child.name.startswith("_"):
                    continue
                marker = (
                    child / "scenario.json"
                    if (child / "scenario.json").is_file()
                    else (child / "manifest.json")
                )
                if not marker.is_file():
                    continue
                try:
                    mtime = marker.stat().st_mtime
                except OSError:
                    mtime = 0.0
                items.append((mtime, child.name, child))
        items.sort(key=lambda it: it[0], reverse=True)

        current_path = self._selected_source_path()
        self.source_combo.blockSignals(True)
        self.source_combo.clear()
        for _, name, path in items:
            self.source_combo.addItem(name, str(path))
        if current_path is not None:
            for i in range(self.source_combo.count()):
                if Path(str(self.source_combo.itemData(i))) == current_path:
                    self.source_combo.setCurrentIndex(i)
                    break
        self.source_combo.blockSignals(False)
        self._on_source_changed()

    def _selected_source_path(self) -> Path | None:
        idx = self.source_combo.currentIndex()
        if idx >= 0:
            data = self.source_combo.itemData(idx)
            if isinstance(data, str) and data.strip():
                if self.source_combo.currentText() == self.source_combo.itemText(idx):
                    return Path(data)
        raw = self.source_combo.currentText().strip()
        return Path(raw) if raw else None

    def _on_source_changed(self) -> None:
        source = self._selected_source_path()
        if source is None or not source.is_dir():
            self._show_preview_image(None, tr("暂无预览帧"))
            return
        wf = _resolve_workflow_for_case(source)
        if wf is not None:
            self.workflow_edit.setText(str(wf))
        # 选中用例后立即展示最新缓存帧，不再空白黑屏
        frame_path = _latest_frame_in_case(source)
        self._show_preview_image(frame_path, tr("该用例目录暂无可预览帧"))

    def _browse_source(self) -> None:
        start_dir = _sim_root()
        start_dir.mkdir(parents=True, exist_ok=True)
        chosen = QFileDialog.getExistingDirectory(
            self, tr("选择仿真用例目录"), str(start_dir)
        )
        if chosen:
            self.source_combo.setEditText(chosen)
            self._on_source_changed()

    def _browse_workflow(self) -> None:
        wf_root = constants.PROJECT_ROOT / "config" / "system" / "workflows"
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            tr("选择目标工作流 (.wf)"),
            str(wf_root if wf_root.is_dir() else constants.PROJECT_ROOT),
            "Workflow (*.wf);;All Files (*)",
        )
        if chosen:
            self.workflow_edit.setText(chosen)

    def _open_sim_dir(self) -> None:
        target = _sim_root()
        target.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _open_output_dir(self) -> None:
        if self._last_case_dir is not None and self._last_case_dir.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._last_case_dir)))

    def _set_running(self, running: bool) -> None:
        self.btn_run.setEnabled(not running)
        self.btn_refresh.setEnabled(not running)
        self.btn_browse_source.setEnabled(not running)
        self.btn_browse_wf.setEnabled(not running)
        self.source_combo.setEnabled(not running)
        self.btn_run.setText(tr("运行中...") if running else tr("模拟运行"))

    def _start_run(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        source = self._selected_source_path()
        if source is None or not source.is_dir():
            self.status_label.setText(tr("请先选择一个有效的仿真用例目录。"))
            return
        wf_raw = self.workflow_edit.text().strip()
        wf_path = Path(wf_raw) if wf_raw else None
        self.output_text.clear()
        self.status_label.setText(tr("正在离线模拟运行：") + source.name)
        self._set_running(True)

        worker = _SimRunWorker(
            case_dir=source,
            workflow=wf_path,
            box_pad=self.box_pad_spin.value(),
            use_ocr_cache=self.ocr_cache_check.isChecked(),
            timeout=self.timeout_spin.value(),
            parent=self,
        )
        worker.completed.connect(self._on_run_completed)
        worker.failed.connect(self._on_run_failed)
        worker.finished.connect(self._on_worker_finished)
        self._worker = worker
        worker.start()

    def _on_run_completed(self, result: dict[str, Any]) -> None:
        status = str(result.get("status", "failed"))
        code = str(result.get("code", ""))
        vsec = result.get("virtual_seconds", "-")
        cached = result.get("cached", 0)
        tol = result.get("tolerated_mismatch", 0)
        summary = (
            f"状态: {status.upper()}"
            + (f" ({code})" if code else "")
            + f" | 虚拟耗时: {vsec}s | OCR 缓存命中: {cached} | 宽容失配: {tol}"
        )
        self.status_label.setText(summary)
        self.output_text.setPlainText(
            json.dumps(result, ensure_ascii=False, indent=2)
        )

        case_dir_raw = result.get("case_directory")
        self._last_case_dir = Path(case_dir_raw) if case_dir_raw else None
        self.btn_open_output.setEnabled(
            self._last_case_dir is not None and self._last_case_dir.exists()
        )

        # 优先展示动作失配 Diff 图；否则展示终态/最新帧
        diff_name = result.get("mismatch_diff")
        if diff_name and self._last_case_dir is not None:
            diff_path = self._last_case_dir / str(diff_name)
            if diff_path.is_file():
                self._show_preview_image(diff_path, "")
                return

        sim_case_raw = result.get("sim_case_dir")
        sim_case = Path(sim_case_raw) if sim_case_raw else self._selected_source_path()
        final_state = result.get("final_state")
        frame_path = (
            _latest_frame_in_case(
                sim_case, str(final_state) if isinstance(final_state, str) else None
            )
            if sim_case is not None
            else None
        )
        self._show_preview_image(
            frame_path,
            tr("模拟通过（无预览帧）")
            if status == "passed"
            else tr("未生成预览图（详见左侧 result.json）"),
        )

    def _on_run_failed(self, message: str) -> None:
        self.status_label.setText(tr("执行异常：") + message)
        self.output_text.setPlainText(message)

    def _on_worker_finished(self) -> None:
        self._set_running(False)
        self.refresh_sources()

    def _show_preview_image(self, path: Path | None, fallback_text: str) -> None:
        if path is not None and path.is_file():
            pix = QPixmap(str(path))
            if not pix.isNull():
                self._preview_pixmap = pix
                self._render_preview_pixmap()
                return
        self._preview_pixmap = None
        self.diff_label.setPixmap(QPixmap())
        self.diff_label.setText(fallback_text)

    def _render_preview_pixmap(self) -> None:
        if self._preview_pixmap is None or self._preview_pixmap.isNull():
            return
        scaled = self._preview_pixmap.scaled(
            self.diff_label.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.diff_label.setPixmap(scaled)

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._render_preview_pixmap()
