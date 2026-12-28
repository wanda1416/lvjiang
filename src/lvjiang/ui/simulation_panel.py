"""任务诊断「模拟运行」页签：统一目录（logs/sim/）下的录制开关、原地编译与实时画面离线回放。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from PyQt6.QtCore import Qt, QThread, QTimer, QUrl, pyqtSignal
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


def _workspace_workflow_from_entry(entry: str) -> Path | None:
    """按相对入口路径定位当前工作树中的最新 .wf 文件（local > system）。"""
    rel = Path(entry)
    for base in (
        constants.PROJECT_ROOT / "config" / "local" / "workflows",
        constants.PROJECT_ROOT / "config" / "system" / "workflows",
    ):
        candidate = base / rel
        if candidate.is_file():
            return candidate
    return None


def _resolve_workflow_for_case(case_dir: Path) -> Path | None:
    """优先解析当前工作树的真实 .wf 入口（支持多文件 import，不锁旧副本）。"""
    for meta_name in ("scenario.json", "context.json"):
        meta_file = case_dir / meta_name
        if not meta_file.is_file():
            continue
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        entry = data.get("workflow_entry")
        if isinstance(entry, str) and entry:
            resolved = _workspace_workflow_from_entry(entry)
            if resolved is not None:
                return resolved
    # 兼容旧录制包里的 workflow_bundle/bundle.json -> 映射回当前工作树最新 .wf
    bundle_meta = case_dir / "workflow_bundle" / "bundle.json"
    if bundle_meta.is_file():
        try:
            meta = json.loads(bundle_meta.read_text(encoding="utf-8"))
            entry = meta.get("entry")
            if isinstance(entry, str) and entry:
                resolved = _workspace_workflow_from_entry(entry)
                if resolved is not None:
                    return resolved
        except Exception:
            pass
    # 最后兜底：独立合成用例目录内的本地 .wf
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


def _load_state_frames(case_dir: Path) -> dict[str, Path]:
    """读取用例 scenario.json 中每个状态对应的 PNG 路径。"""
    scenario_file = case_dir / "scenario.json"
    mapping: dict[str, Path] = {}
    if scenario_file.is_file():
        try:
            spec = json.loads(scenario_file.read_text(encoding="utf-8"))
            for sid, info in spec.get("states", {}).items():
                rel = info.get("frame") if isinstance(info, dict) else None
                if isinstance(rel, str) and rel:
                    p = (case_dir / rel).resolve()
                    if p.is_file():
                        mapping[str(sid)] = p
        except Exception:
            pass
    return mapping


def _first_frame_in_case(case_dir: Path) -> tuple[str, Path | None]:
    """返回用例首帧（start 状态或第一张 PNG），用于运行前预览。"""
    scenario_file = case_dir / "scenario.json"
    if scenario_file.is_file():
        try:
            spec = json.loads(scenario_file.read_text(encoding="utf-8"))
            start = spec.get("start")
            if isinstance(start, str):
                rel = spec.get("states", {}).get(start, {}).get("frame")
                if isinstance(rel, str) and rel:
                    p = (case_dir / rel).resolve()
                    if p.is_file():
                        return (start, p)
        except Exception:
            pass
    frames_dir = case_dir / "frames"
    if frames_dir.is_dir():
        pngs = sorted(frames_dir.glob("*.png"))
        if pngs:
            return (pngs[0].name, pngs[0])
    return ("", None)


class _SimRunWorker(QThread):
    completed = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(
        self,
        *,
        case_dir: Path,
        run_dir: Path,
        workflow: Path | None,
        box_pad: int,
        use_ocr_cache: bool,
        timeout: int,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._case_dir = case_dir
        self._run_dir = run_dir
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
                # 原地生成/更新 scenario.json，直接引用当前工作树多文件 .wf 入口，不拷贝 PNG/task.wf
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

            self._run_dir.mkdir(parents=True, exist_ok=True)
            cache_dir = _sim_ocr_cache_root() if self._use_ocr_cache else None
            results = run_cases(
                [case_dir],
                self._run_dir,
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
    """离线仿真录制开关 + 原地编译/实时回放控制台（统一目录 logs/sim/）。"""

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

        # 运行期实时追帧状态
        self._active_sim_dir: Path | None = None
        self._active_run_dir: Path | None = None
        self._active_state_frames: dict[str, Path] = {}
        self._last_live_state: str = ""
        self._live_timer = QTimer(self)
        self._live_timer.setInterval(200)
        self._live_timer.timeout.connect(self._poll_live_frame)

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
                "logs/sim/<任务名_时间>/，回放时始终使用当前工作树最新的多文件 .wf 与静态资产。"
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
        wf_row.addWidget(QLabel(tr("入口 .wf")))
        self.workflow_edit = QLineEdit()
        self.workflow_edit.setPlaceholderText(
            tr("自动指向当前工作树 config/system/workflows/ 下最新入口脚本（含全部 subcall）")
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

        # ── 3. 运行结果与实时画面预览 ──
        res_group = QGroupBox(tr("3. 运行结果与实时画面"))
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

        preview_container = QWidget()
        preview_layout = QVBoxLayout(preview_container)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.setSpacing(4)
        self.frame_caption = QLabel(tr("画面预览"))
        preview_layout.addWidget(self.frame_caption)

        self.diff_label = QLabel(tr("暂无预览帧"))
        self.diff_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.diff_label.setFrameShape(QLabel.Shape.StyledPanel)
        self.diff_label.setStyleSheet(
            "QLabel { background-color: #1e1e1e; color: #bdbdbd; border-radius: 4px; }"
        )
        self.diff_label.setMinimumSize(260, 180)
        preview_layout.addWidget(self.diff_label, 1)

        splitter.addWidget(preview_container)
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
            self.frame_caption.setText(tr("画面预览"))
            self._show_preview_image(None, tr("暂无预览帧"))
            return
        wf = _resolve_workflow_for_case(source)
        if wf is not None:
            self.workflow_edit.setText(str(wf))
        # 运行前展示起始帧（s_0001），运行中再逐帧推进到终态
        label, frame_path = _first_frame_in_case(source)
        total = len(_load_state_frames(source))
        self.frame_caption.setText(
            f"起始帧: {label}" + (f"（共 {total} 帧）" if total else "")
            if label
            else tr("画面预览")
        )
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
            tr("选择入口工作流 (.wf)"),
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

        run_dir = _sim_runs_root() / datetime.now().strftime("run_%Y%m%d_%H%M%S_%f")
        self._active_sim_dir = source
        self._active_run_dir = run_dir
        self._active_state_frames = _load_state_frames(source)
        self._last_live_state = ""
        # 启动前切回首帧，随后由 _live_timer 按 events.jsonl 实时逐帧推进
        label, first_frame = _first_frame_in_case(source)
        if first_frame is not None:
            self.frame_caption.setText(f"运行中: {label}")
            self._show_preview_image(first_frame, "")

        self._set_running(True)
        self._live_timer.start()

        worker = _SimRunWorker(
            case_dir=source,
            run_dir=run_dir,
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

    def _poll_live_frame(self) -> None:
        """轮询本次运行目录的 events.jsonl，按当前状态实时刷新右侧画面。"""
        if self._active_run_dir is None or not self._active_run_dir.is_dir():
            return
        if not self._active_state_frames and self._active_sim_dir is not None:
            self._active_state_frames = _load_state_frames(self._active_sim_dir)
        case_dirs = list(self._active_run_dir.glob("case-*"))
        if not case_dirs:
            return
        events_file = case_dirs[0] / "events.jsonl"
        if not events_file.is_file():
            return
        try:
            lines = events_file.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            return
        latest_state = ""
        for raw in reversed(lines):
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            st = ev.get("state")
            if isinstance(st, str) and st:
                latest_state = st
                break
        if latest_state and latest_state != self._last_live_state:
            self._last_live_state = latest_state
            frame_path = self._active_state_frames.get(latest_state)
            total = len(self._active_state_frames)
            self.frame_caption.setText(
                f"实时帧: {latest_state}" + (f" / 共 {total} 帧" if total else "")
            )
            if frame_path is not None:
                self._show_preview_image(frame_path, "")

    def _on_run_completed(self, result: dict[str, Any]) -> None:
        self._live_timer.stop()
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

        # 优先展示动作失配 Diff 图；否则展示终态帧
        diff_name = result.get("mismatch_diff")
        if diff_name and self._last_case_dir is not None:
            diff_path = self._last_case_dir / str(diff_name)
            if diff_path.is_file():
                self.frame_caption.setText(f"失配 Diff: {diff_name}")
                self._show_preview_image(diff_path, "")
                return

        sim_case_raw = result.get("sim_case_dir")
        sim_case = Path(sim_case_raw) if sim_case_raw else self._selected_source_path()
        final_state = str(result.get("final_state") or "")
        frames = _load_state_frames(sim_case) if sim_case is not None else {}
        frame_path = frames.get(final_state)
        self.frame_caption.setText(
            f"终态帧: {final_state}" if final_state else tr("画面预览")
        )
        self._show_preview_image(
            frame_path,
            tr("模拟通过（无预览帧）")
            if status == "passed"
            else tr("未生成预览图（详见左侧 result.json）"),
        )

    def _on_run_failed(self, message: str) -> None:
        self._live_timer.stop()
        self.status_label.setText(tr("执行异常：") + message)
        self.output_text.setPlainText(message)
    def _on_worker_finished(self) -> None:
        self._live_timer.stop()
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
