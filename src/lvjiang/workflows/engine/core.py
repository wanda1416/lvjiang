"""WorkflowEngine 主类：生命周期、执行入口与语句分发"""

import hashlib
import posixpath
import random
import sys
import threading
import time
import traceback
import types
from dataclasses import fields, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, cast

import cv2
from loguru import logger

from ...constants import PROJECT_ROOT
from ...core.access import user_execution
from ...core.config import (
    AndroidAppConfig,
    DelayParam,
    InputSimConfig,
    parse_android_apps,
)
from ...core.config.resolver import get_resolver, get_root_resolver
from ...core.input.base import InputBackend, InputBackendKind, InputTransportError
from ...core.input.capture_base import CaptureBackend
from ...core.input.trace import InputTrace, InputTraceError, load_input_trace
from ...core.layout.key_validation import validate_key_name
from ...core.layout.models import Layout
from ...core.ocr.engine import OCREngine
from ...core.recognizers import ReferenceRecognizer
from ...core.timing import ActiveClock, RuntimeClock
from ..align import GridAlignment
from ..analysis.program_check import (
    check_metadata_defaults,
    check_proc_scope_reads,
    check_progress_declarations,
    collect_global_names,
)
from ..analysis.static_check import check_refs, format_problems
from ..analysis.workflow_references import collect_refs
from ..base import BaseWorkflow
from ..capture_snapshot import CaptureSnapshotMixin
from ..errors import WorkflowExecutionError
from ..grammar.ast_nodes import (
    Align,
    AndroidAppAction,
    Break,
    CallProc,
    Click,
    Collect,
    Continue,
    Drag,
    Eval,
    EvalFieldChainAssign,
    Find,
    For,
    ForRange,
    FuncCall,
    Global,
    Goto,
    If,
    Import,
    Label,
    Literal,
    Log,
    Loop,
    Move,
    Paste,
    Place,
    Press,
    ProcDef,
    Recognize,
    ReplayInputTrace,
    Return,
    Scan,
    SceneDeclaration,
    Screenshot,
    Scroll,
    Timeline,
    Try,
    UntilLoop,
    Wait,
    WaitStable,
    WhileLoop,
)
from ..grammar.parser import parse_file
from ..ports import ProfilePort
from ..progress import TaskProgress
from . import control_flow
from .actions import _ActionsMixin
from .control_flow import _ControlFlowMixin
from .data_ops import _DataOpsMixin
from .evaluation import _EvalMixin
from .key_state import KeyStateRegistry
from .panel import _PanelMixin
from .signals import (
    ExpectedError,
    WorkflowAbort,
    WorkflowUserError,
    _BreakSignal,
    _ContinueSignal,
    _GotoSignal,
    _ReturnSignal,
)
from .timeline import _TimelineMixin

# ─── 引擎 ─────────────────────────────────────────────────


#: import 路径的非法开头。逐条都是能逃出 workflows 沙盒的写法。
_IMPORT_BAD_PREFIX = ("/", "\\", "~", ".")


def _normalize_import_path(raw: str) -> str:
    """校验并规范化 import 路径，返回相对 workflows 根的 posix 路径。

    只接受「以文件名开头的相对路径」，例如 ``subcall/navigation.wf``。

    不能用 ``Path.is_absolute()`` 判绝对路径——它的结果随运行平台变：
    ``C:/evil.wf`` 与 ``\\\\server\\share\\x.wf`` 在 Linux 上判定为「非绝对」，
    而开发与 CI 都在 Linux、用户却在 Windows，这类写法会静默漏过。
    所以这里用与平台无关的字符串规则。

    两道检查缺一不可：开头检查挡住 ``/`` ``~`` ``..`` 与盘符，
    normpath 后再查一次 ``..`` 挡住 ``subcall/../../etc/x.wf`` 这种
    「以文件名开头、却在中段逃逸」的写法。
    """
    raw = (raw or "").strip()
    if not raw:
        raise WorkflowUserError("import 路径为空")
    if raw.startswith(_IMPORT_BAD_PREFIX) or ":" in raw or "\\" in raw:
        raise WorkflowUserError(
            f"import 路径非法: {raw!r}。"
            f"必须是相对 workflows 根的路径、以文件名开头，"
            f"不能以 / \\ ~ . 开头，也不能含盘符或反斜杠。"
            f"例如 subcall/navigation.wf")
    rel = posixpath.normpath(raw)
    if rel.startswith("..") or rel.startswith("/"):
        raise WorkflowUserError(
            f"import 路径越界: {raw!r} → {rel}，不能离开 workflows 目录")
    return rel


class WorkflowEngine(CaptureSnapshotMixin, _ActionsMixin, _PanelMixin, _DataOpsMixin,
                     _ControlFlowMixin, _EvalMixin, _TimelineMixin):
    """工作流运行时核心。

    直接持有输入、截图、布局与运行时缓存，管理 session
    生命周期并提供公共操作原语。DSL 层只负责解析 AST、求值参数并
    调用这些原语；Python 业务流经 BaseWorkflow 薄门面调用同一组能力。
    import/def/call proc 是 DSL 适配层提供的模块化编排能力。
    """

    variables: dict[str, Any]
    output: dict[str, Any]
    session: dict[str, Any]
    context: dict[str, Any]
    # 类级默认值：宿主可能绕过 __init__ 构造引擎做单点测试，
    # 直接访问也能稳定得到「未绑定 Android 设备」。
    _android_device: Any = None

    def __init__(
        self,
        *,
        capture: CaptureBackend | None,
        ocr: OCREngine | None,
        input_ctrl: InputBackend | None,
        layout: Layout | None,
        input_sim: InputSimConfig | None = None,
        delay_params: dict[str, DelayParam] | None = None,
        android_apps: dict[str, AndroidAppConfig] | None = None,
        android_device=None,
        run_env: str = "",
        window_left: int = 0,
        window_top: int = 0,
        stop_check: Callable[[], bool] | None = None,
        soft_stop_check: Callable[[], bool] | None = None,
        pause_event: threading.Event | None = None,
        unattended: bool = False,
        capture_observer: Callable | None = None,
        runtime_clock: RuntimeClock | None = None,
        active_clock: ActiveClock | None = None,
        profile_port: ProfilePort | None = None,
        app_controller: Any = None,
        android_app_controller: Any = None,
        rng: random.Random | None = None,
    ):
        # 硬件后端（直接持有）
        self.runtime_clock = runtime_clock
        self._active_clock: ActiveClock = (
            active_clock if active_clock is not None else ActiveClock()
        )
        self._capture = capture
        self._ocr = ocr
        self._input = input_ctrl
        self._layout = layout
        self._input_sim = input_sim or InputSimConfig()
        self._delay_params = delay_params or {}
        self._android_apps = parse_android_apps(android_apps)
        # 无人值守：批量勾选无人值守、或 CLI headless 时为真。业务 wf 用
        # is_unattended() 分支——碰到需要人工介入的弹窗（如二级密码）时，
        # 有人值守交给 pause 等用户处理，无人值守则自行返回并结束，
        # 避免把整批卡在密码框前。
        self.unattended = bool(unattended)
        # 现有 ADB 截图/输入后端都持有同一个 AdbDevice；允许宿主显式注入，
        # 也兼容测试工具和脚本工作台从后端自动发现。
        self._android_device = android_device or getattr(capture, "_device", None) \
            or getattr(input_ctrl, "_device", None)
        self._android_app_controller = android_app_controller
        self._app_controller = app_controller
        self.profile_port: ProfilePort | None = profile_port
        self._rng: random.Random | None = rng
        # session.json，避免 UI 切换或其他进程写配置污染已启动实例。
        self.run_env = str(run_env)
        self._window_left = window_left
        self._window_top = window_top
        # 客户端重启换窗口后由宿主同步自身窗口状态（UI 层注入）。
        self.window_rebind_hook: Callable[[dict], None] | None = None
        # 运行实例结束回调（宿主在实例终态确定后按序调用）：
        # ``callback(task_run_id, final_state)``，final_state 取
        # completed / failed / interrupted。由工作流或插件在配置阶段注册，
        # 宿主不认识注册方的任何概念。
        self.run_finished_callbacks: list[Callable[[str, str], None]] = []
        self._stop_check = stop_check or (lambda: False)
        self._soft_stop_check = soft_stop_check or (lambda: False)
        # 条件循环的迭代上限。脚本在文件头声明 ``#% requires: [unbounded_loops]``
        # 时置 0（不设上限），加载期由 _load_and_validate 按元数据重设。
        self._loop_limit = control_flow._MAX_LOOP_ITERATIONS
        # 暂停事件（由 UI 层注入）：set=运行，clear=暂停阻塞
        self._pause_event = pause_event
        # 引擎生命周期服务：DSL 委托与 Python 类工作流共享图库匹配缓存。
        self._reference_recognizer = (
            ReferenceRecognizer(self._ocr) if self._ocr is not None else None
        )
        self._init_capture_snapshot()
        # Explicit host-owned observer; off by default, no recorder/device discovery.
        self.capture_observer = capture_observer
        # 执行状态
        self.variables: dict = {}
        # 本次加载 import 的外置脚本：相对 workflows 根的路径 → 文件绝对路径。
        # 静态校验阶段只登记不执行，全部校验通过后才真正加载模块。
        self._script_modules: dict[str, str] = {}
        # 外置脚本通过 @builtin_func 注册的函数。放进引擎私有命名空间而不是
        # 全局注册表：并发执行的多个引擎各持有各的，脚本热更新也不会互相覆盖。
        self._script_funcs: dict[str, Callable] = {}
        # try/catch 内的预期业务异常由 DSL 自行处理，不先记成整项任务失败。
        self._try_depth = 0
        # 过程调用嵌套深度，_run_proc 进出时维护，超限按脚本错误上报。
        self._call_depth = 0
        # 导入子过程（非入口 .wf 定义的 def）调用深度：仅外部子过程降级 progress()。
        self._subcall_depth = 0
        self._entry_source: str = ""
        # global 声明按变量名跨 call 共享；普通变量仍由 _run_proc 隔离。
        self._global_variable_names: set[str] = set()
        self._global_variables: dict = {}
        self.output: dict = {}
        self.return_value = None  # 顶层 return 值（供场景编辑器显示）
        self._coord_meta: dict[str, dict] = {}
        self._base_dir: Path | None = None
        # 当前 wf 相对 workflows 根的目录（跨层 import 解析用），None=根外文件
        self._wf_rel_dir: str | None = None
        # panel 对齐缓存：(scene_key, panel_key) → GridAlignment
        self._panel_alignments: dict[tuple[str, str], GridAlignment] = {}
        # 过程定义索引：{name: ProcDef}，由 _execute_dsl / load_subcalls 填充
        self._procs: dict[str, ProcDef] = {}
        # 过程来源索引：{name: 所在 .wf 文件}，静态检查报错定位用
        self._proc_sources: dict[str, str] = {}
        # 高精度轨迹解码缓存：{resolved path: InputTrace}，校验期填充，
        # 执行期 _exec_replay_input_trace 直接复用，避免同一份 .lvtrace
        # 在一次运行内解码两次；每次 _load_and_validate 重新执行前清空。
        self._input_trace_cache: dict[Path, InputTrace] = {}
        # session / context（公开属性，UI 层/内置函数注入）
        self.session: dict = {}          # 持久状态（UI 层从 SessionManager 加载）
        self.context: dict = {}          # 内部运行时上下文（每次顶层执行自动初始化空 dict）
        # 本次运行归属的用户名（启动时由 UI 层/批量层快照注入）。
        # 整个运行生命周期只依赖此绑定值，绝不再重读全局 active user，
        # 保证运行期间 UI 切换用户不影响数据落盘归属。
        self.run_username: str = ""
        # 用户资料目录可由批量执行器绑定，供 user_get() 读取同一套快照来源。
        self.users_dir: Path | None = None
        # 启动时冻结的用户配置（高隐私数据，不输出日志）；user_get() 优先读取此快照。
        self.user_attributes_snapshot: dict[str, dict[str, str]] | None = None
        # 专用实现需要的完整工作流配置，同样在启动时冻结。
        self.workflow_config_snapshot: dict | None = None
        self._save_callback: Callable | None = None
        # UI 交互回调（UI 层注入，解决工作流线程不能直接弹对话框的问题）
        # 签名: (action, **kwargs) → result
        #   action="confirm": message → bool
        #   action="pause":   message → None
        #   action="notify":  message → None
        #   action="input":   prompt  → str | None
        self._ui_callback: Callable | None = None
        # Python 工作流门面（execute 时懒创建）
        self._workflow: BaseWorkflow | None = None
        # 按键状态注册表（press 指令用，懒初始化绑定当前 backend）
        self._key_registry: KeyStateRegistry | None = None
        # 调试钩子（脚本工作台注入）：每条语句执行前回调 (line_no, variables 快照)。
        # step_mode=True 时每条语句前把 pause_event 清掉再等——即"单步"：
        # UI 每 set 一次事件，引擎只往前走一条。两者都在工作流线程里触发。
        self.statement_hook: Callable[[int, dict], None] | None = None
        self.step_mode: bool = False
        # 单步执行 call 时把整个过程视为当前语句，不向调试器暴露过程体。
        self._debug_step_over_depth: int = 0
        # 单任务进度状态（纯 Python 旁路，不走阻塞式 _ui_callback）
        self._provides: frozenset[str] = frozenset()
        self._progress_callback: Callable[[TaskProgress], None] | None = None
        self._latest_progress: TaskProgress | None = None
        self._progress_lifecycle_stage: str = ""
        self._progress_anchor_monotonic: float | None = None
        self._progress_last_emit_monotonic: float = 0.0
        self._progress_throttle_sec: float = 0.15

    @property
    def provides(self) -> frozenset[str]:
        """返回当前加载脚本在 ``#% provides`` 中声明的能力集合。"""
        return self._provides

    @property
    def latest_progress(self) -> TaskProgress | None:
        """返回最近一次记录的单任务进度快照。"""
        return self._latest_progress

    @property
    def progress_callback(self) -> Callable[[TaskProgress], None] | None:
        return self._progress_callback

    def set_progress_callback(
        self, callback: Callable[[TaskProgress], None] | None,
    ) -> None:
        self._progress_callback = callback

    @property
    def active_clock(self) -> ActiveClock:
        """返回当前引擎使用的活动时钟（扣除暂停）。"""
        return self._active_clock

    def set_active_clock(self, clock: ActiveClock | None) -> None:
        """绑定或替换活动时钟（供复用引擎的端侧执行器每轮注入）。"""
        self._active_clock = clock if clock is not None else ActiveClock()

    def _emit_progress(self, snapshot: TaskProgress, *, force: bool = False) -> None:
        self._latest_progress = snapshot
        cb = self._progress_callback
        if cb is None:
            return
        # 节流按墙钟频率控制，避免长时间暂停恢复后误跳过或阻塞 UI 刷新。
        wall_now = time.monotonic()
        if not force and (wall_now - self._progress_last_emit_monotonic) < self._progress_throttle_sec:
            return
        self._progress_last_emit_monotonic = wall_now
        try:
            cb(snapshot)
        except Exception as exc:  # noqa: BLE001 - 进度展示异常不得中断任务
            logger.debug(f"进度回调异常（已忽略）: {exc}")

    def report_progress(
        self,
        *,
        current: int | None = None,
        total: int | None = None,
        stage: str | None = None,
        detail: str = "",
        unit: str = "",
    ) -> None:
        """由 ``progress()`` 内置函数或类工作流调用，上报单任务进度。"""
        if "progress" not in self._provides:
            logger.debug("脚本未声明 #% provides: [progress]，忽略 progress() 上报")
            return
        now = self._active_clock.active_time()
        prev = self._latest_progress
        if self._subcall_depth > 0:
            # 子过程不得覆盖外层主进度，降级更新次级说明。
            stage_str = "" if stage is None else stage
            parts: list[str] = []
            if stage_str:
                parts.append(stage_str)
            if current is not None and total is not None and total > 0:
                parts.append(f"{current}/{total}{unit}")
            elif current is not None:
                parts.append(f"{current}{unit}")
            if detail:
                parts.append(detail)
            sub_detail = " · ".join(parts)
            if sub_detail:
                self.update_progress_detail(sub_detail)
            return

        norm_total = total if (total is not None and total > 0) else None
        norm_current = None if current is None else max(0, int(current))
        if norm_total is not None:
            if prev is None or prev.total != norm_total or self._progress_anchor_monotonic is None:
                self._progress_anchor_monotonic = now
        else:
            self._progress_anchor_monotonic = None

        resolved_stage = (
            (prev.stage if prev is not None else "")
            if stage is None
            else stage
        )
        snapshot = TaskProgress(
            current=norm_current,
            total=norm_total,
            unit=unit or (prev.unit if prev is not None and norm_total is not None else ""),
            stage=resolved_stage,
            detail=detail,
            lifecycle_stage=self._progress_lifecycle_stage,
            anchor_monotonic=self._progress_anchor_monotonic,
            updated_monotonic=now,
        )
        force = (
            prev is None
            or prev.stage != snapshot.stage
            or prev.total != snapshot.total
            or (norm_total is not None and norm_current is not None and norm_current >= norm_total)
        )
        self._emit_progress(snapshot, force=force)

    def step_progress(
        self,
        *,
        delta: int = 1,
        stage: str = "",
        detail: str | None = None,
    ) -> None:
        """在现有总量基础上增量推进主进度。"""
        if "progress" not in self._provides:
            logger.debug("脚本未声明 #% provides: [progress]，忽略 progress_step() 上报")
            return
        if self._subcall_depth > 0:
            if stage or detail:
                self.update_progress_detail(
                    " · ".join(p for p in (stage, detail or "") if p)
                )
            return
        prev = self._latest_progress
        base = int(prev.current or 0) if prev is not None else 0
        next_current = max(0, base + int(delta))
        self.report_progress(
            current=next_current,
            total=prev.total if prev is not None else None,
            stage=stage if stage else (prev.stage if prev is not None else ""),
            unit=prev.unit if prev is not None else "",
            detail=(prev.detail if prev is not None else "") if detail is None else detail,
        )

    def update_progress_stage(self, stage: str, *, detail: str | None = None) -> None:
        """仅更新阶段说明（允许在任意脚本中使用，不覆盖主进度数字）。"""
        now = self._active_clock.active_time()
        prev = self._latest_progress
        if self._subcall_depth > 0 and "progress" in self._provides and prev is not None and prev.total:
            sub = " · ".join(p for p in (stage, detail or "") if p)
            if sub:
                self.update_progress_detail(sub)
            return
        snapshot = TaskProgress(
            current=prev.current if prev is not None else None,
            total=prev.total if prev is not None else None,
            unit=prev.unit if prev is not None else "",
            stage=stage,
            detail=(prev.detail if prev is not None else "") if detail is None else detail,
            lifecycle_stage=self._progress_lifecycle_stage,
            anchor_monotonic=self._progress_anchor_monotonic,
            updated_monotonic=now,
        )
        self._emit_progress(snapshot, force=True)

    def update_progress_detail(self, detail: str) -> None:
        """仅更新次级说明文案。"""
        now = self._active_clock.active_time()
        prev = self._latest_progress
        snapshot = TaskProgress(
            current=prev.current if prev is not None else None,
            total=prev.total if prev is not None else None,
            unit=prev.unit if prev is not None else "",
            stage=prev.stage if prev is not None else "",
            detail=detail,
            lifecycle_stage=self._progress_lifecycle_stage,
            anchor_monotonic=self._progress_anchor_monotonic,
            updated_monotonic=now,
        )
        self._emit_progress(snapshot, force=False)

    def clear_progress_state(self) -> None:
        """静默清空引擎内残留的进度状态（用于跨任务复用引擎，不触发回调）。"""
        self._latest_progress = None
        self._progress_anchor_monotonic = None
        self._progress_last_emit_monotonic = 0.0
        self._progress_lifecycle_stage = ""
        self._subcall_depth = 0

    def reset_progress(self, *, lifecycle_stage: str | None = None) -> None:
        """清空当前进度，并在需要时更新外层生命周期阶段。"""
        if lifecycle_stage is not None:
            self._progress_lifecycle_stage = lifecycle_stage
        self._progress_anchor_monotonic = None
        self._progress_last_emit_monotonic = 0.0
        snapshot = TaskProgress(
            lifecycle_stage=self._progress_lifecycle_stage,
            updated_monotonic=self._active_clock.active_time(),
        )
        self._emit_progress(snapshot, force=True)

    @property
    def ui_callback(self) -> Callable | None:
        """返回 UI 层注入的交互回调（只读公开属性）。"""
        return self._ui_callback

    def rebind_target_window(self, window: dict) -> None:
        """客户端重启后，把新窗口落到本次运行的输入与截图绑定上。

        句柄和窗口原点都是运行启动时的快照。重启换了窗口不重绑，后台模式
        会继续 PostMessage 到已销毁的句柄——底层不检查投递返回值，点击全部
        静默落空；截图区域也还停在旧位置。批量里一旦发生，剩余条目会整批
        空转到各处 pause，正是无人值守调度最不能接受的失败方式。
        """
        hwnd = int(window.get("hwnd") or 0)
        if hwnd and hasattr(self._input, "target_hwnd"):
            assert self._input is not None
            self._input.target_hwnd = hwnd
        self._bind_input_runtime()
        left, top = window.get("left"), window.get("top")
        width, height = window.get("width"), window.get("height")
        if left is not None and top is not None:
            self._window_left = int(left)
            self._window_top = int(top)
            if self._workflow is not None:
                self._workflow._window_left = self._window_left
                self._workflow._window_top = self._window_top
            if width is not None and height is not None:
                if self._capture is None:
                    raise WorkflowUserError("当前工作流运行时没有截图能力")
                self._capture.set_capture_region(
                    int(left), int(top), int(width), int(height))
        # 旧窗口的像素不能再代表当前画面。
        self.clear_capture_snapshot()
        logger.info(
            f"[窗口重绑] hwnd={hwnd} 原点=({self._window_left},{self._window_top})")
        if self.window_rebind_hook is not None:
            self.window_rebind_hook(dict(window))

    def _ensure_workflow(self) -> BaseWorkflow:
        """懒创建 BaseWorkflow Python 门面

        注意：Python 工作流执行期间（_execute_python_workflow），self._workflow
        会被临时设置为注入的工作流实例（如 AutoTuningWorkflow），
        使 Python 业务流与其调用的 DSL 子过程共用当前 WorkflowEngine。
        执行结束后在 finally 中重置为 None。
        """
        if self._workflow is None:
            self._workflow = BaseWorkflow(
                capture=cast(CaptureBackend, self._capture),
                ocr=cast(OCREngine, self._ocr),
                input_ctrl=cast(InputBackend, self._input),
                layout=cast(Layout, self._layout),
                input_sim=self._input_sim,
                delay_params=self._delay_params,
                window_left=self._window_left,
                window_top=self._window_top,
                stop_check=self._stop_check,
                pause_event=self._pause_event,
                reference_recognizer=self._reference_recognizer,
                runtime_clock=self.runtime_clock,
                rng=self._rng,
            )
            # 回指当前引擎后，Panel/press 等公共能力不再在
            # Base 层另起一套实现。
            self._workflow._engine = self
        return self._workflow

    def _debug_before_stmt(self, node) -> None:
        """语句级调试钩子：上报当前行 + 变量快照；单步模式下在此停住等 UI 放行

        快照是浅拷贝：UI 线程只读展示，引擎继续改自己的 dict 互不干扰。
        """
        if self._debug_step_over_depth:
            return
        if self.statement_hook is None and not self.step_mode:
            return
        line_no = getattr(node, "line_no", 0) or 0
        # 必须在通知 UI 前清除事件。若先 emit，UI 的“单步”可能立刻 set，
        # 随后又被工作线程 clear，导致这次放行永久丢失。
        pause_event = self._pause_event if self.step_mode else None
        if pause_event is not None:
            pause_event.clear()
        if self.statement_hook is not None:
            try:
                self.statement_hook(line_no, dict(self.variables))
            except Exception as e:  # noqa: BLE001 — 调试面板出错不能把脚本带崩
                logger.warning(f"statement_hook 异常: {e}")
        if pause_event is not None:
            self._wait_if_paused()
            # 「停止」是靠 set 事件把阻塞中的引擎唤醒的——醒来后必须再看一眼停止标志，
            # 否则会把当前这条语句执行掉才在下一条边界退出
            if self._stop_check():
                raise _BreakSignal()

    def _wait_if_paused(self):
        """暂停检查：若 pause_event 未 set 则阻塞等待，期间响应 stop_check

        与 _stop_check 的区别：
        - _stop_check 返回 True → raise _BreakSignal 终止
        - _wait_if_paused 阻塞 → 直到 resume（event set）或 stop → 若 stop 则 raise
        """
        if self._pause_event is None or self._pause_event.is_set():
            return
        with self._active_clock.paused():
            while not self._pause_event.is_set():
                if self._stop_check():
                    raise _BreakSignal()
                self._pause_event.wait(timeout=1.0)

    def _ensure_capture_channel(self) -> None:
        """语句前确认画面通道可用。

        纯输入脚本（只 click/drag、从不截图）不会经过取帧路径，光在 capture()
        上设闸门拦不住它们；通道故障时这里会阻塞等待恢复，用户放弃则抛
        ``ChannelFaultError``，由运行层按「通道故障」中止整批。健康时只是一次
        布尔判断。
        """
        capture = getattr(self, "_capture", None)
        if capture is None:
            return
        from ...core.input.capture_base import ensure_capture_channel
        ensure_capture_channel(capture)

    # ─── 外置脚本函数入口 ──────────────────────────────────

    def should_stop(self) -> bool:
        """当前是否已请求停止。

        语句边界的停止检查管不到外置脚本函数内部的长循环，脚本在自己的
        耗时循环里调用它，F10 才来得及生效。
        """
        return self._stop_check()
    def is_exit(self) -> bool:
        """当前是否收到协作式退出请求（或已请求硬停止）。"""
        return bool(self._soft_stop_check() or self._stop_check())


    def get_script_function(self, name: str) -> Callable | None:
        """本次 import 的外置脚本注册的函数，不存在返回 None"""
        return self._script_funcs.get(name)

    def script_function_names(self) -> list[str]:
        """本次 import 的外置脚本注册的全部函数名"""
        return list(self._script_funcs)

    execution_scope: Callable | None = None  # Host-owned lifecycle hook.

    @user_execution
    def execute(self, source, *, initial_variables: dict | None = None,
                _reset_context: bool = True) -> dict:
        from contextlib import nullcontext
        factory = self.execution_scope if _reset_context else None
        with (factory(self, source) if factory is not None else nullcontext()):
            return self._execute_scoped(source, initial_variables=initial_variables,
                                        _reset_context=_reset_context)

    def _bind_input_runtime(self) -> None:
        """把本次运行的停止检查和等待参数交给输入后端。

        手势被系统取消时，短点击按 ``step_interval`` 原地重试。间隔用任务启动时
        冻在引擎上的 delay_params，不在点击现场再读磁盘。

        ``bind_delay_params`` 是可选能力，不是每个后端都实现：模拟器
        （``SimulatedDevice``）与测试替身只提供输入原语，没有等待参数这个概念。
        所以按能力探测调用——直呼会让它们连 ``stop_check`` 都挂不上，整个任务
        以 ``AttributeError`` 失败。
        """
        if self._input is None:
            return
        self._input.stop_check = self._stop_check
        bind = getattr(self._input, "bind_delay_params", None)
        if callable(bind):
            bind(self._delay_params, pause_check=self._wait_if_paused)

    def _acquire_auxiliary_target_lease(self):
        """为独立辅助运行（如场景编辑器脚本测试）获取跨进程目标锁；同进程已持有时放行借用。"""
        device = self._android_device
        if device is None:
            return None
        from ...core.access import acquire_auxiliary_target_lease

        return acquire_auxiliary_target_lease(device)

    def _execute_scoped(self, source, *, initial_variables: dict | None = None,
                        _reset_context: bool = True) -> dict:
        """使用用户执行锁运行设备工作流。"""
        target_lease = self._acquire_auxiliary_target_lease() if _reset_context else None
        begin = getattr(self._input, "begin_execution", None) if _reset_context else None
        self._bind_input_runtime()
        try:
            if begin is not None:
                begin()
            try:
                return self._execute_unlocked(
                    source,
                    initial_variables=initial_variables,
                    _reset_context=_reset_context,
                )
            finally:
                if _reset_context:
                    end = getattr(self._input, "end_execution", None)
                    if end is not None:
                        end()
        finally:
            if target_lease is not None:
                try:
                    target_lease.release()
                except Exception:  # noqa: BLE001
                    pass

    def _execute_unlocked(self, source, *, initial_variables: dict | None = None,
                          _reset_context: bool = True) -> dict:
        """统一执行入口

        此入口不获取用户执行锁，只允许由固定了运行时边界的 Builder 调用。
        Profile 触发脚本需要与同一用户的设备任务并行，因此使用此入口；
        普通设备任务必须继续调用 :meth:`execute`。

        Args:
            source: .wf 文件路径 或 BaseWorkflow 实例
            initial_variables: 外部注入的初始变量
            _reset_context: 是否重置 context（仅顶层调用为 True）

        Returns:
            dict: collect 累积结果
        """
        # 顶层执行时重置单次运行状态（context / global 变量等不得泄漏到下一次执行）
        if _reset_context:
            # 只放掉 YAML 读缓存。进程内保存仍走变更通知；
            # Git 拉取和外部改文件要刷新或重启后才进入场景注册表等单例。
            get_resolver().clear_read_cache()
            self.context = {}
            self.return_value = None
            self.clear_capture_snapshot()
            # Panel 对齐依赖当前画面，只属于单次顶层运行。
            # DSL 与 Python 业务流共用引擎缓存后，必须在统一
            # 生命周期边界清理，不能泄漏到下一条工作流。
            self._panel_alignments.clear()
            for name in self._global_variable_names:
                self.variables.pop(name, None)
            self._global_variable_names.clear()
            self._global_variables.clear()
            # 外置脚本函数只活在当前任务：任务开始清空、结束清空。批处理里
            # 相邻两个任务即使 import 同一个文件也各注册各的，互不可见。
            self._script_funcs.clear()
            self._script_modules.clear()
            # 清理上一轮单任务进度快照与锚点（保留 _progress_lifecycle_stage，避免冲掉外层生命周期设置）。
            self._latest_progress = None
            self._progress_anchor_monotonic = None
            self._progress_last_emit_monotonic = 0.0
            self._subcall_depth = 0

        if initial_variables:
            self.variables.update(initial_variables)
        # 桌面后端的 hold 等待需要能响应停止；输入后端由 run_control 注入，
        # 引擎每次执行都把当前 stop_check 挂上去，重连换后端也不会漏。
        # 短点击被系统取消时还要拿到本次冻结的 step_interval。
        self._bind_input_runtime()

        try:
            # Python 工作流实例
            if isinstance(source, BaseWorkflow):
                return self._execute_python_workflow(source)

            # DSL .wf 文件
            source_path = Path(source)
            if source_path.suffix == ".wf":
                return self._execute_dsl(source_path)
            raise ValueError(f"不支持的执行源: {source}")
        finally:
            # 所有退出路径统一释放按键（正常/异常/取消/超时）
            if self._key_registry:
                self._key_registry.release_all()
            # 只有顶层任务边界才销毁脚本函数；_reset_context=False 是同一
            # 任务内的嵌套调用，清掉会连带抹掉外层还在用的函数。
            if _reset_context:
                self._script_funcs.clear()
                self._script_modules.clear()

    def validate_only(self, wf_path: Path | str) -> None:
        """只解析与静态校验 .wf，不执行任何动作

        供上机前预检与 CI 门禁使用：布局漏绑区域、key 拼错、命名等待参数未
        定义这类错误，过去只有真执行到那一行才炸 —— 而实机失败时游戏已经被
        点到别处去了。校验通过返回 None，不通过抛 WorkflowUserError（消息含
        全部问题清单）。

        判据与 _execute_dsl 共用 _load_and_validate，不会出现「预检放过、
        上机仍炸」的偏差。

        布局引用预检更严：这里连没被调用的过程也校验
        （``reachable_only=False``），库函数里的 key 拼错、布局漏绑仍能被
        CI 发现，而执行时不会被无关页面挡住。过程作用域不沿用这个开关，
        只查从顶层 call 可达的过程。记录库允许调用方不声明 ``global`` 时
        让辅助过程空操作；把没调用到的过程也算进去，会要求每个 import
        都写上用不到的 global。

        ``#% env`` 在这里只校验声明本身，不与 ``run_env`` 比对：
        编辑器和 CI 并没有「本次真实执行环境」。真正执行时仍在
        ``_load_and_validate`` 的引擎边界强制环境契约。

        独立任务包（同级 ``manifest.yaml``）与执行期走同一套作用域：先合并包内
        场景与同名根布局再校验。否则包私有场景在全局布局里当然「未绑定坐标」，
        预检与 CI 门禁会把能跑的包判成坏的。普通任务的作用域是空操作，判据不变。
        """
        from ..package import task_package_runtime_scope

        resolved = Path(wf_path).resolve()
        prev_layout = self._layout
        with task_package_runtime_scope(resolved, prev_layout) as active_layout:
            self._layout = active_layout
            try:
                self._load_and_validate(
                    resolved, reachable_only=False, enforce_run_env=False)
            finally:
                self._layout = prev_layout

    #: 能力名 → 满足它的输入后端。并发输入只有 a11y 手势能落地：
    #: ADB shell input 单指，keyevent 也不可能真正保持。
    _CAPABILITY_BACKENDS = {
        "device_gesture": {InputBackendKind.AGENT, InputBackendKind.A11Y},
    }
    #: 只在设备端才有意义的能力。跨端脚本声明 device_gesture 说的是"在安卓上我
    #: 需要手势通道"，不是"我只能在安卓跑"——桌面运行时这条声明应当无所谓。
    _DEVICE_ONLY_CAPABILITIES = frozenset({"device_gesture"})

    def _enforce_required_capabilities(self, required: list[str]) -> None:
        """加载期判定 ``#% requires``，不满足直接拒绝。

        放在加载期而不是执行期：脚本要么能跑要么不能跑，不该跑到一半才发现
        当前通道注入不了并发手势——那时角色已经被点到别处去了。
        """
        from ..metadata import CAPABILITIES
        kind = getattr(self._input, "kind", InputBackendKind.UNKNOWN)
        for name in required:
            allowed = self._CAPABILITY_BACKENDS.get(name)
            if allowed is None or kind in allowed:
                continue
            if name in self._DEVICE_ONLY_CAPABILITIES and not kind.is_device:
                continue
            raise WorkflowUserError(
                f"本脚本要求 {CAPABILITIES.get(name, name)}，"
                f"当前输入通道是 {kind.value}，无法执行。"
                "请在「配置管理 → 基础配置 → 安卓输入」里选择「设备端执行」"
                "并重新连接设备"
            )

    def _load_and_validate(
        self,
        resolved: Path,
        *,
        reachable_only: bool = True,
        enforce_run_env: bool = True,
    ):
        """解析 .wf（含 import 链与 def 注册）并跑两道静态校验，返回 program

        _execute_dsl 与 validate_only 共用此方法：两者对「什么算合法脚本」的
        判据必须是同一份。
        """
        self._base_dir = resolved.parent
        self._wf_rel_dir = self._workflows_rel_dir(resolved)
        # ``#% env`` 不只是 UI 筛选标签，也是与脚本内
        # ``eval check_env([...])`` 等价的启动契约。引擎边界再校验
        # 一次，防止外部加载、缓存候选或其他调用方绕过 UI。
        from ..metadata import WorkflowMetadataError, parse_metadata_file
        try:
            metadata = parse_metadata_file(resolved)
        except WorkflowMetadataError as exc:
            raise WorkflowUserError(str(exc)) from exc
        allowed_envs = metadata.get("env") or []
        if enforce_run_env and allowed_envs and self.run_env not in allowed_envs:
            raise WorkflowUserError(
                f"check_env: 当前环境 {self.run_env!r} "
                f"不在允许列表 {allowed_envs} 中，工作流中止")
        required_plugins = metadata.get("plugins") or []
        if enforce_run_env and required_plugins:
            from ..discovery import (
                format_missing_plugins_reason,
                missing_plugins,
            )
            missing = missing_plugins(required_plugins)
            if missing:
                raise WorkflowUserError(format_missing_plugins_reason(missing))
        required = metadata.get("requires") or []
        if enforce_run_env:
            self._enforce_required_capabilities(required)
        # 「不限循环次数」是脚本能力开关：默认仍用 100 万次上限兜住写错的
        # 死循环，确需更多轮次的条件循环必须在文件头显式声明。0 表示不设
        # 上限，停止/暂停检查仍在每轮执行，随时可以打断。
        self._loop_limit = (
            0 if "unbounded_loops" in required
            else control_flow._MAX_LOOP_ITERATIONS
        )
        self._provides = frozenset(metadata.get("provides") or ())
        program = parse_file(resolved)

        # 解析 import 图：同一物理文件在本次加载中只处理一次，
        # 同名过程若来自不同文件则报错，不让 import 顺序暗中决定行为。
        loaded_procs: dict[str, ProcDef] = {}
        loaded_sources: dict[str, str] = {}
        # 每次加载都重扫外置脚本：上一次执行的 import 不计入本次
        self._script_modules = {}
        # 必须规范化：下面的 imp_resolved 走的是 .resolve()，根文件若用未
        # 规范化的路径，自引用或 A→B→A 的环就检测不到，会一路递归到爆栈。
        root_key = str(Path(resolved).resolve())
        self._resolve_imports(
            program,
            import_stack=[root_key],
            imported_files={root_key},
            loaded_procs=loaded_procs,
            loaded_sources=loaded_sources,
        )
        # 注册本地 def；主工作流与导入过程同名也属于冲突。
        for name, proc_def in program.procs.items():
            self._register_loaded_proc(
                name, proc_def, program.source, loaded_procs, loaded_sources)

        self._procs = loaded_procs
        self._proc_sources = loaded_sources
        self._entry_source = str(program.source or "")
        # 本次重新加载：上一次运行缓存的轨迹解码结果作废，校验期重新填充
        self._input_trace_cache = {}

        # 静态校验：wait 引用的命名等待参数必须已定义，未定义直接报错不执行
        self._validate_named_waits(program)
        # 静态校验：press 的字面量按键必须存在于公共合法键名库。
        # 变量按键无法预知，仍由执行时 normalize_key 校验。
        self._validate_literal_press_keys(program)
        # 静态校验：过程内读取未声明名字（过程作用域只有形参/本过程赋值/global，
        # 其余名字运行时恒为 null，变量名写错不会报错）。
        self._validate_proc_scope_reads(program)
        # 静态校验：metadata 参数默认值与代码 default 语句不能各写一套。
        self._validate_metadata_defaults(program, metadata)
        # 静态校验：#% provides: [progress] 声明与 progress() 调用双向一致。
        self._validate_progress_declarations(program, metadata)
        # 静态校验：脚本引用的场景 / 区域 / 方向 / 面板必须已在当前布局绑定坐标
        self._validate_refs_bound(program, reachable_only=reachable_only)
        # 高精度轨迹在执行任何动作前完成路径与内容校验（含 import 引入的过程）。
        self._validate_input_traces(program)
        return program

    def _resolve_input_trace_path(
        self, reference: str, base_dir: Path | None = None,
    ) -> Path:
        """相对指定目录解析轨迹，禁止绝对路径、非 lvtrace 文件，
        以及借 ``..`` 穿出工作流目录树引用任意"lvtrace"同名目录。

        base_dir 省略时取当前 self._base_dir（顶层语句执行期即为此值，
        _run_proc 执行过程体期间会临时切到该过程定义文件所在目录）；
        校验阶段则显式传入每个过程各自的定义文件目录，见
        _validate_input_traces_scoped。
        """
        if base_dir is None:
            base_dir = self._base_dir
        path = Path(reference)
        if path.is_absolute() or path.suffix.lower() != ".lvtrace":
            raise WorkflowUserError(
                f"input_trace 必须是相对 .lvtrace 路径: {reference}")
        if base_dir is None:
            raise WorkflowUserError("input_trace 缺少工作流基准目录")
        resolved = (base_dir / path).resolve()
        if resolved.parent.name != "lvtrace":
            raise WorkflowUserError(
                f"input_trace 必须位于 lvtrace 文件夹: {reference}")
        # 已知 workflows 根（system/local）时，轨迹必须落在该根的 lvtrace/
        # 目录下——与 save_input_trace_bundle 的落盘约定一致，不允许借多层
        # ".." 指向根目录树之外某个恰好也叫 lvtrace 的目录。
        # 根外文件（测试用任意目录、编辑器临时文件）退化为不得逃出 base_dir。
        root = self._workflows_root_for(base_dir)
        if root is not None:
            if resolved.parent != root / "lvtrace":
                raise WorkflowUserError(
                    f"input_trace 越权引用工作流目录之外的文件: {reference}")
        else:
            base = base_dir.resolve()
            try:
                resolved.relative_to(base)
            except ValueError:
                raise WorkflowUserError(
                    f"input_trace 越权引用工作流目录之外的文件: {reference}"
                ) from None
        return resolved

    @staticmethod
    def _workflows_root_for(base_dir: Path) -> Path | None:
        """base_dir 所属的 workflows 根目录（local/system 三选一）

        未命中已知根（测试用任意目录、编辑器临时文件）时返回 None。
        """
        resolver = get_resolver()
        resolved_base = base_dir.resolve()
        for root in (resolver.system_dir, resolver.local_dir):
            candidate = (root / "workflows").resolve()
            try:
                resolved_base.relative_to(candidate)
            except (ValueError, OSError):
                continue
            return candidate
        return None

    def _proc_bodies_with_base_dir(
        self, procs: dict[str, ProcDef],
    ) -> list[tuple[list, Path | None]]:
        """把 {name: ProcDef} 展开成 (过程体, 定义文件所在目录) 列表

        定义文件目录来自 _proc_sources[name]（parse_file 记录的绝对
        路径）——过程可能来自 import 引入的另一个 .wf，relative 路径
        必须相对它自己的文件解析，不能沿用调用方/根文件的目录。
        未命中 _proc_sources（测试直接构造 ProcDef 不经注册）时退回
        self._base_dir。
        """
        result = []
        for name, proc in procs.items():
            source = self._proc_sources.get(name)
            base = Path(source).parent if source is not None else self._base_dir
            result.append((proc.body, base))
        return result

    def _validate_input_traces(self, program) -> None:
        """静态校验：input_trace 路径与内容必须在执行任何动作前全部合法

        遍历顶层语句与所有已加载过程体（含 import 引入的），与
        _validate_named_waits / _validate_refs_bound 同样的覆盖范围——
        否则导入文件里的 replay 只能等真正执行到那一行才暴露问题。
        """
        bodies = [(program.body, self._base_dir)]
        bodies += self._proc_bodies_with_base_dir(self._procs)
        self._validate_input_traces_scoped(bodies)

    def _validate_input_traces_scoped(
        self, bodies: list[tuple[list, Path | None]],
    ) -> None:
        """限定范围的 input_trace 校验：每个语句体各自带上其定义文件目录

        供 load_subcalls 使用，避免重复校验已加载过程；也是
        _validate_input_traces 的公共实现。校验期顺带把解码结果缓存进
        _input_trace_cache，执行期 _exec_replay_input_trace 直接复用，
        避免同一份 .lvtrace 在一次运行内解码两次。
        """
        def walk(value):
            if isinstance(value, ReplayInputTrace):
                yield value
                return
            if isinstance(value, dict):
                for item in value.values():
                    yield from walk(item)
                return
            if isinstance(value, (list, tuple)):
                for item in value:
                    yield from walk(item)
                return
            if is_dataclass(value):
                for field in fields(value):
                    yield from walk(getattr(value, field.name))

        for body, base_dir in bodies:
            for node in walk(body):
                path = self._resolve_input_trace_path(node.path, base_dir=base_dir)
                try:
                    trace = load_input_trace(path)
                except InputTraceError as exc:
                    raise WorkflowUserError(str(exc)) from exc
                self._input_trace_cache[path] = trace
                # 校验期已缓存，执行期不再二次解码

    # ─── Python 桥：subcall 加载与调用 ────────────────────────

    def load_subcalls(
        self, wf_path: str | Path, *, validate_refs: bool = True,
    ) -> None:
        """加载 .wf 文件的 def 定义为可调用过程（不执行顶层语句）

        供 Python 工作流经 call_subcall 复用 DSL 子过程，避免同一导航/
        操作序列在 Python 与 DSL 两处重复维护。

        每次调用都读取当前文件内容，未变化内容复用解析结果，修改立即生效。后加载的同名过程覆盖
        先加载的。相对路径以 workflows 根为基准经 resolver 解析（local
        影子层优先）；import 链递归加载；与 _execute_dsl 同样跑两道静态
        校验（命名等待 / 布局引用）。

        ``validate_refs=False`` 跳过布局引用校验，供没有目标布局的离线检查
        使用：命名等待仍会校验，布局引用由真正执行任务时再按实际布局校验，
        避免拿错布局误判合法工作流。

        注意：后续 execute(.wf) 会重置 _procs，已加载的 subcall 过程将失效。
        若需 DSL 执行期间保留 subcall，请在 execute 之后重新 load_subcalls。
        """
        path = Path(wf_path)
        if not path.is_absolute():
            found = get_root_resolver().resolve_read(f"workflows/{path.as_posix()}")
            if found is None:
                raise WorkflowUserError(
                    f"load_subcalls: 找不到子过程文件 workflows/{path.as_posix()}")
            path = Path(found)
        resolved = path.resolve()
        key = str(resolved)

        program = parse_file(resolved)
        # 每次显式调用都创建新的加载集合：本次 import 图内去重，
        # 但下一次 load_subcalls 仍会检查当前文件内容，保留热更新语义。
        loaded_procs: dict[str, ProcDef] = {}
        loaded_sources: dict[str, str] = {}
        # 外置脚本按合并处理：主任务已登记的保留，本次 import 新增的并入；
        # 校验失败时回滚到加载前的快照
        previous_scripts = dict(self._script_modules)
        old_base, old_rel = self._base_dir, self._wf_rel_dir
        self._base_dir = resolved.parent
        self._wf_rel_dir = self._workflows_rel_dir(resolved)
        try:
            self._resolve_imports(
                program,
                import_stack=[key],
                imported_files={key},
                loaded_procs=loaded_procs,
                loaded_sources=loaded_sources,
            )
        finally:
            self._base_dir, self._wf_rel_dir = old_base, old_rel
        for name, proc_def in program.procs.items():
            self._register_loaded_proc(
                name, proc_def, program.source, loaded_procs, loaded_sources)

        # 临时合并后校验整个加载单元；若校验失败则恢复原过程表，
        # 避免显式热加载失败时留下半套新定义。
        previous_procs = self._procs.copy()
        previous_sources = self._proc_sources.copy()
        self._procs.update(loaded_procs)
        self._proc_sources.update(loaded_sources)

        loaded_proc_names = set(loaded_procs)
        loaded_bodies = [proc.body for proc in loaded_procs.values()]
        try:
            self._validate_named_waits_scoped(program.body, loaded_bodies)
            if validate_refs:
                self._validate_refs_bound_scoped(
                    program.body, loaded_proc_names, program.source)
            self._validate_input_traces_scoped(
                [(program.body, resolved.parent)]
                + self._proc_bodies_with_base_dir(loaded_procs))
        except Exception:
            self._procs = previous_procs
            self._proc_sources = previous_sources
            self._script_modules = previous_scripts
            raise
        # 校验通过后才真正加载脚本（与 _execute_dsl 同一时机语义）。
        # 注意语义：_load_script_modules 会清空函数表后重跑**全部**已登记脚本
        # 的模块顶层代码（不只是本次新增的），因此任务中途 import 子 .wf 时，
        # 主任务先前加载过的脚本会再执行一次顶层代码、模块级状态被重置。
        # 脚本顶层应保持无副作用；确需保留状态请放在引擎变量里。
        self._load_script_modules()
        logger.debug(f"load_subcalls: {key} → 注册 {len(loaded_procs)} 个过程")

    def call_subcall(self, name: str, args: list | None = None):
        """调用已加载的 DSL 子过程，返回其 return 值（变量/output 隔离）

        与 DSL 内 call 语句同语义：子过程从干净变量表开始，结束恢复
        调用方快照；return 值直接返回给 Python 调用方（约定 return < 0
        表示错误）。未加载的过程直接报错，不走静默降级。
        """
        proc_def = self._procs.get(name)
        if proc_def is None:
            raise ValueError(
                f"call_subcall: 过程 {name} 未加载，请先 load_subcalls 对应 .wf 文件")
        logger.debug(f"--- call_subcall {name}({len(args or [])} args) ---")
        return_value, _callee_output = self._run_proc(proc_def, list(args or []))
        return return_value

    def _execute_dsl(self, wf_path: Path) -> dict:
        """加载并执行 .wf 文件（独立任务包在执行期自动合并场景/布局并于退出时释放）"""
        from ..package import task_package_runtime_scope

        self._ensure_workflow()
        resolved = Path(wf_path).resolve()
        prev_layout = self._layout
        with task_package_runtime_scope(resolved, prev_layout) as active_layout:
            self._layout = active_layout
            # Python 门面（BaseWorkflow）在作用域外创建，自己持有一份 _layout 引用，
            # scan/find/click 都经它解析区域。任务包合并出的布局必须同步过去，
            # 否则包私有场景一律按合并前的全局布局查找，运行期全报「区域未绑定坐标」。
            facade = self._workflow
            prev_facade_layout = getattr(facade, "_layout", None)
            if (facade is not None and active_layout is not None
                    and active_layout is not prev_layout):
                facade._layout = active_layout
            try:
                return self._execute_dsl_in_scope(resolved)
            finally:
                if facade is not None and prev_facade_layout is not None:
                    facade._layout = prev_facade_layout
                self._layout = prev_layout

    def _execute_dsl_in_scope(self, resolved: Path) -> dict:
        program = self._load_and_validate(resolved)
        # 静态校验全部通过后才执行外置脚本的模块顶层代码：脚本写错不会
        # 在校验失败的路径上留下"跑了一半"的副作用
        self._load_script_modules()

        logger.info(f"=== DSL 工作流开始: {resolved.stem} ({len(program.body)} 条顶层指令, {len(self._procs)} 个过程) ===")

        try:
            # import 已在加载阶段解析完成；调试时仍把根脚本中的每条 import
            # 作为一条可见语句，单步放行后不进入被导入文件。
            for imp in program.imports:
                self._exec_stmt(imp)
            self._exec_body(program.body)
        except _GotoSignal as sig:
            logger.error(f"goto 目标标签不存在: {sig.target}")
            return self.output
        except _ReturnSignal as sig:
            self.return_value = sig.value  # 捕获顶层 return 值
            logger.info(f"=== DSL 工作流正常返回，收集到 {len(self.output)} 项数据 ===")
            return self.output
        except _BreakSignal:
            # 停止请求在顶层语句边界触发时 _BreakSignal 会穿透到顶层，
            # 同样视为正常停止，返回已收集的部分结果
            logger.info(f"=== DSL 工作流被停止，收集到 {len(self.output)} 项数据 ===")
            return self.output
        except Exception as exc:
            if self._is_stop_aborted_transport(exc):
                logger.info(
                    f"=== DSL 工作流被停止（设备操作已中止: {exc}），"
                    f"收集到 {len(self.output)} 项数据 ==="
                )
                return self.output
            raise

        if self._stop_check():
            # _exec_body 遇到停止请求是正常 return（不抛信号），顶层因此走到这里。
            # 打成「完成」会让调用方把「被停止、没走到 return」误当成正常结束，
            # 批量层就会把 return_value=None 当成 success + 空返回值。
            logger.info(f"=== DSL 工作流被停止，收集到 {len(self.output)} 项数据 ===")
            return self.output
        logger.info(f"=== DSL 工作流完成，收集到 {len(self.output)} 项数据 ===")
        return self.output

    @staticmethod
    def _workflows_rel_dir(path: Path) -> str | None:
        """计算 wf 文件所在目录相对 workflows 根的 posix 路径

        命中 local/system 任一层的 workflows 目录时返回相对目录
        （顶层为 ""），否则 None（编辑器临时文件、外部绝对路径执行）。
        """
        resolver = get_resolver()
        for root in (resolver.system_dir, resolver.local_dir):
            try:
                rel = path.resolve().relative_to((root / "workflows").resolve())
            except (ValueError, OSError):
                continue
            return rel.parent.as_posix() if rel.parent != Path(".") else ""
        return None

    @staticmethod
    def _register_loaded_proc(
        name: str,
        proc_def: ProcDef,
        source: str,
        loaded_procs: dict[str, ProcDef],
        loaded_sources: dict[str, str],
    ) -> None:
        """将过程注册到本次加载单元，拒绝跨文件的隐式覆盖。"""
        previous_source = loaded_sources.get(name)
        if previous_source is not None:
            raise WorkflowUserError(
                f"过程 {name} 定义冲突:\n"
                f"- {previous_source}\n"
                f"- {source}"
            )
        loaded_procs[name] = proc_def
        loaded_sources[name] = source

    def _resolve_script_import(self, rel: str, imported_files: set[str]) -> None:
        """登记 import 的外置 Python 脚本，只接受本地配置层。

        路径已由 ``_normalize_import_path`` 限制在 workflows 根内。这里再加
        一条层级限制：只认 ``config/local``。系统配置可被在线下发，允许它带
        .py 等于把下发通道变成任意代码执行入口，所以命中 system 直接报错——
        不做「忽略这条 import」的降级，静默忽略会让人以为脚本已经加载。
        """
        resolver = get_resolver()
        resolved = resolver.resolve_read(f"workflows/{rel}")
        if resolved is None:
            raise WorkflowUserError(
                f"import 找不到脚本: {rel}"
                f"（config/local/workflows/ 下没有它）")
        path = Path(resolved).resolve()
        local_path = (resolver.local_dir / "workflows" / rel).resolve()
        if path != local_path:
            raise WorkflowUserError(
                f"外部脚本只允许来自本地配置层: {rel}\n"
                f"命中的是系统配置 config/system/workflows/{rel}。\n"
                f"系统配置可被在线下发，执行其中的 Python 等于允许远程下发"
                f"任意代码；请把脚本放到 config/local/workflows/ 下再 import。")
        key = str(path)
        if key in imported_files:
            return
        imported_files.add(key)
        self._script_modules[rel] = key

    def _load_script_modules(self) -> None:
        """加载本次 import 的外置脚本，把 @builtin_func 收进引擎命名空间。

        每次执行都从源码重新编译，脚本改完再跑即生效。不走 importlib 的
        文件加载器：那条路带 __pycache__，同一秒内改两次文件会命中旧字节码，
        而"随时改随时生效"正是外置脚本的用法。模块名按路径取哈希挂进
        sys.modules，供脚本内绝对导入使用。
        """
        from ..builtins import capture_registrations, get_function

        self._script_funcs.clear()
        if not self._script_modules:
            return
        loaded_modules: list[str] = []
        try:
            for rel, path in self._script_modules.items():
                module_name = (
                    f"lvjiang_script_"
                    f"{hashlib.sha1(path.encode('utf-8')).hexdigest()[:12]}"
                )
                try:
                    code = compile(
                        Path(path).read_text(encoding="utf-8"), path, "exec")
                except (OSError, SyntaxError) as exc:
                    raise WorkflowUserError(
                        f"外部脚本执行失败: {rel}"
                        f"（{type(exc).__name__}: {exc}）") from exc
                module = types.ModuleType(module_name)
                module.__file__ = path
                sys.modules[module_name] = module
                loaded_modules.append(module_name)
                try:
                    with capture_registrations() as registered:
                        exec(code, module.__dict__)
                except Exception as exc:
                    raise WorkflowUserError(
                        f"外部脚本执行失败: {rel}"
                        f"（{type(exc).__name__}: {exc}）") from exc
                for name, fn in registered.items():
                    if name in self._script_funcs:
                        raise WorkflowUserError(
                            f"外部脚本函数重名: {name}，"
                            f"多个 import 的脚本都注册了它")
                    if get_function(name) is not None:
                        raise WorkflowUserError(
                            f"外部脚本函数与内置函数重名: {name}，请换个名字")
                    self._script_funcs[name] = fn
                logger.debug(f"外部脚本 {rel} → 注册 {len(registered)} 个函数")
        except Exception:
            for module_name in loaded_modules:
                sys.modules.pop(module_name, None)
            self._script_funcs.clear()
            raise

    def _resolve_imports(
        self,
        program,
        import_stack: list[str],
        imported_files: set[str],
        loaded_procs: dict[str, ProcDef],
        loaded_sources: dict[str, str],
    ) -> None:
        """递归解析 import 图，收集本次加载单元的所有 def。

        import 路径一律**相对 workflows 根**（不是相对当前文件所在目录），
        经 resolver 跨层解析（local 影子优先 → system）。所以 subcall 内部
        互相 import 也要写全 ``subcall/xxx.wf``。

        这样每条 import 都独立地从根算起，不累积路径，越界检查退化成对
        单条路径的判断，也不需要在递归时维护「当前目录」这类状态。

        import_stack 保留当前递归链的真实顺序，用于循环检测；
        imported_files 记录本次加载已解析的规范绝对路径，用于菱形依赖去重。
        """
        for imp in program.imports:
            rel = _normalize_import_path(imp.path)
            # 外置 Python 脚本：此处只做层级与路径校验并登记，
            # 模块真正加载推迟到执行前（_load_script_modules）
            if rel.endswith(".py"):
                self._resolve_script_import(rel, imported_files)
                continue
            resolved = get_root_resolver().resolve_read(f"workflows/{rel}")
            if resolved is None:
                raise WorkflowUserError(
                    f"import 找不到文件: {rel}"
                    f"（config/local、config/system 的 "
                    f"workflows/ 下都没有它）")
            imp_path = Path(resolved)
            imp_resolved = str(imp_path.resolve())

            # 循环检测
            if imp_resolved in import_stack:
                cycle_start = import_stack.index(imp_resolved)
                chain = " -> ".join(
                    [*import_stack[cycle_start:], imp_resolved])
                raise WorkflowUserError(f"循环 import 检测: {chain}")

            # 同一规范绝对路径在一次加载中只处理一次。
            if imp_resolved in imported_files:
                logger.debug(f"import: {imp.path} → 已加载，跳过")
                continue
            imported_files.add(imp_resolved)

            # 解析导入文件
            imp_program = parse_file(imp_path)
            new_stack = [*import_stack, imp_resolved]

            # 递归：路径恒从根算起，无需切换任何「当前目录」状态
            self._resolve_imports(
                imp_program,
                new_stack,
                imported_files,
                loaded_procs,
                loaded_sources,
            )

            # 收集子文件的 def（平铺到当前命名空间）
            for name, proc_def in imp_program.procs.items():
                self._register_loaded_proc(
                    name,
                    proc_def,
                    imp_program.source,
                    loaded_procs,
                    loaded_sources,
                )
            logger.debug(f"import: {imp.path} → 注册 {len(imp_program.procs)} 个过程")

    def _validate_refs_bound(self, program, *, reachable_only: bool = True):
        """解析后静态校验：脚本引用的坐标必须已在当前布局绑定

        遍历顶层语句与所有过程体（含 import 引入的），搜集全部静态引用，
        逐条比对布局中的区域 / 坐标点 / 方向 / 面板。key 拼错、把中文名当
        key 写、布局漏绑都在这里一次性列出，不进入执行阶段 —— 否则要等
        执行到那一行才炸，前面的步骤已经把游戏点到别处去了。
        """
        refs = collect_refs(program.body, self._procs,
                           proc_sources=self._proc_sources, source=program.source,
                           reachable_only=reachable_only, run_env=self.run_env)
        problems = check_refs(refs, self._layout)
        if problems:
            raise WorkflowUserError(format_problems(problems))

    def _validate_named_waits(self, program):
        """解析后静态校验：wait 引用的命名等待参数必须已定义

        命名等待全部来自 delay_params（配置管理「等待参数」页，app.yaml delay_params 节），
        遍历顶层语句与所有过程体（含 import 引入的），引用未定义的 key
        直接报错返回，不进入执行阶段。
        """
        missing: dict[str, int] = {}  # key → 首次出现行号
        for body in [program.body, *(p.body for p in self._procs.values())]:
            self._collect_missing_waits(body, missing)
        if missing:
            detail = "、".join(f"{name}(行 {line})" for name, line in missing.items())
            raise WorkflowUserError(
                f"wait 引用了未定义的等待参数: {detail}，请先在配置管理→等待参数中定义")

    def _validate_literal_press_keys(self, program) -> None:
        """校验顶层及 import/def 中的 ``press \"KEY\"`` 字面量。"""
        problems: list[str] = []
        self._collect_invalid_press_keys(
            program.body, str(program.source or ""), problems)
        for name, proc in self._procs.items():
            self._collect_invalid_press_keys(
                proc.body, self._proc_sources.get(name, ""), problems)
        if problems:
            raise WorkflowUserError(
                "press 使用了非法按键：\n" + "\n".join(problems))

    def _validate_proc_scope_reads(self, program) -> None:
        """静态校验：可达过程不能读取本作用域不存在的名字。

        过程启动时用的是「全局表副本 + 形参」（见 ``data_ops._run_proc``），
        没声明过的名字一律读到 null。变量名拼错、漏写 ``global`` 都不会抛错，
        只会让条件恒假、循环体一次都不进。只查从顶层 call 可达的过程：
        没被调用的库过程，其可选 global 属于调用方，不在这次加载里判定。
        """
        if not program.body:
            # 纯过程库没有顶层 call，可达集为空。作用域留到 import 它的脚本、
            # 按实际调用到的过程再查。
            return
        problems = check_proc_scope_reads(
            program,
            self._procs,
            proc_sources=self._proc_sources,
            global_names=collect_global_names(
                program.body, *(p.body for p in self._procs.values())),
            reachable_only=True,
            run_env=self.run_env,
        )
        if problems:
            detail = "\n".join(
                f"  {p.source}:{p.line_no} {p.describe()}" for p in problems)
            raise WorkflowUserError(
                f"过程作用域检查未通过，共 {len(problems)} 处：\n{detail}\n"
                "过程内只能读取形参、本过程赋值过的变量，以及 global 声明过的变量")

    def _validate_metadata_defaults(self, program, metadata: dict) -> None:
        """静态校验：metadata 参数默认值不能与代码 ``default`` 语句漂移。

        批量入口按 ``#% parameters[].default`` 注入，单跑与调试按 ``default $x =
        ...`` 回落，两边各写一套。漂移后同一脚本在两种入口下行为不同。
        """
        problems = check_metadata_defaults(metadata, program)
        if problems:
            detail = "\n".join(f"  {p.describe()}" for p in problems)
            raise WorkflowUserError(
                f"参数默认值不一致，共 {len(problems)} 处：\n{detail}\n"
                "批量入口按 #% parameters 的 default 注入，单跑按 default 语句，"
                "两处必须一致")

    def _validate_progress_declarations(self, program, metadata: dict) -> None:
        """静态校验：``#% provides: [progress]`` 必须与可达进度调用一致。"""
        problems = check_progress_declarations(
            metadata, program, self._procs, run_env=self.run_env,
        )
        if problems:
            detail = "\n".join(f"  {p.describe()}" for p in problems)
            raise WorkflowUserError(
                f"进度能力声明检查未通过，共 {len(problems)} 处：\n{detail}")

    def _collect_invalid_press_keys(
        self, stmts: list, source: str, problems: list[str],
    ) -> None:
        """递归收集非法 press 字面量；``press $var`` 不在静态范围内。"""
        for node in stmts:
            if isinstance(node, Press):
                for key in node.keys or (node.key,):
                    if not isinstance(key, str):
                        continue
                    try:
                        validate_key_name(key)
                    except ValueError:
                        location = (f"{source}:{node.line_no}"
                                    if source else f"行 {node.line_no}")
                        problems.append(f"{location}: {key!r}")
            if isinstance(node, If):
                self._collect_invalid_press_keys(
                    node.then_body, source, problems)
                self._collect_invalid_press_keys(
                    node.else_body, source, problems)
            elif isinstance(node, (For, ForRange, Loop, WhileLoop, UntilLoop)):
                self._collect_invalid_press_keys(node.body, source, problems)
            elif isinstance(node, Try):
                self._collect_invalid_press_keys(node.body, source, problems)
                self._collect_invalid_press_keys(
                    node.catch_body, source, problems)

    def _collect_missing_waits(self, stmts: list, missing: dict[str, int]):
        """递归收集语句体中引用未定义命名等待的 Wait / WaitStable 节点"""
        for node in stmts:
            match node:
                case Wait(delay=Literal(value=str() as name)):
                    if name not in self._delay_params:
                        missing.setdefault(name, node.line_no)
                case WaitStable():
                    # wait stable 各参数也可能是 @命名延迟，需校验
                    for field in (node.timeout, node.threshold, node.interval,
                                  node.stable_duration, node.least):
                        if (isinstance(field, Literal)
                                and isinstance(field.value, str)
                                and field.value not in self._delay_params):
                            missing.setdefault(field.value, node.line_no)
                case If():
                    self._collect_missing_waits(node.then_body, missing)
                    self._collect_missing_waits(node.else_body, missing)
                case For() | ForRange() | Loop() | WhileLoop() | UntilLoop():
                    self._collect_missing_waits(node.body, missing)
                case Try():
                    self._collect_missing_waits(node.body, missing)
                    self._collect_missing_waits(node.catch_body, missing)

    def _validate_named_waits_scoped(self, top_body: list, proc_bodies: list):
        """限定范围的命名等待校验：仅检查指定的语句体列表

        供 load_subcalls 使用，避免重复校验已加载过程。
        """
        missing: dict[str, int] = {}
        for body in [top_body, *proc_bodies]:
            self._collect_missing_waits(body, missing)
        if missing:
            detail = "、".join(f"{name}(行 {line})" for name, line in missing.items())
            raise WorkflowUserError(
                f"wait 引用了未定义的等待参数: {detail}，请先在配置管理→等待参数中定义")

    def _validate_refs_bound_scoped(self, top_body: list, proc_names: set, source: str):
        """限定范围的布局引用校验：仅检查顶层语句与指定过程

        供 load_subcalls 使用，避免重复校验已加载过程。

        ``run_env`` 必须传：本端点不执行的分支不该参与校验。漏传时
        collect_refs 按「环境未知」保守检查两路 ``env()`` 分支，另一端
        那颗只摆了坐标、没绑模板的占位区域就会被判成绑定缺失——安卓
        批量检查因此被桌面分支的 ``game_main_page.dongzuo`` 挡在门外。
        """
        # 构造仅包含指定过程的子集用于 collect_refs
        scoped_procs = {n: self._procs[n] for n in proc_names if n in self._procs}
        scoped_sources = {n: self._proc_sources.get(n, source) for n in proc_names}
        refs = collect_refs(top_body, scoped_procs,
                           proc_sources=scoped_sources, source=source,
                           run_env=self.run_env)
        problems = check_refs(refs, self._layout)
        if problems:
            raise WorkflowUserError(format_problems(problems))

    def _execute_python_workflow(self, workflow: BaseWorkflow) -> dict:
        """执行 Python 工作流实例"""
        # reset_state() 会刷新 reference 服务，必须先完成生命周期注入。
        workflow._reference_recognizer = self._reference_recognizer
        workflow.runtime_clock = self.runtime_clock
        workflow.reset_state()
        workflow.variables.update(self.variables)
        # 注入引擎引用，使工作流内调用的 UI 交互内置函数
        # （confirm/pause/input）能经 _ui_callback 走 Qt 主线程桥
        workflow._engine = self
        # 工作流实例作为 Python 门面：期间经 call_subcall 执行的
        # DSL 子过程与业务流共用当前引擎的原语和运行时状态。
        self._workflow = workflow
        self._provides = frozenset(
            str(x) for x in (getattr(workflow, "PROVIDES", ()) or ()) if x
        )
        logger.info(f"=== Python 工作流开始: {workflow.__class__.__name__} ===")
        try:
            result = workflow.run()
        except _BreakSignal:
            # DSL 子过程和动作等待以 _BreakSignal 传递停止请求。Python 工作流
            # 调用这些能力时，信号会越过 call_subcall 回到此边界；它是正常
            # 用户停止，不应落入通用异常日志。
            logger.info("Python 工作流收到停止请求")
            result = workflow.output
        except WorkflowAbort:
            # 宿主中止不是工作流失败，不能包成 WorkflowExecutionError——那会
            # 让宿主拿不到原始信号，按普通异常重试或报错。
            logger.info("Python 工作流被宿主中止")
            raise
        except Exception as exc:
            if self._is_stop_aborted_transport(exc):
                logger.info(f"Python 工作流收到停止请求，已中止设备操作: {exc}")
                result = workflow.output
            else:
                # 意外异常必须作为失败传播到运行线程/UI。过去这里返回部分 output，
                # 调用方会按“正常完成”保存 session 和结果，掩盖真实失败。
                #
                # 默认把失败前已产生的输出记进日志：异常一路抛到 UI 后走的是
                # 「异常退出」分支，那条路不落盘结果。拥有专用报告且输出很大的
                # 工作流可关闭该日志；partial_output 仍保留在异常对象中。
                name = workflow.__class__.__name__
                log_partial_output = getattr(
                    workflow, "LOG_PARTIAL_OUTPUT_ON_FAILURE", True)
                if workflow.output and log_partial_output:
                    # default=str：output 里可能有 dataclass / Path 等非 JSON 类型。
                    # 整段再套 try：日志失败绝不能盖住真正的异常。
                    try:
                        import json
                        dumped = json.dumps(
                            workflow.output, ensure_ascii=False,
                            indent=2, default=str)
                    except Exception:  # noqa: BLE001 排障日志不值得再抛
                        dumped = repr(workflow.output)
                    logger.error(f"Python 工作流 {name} 失败前已产生的输出:\n{dumped}")
                raise WorkflowExecutionError(name, workflow.output) from exc
        finally:
            # 清理：避免引擎复用时泄漏过期工作流引用
            self._workflow = None
        logger.info(f"=== Python 工作流完成，收集到 {len(result)} 项数据 ===")
        return result

    def _is_stop_aborted_transport(self, exc: BaseException) -> bool:
        """判断传输/连接异常是否由用户主动停止触发。

        安卓代理输入（AgentInput._call）与连接恢复协调器检测到 stop_check()
        时会抛出 AgentTransportError / AdbConnectionError 以立即打断下发或重试。
        这类异常属于正常用户停止，不应按工作流崩溃上报。
        """
        if not self._stop_check():
            return False
        return isinstance(exc, InputTransportError)

    # ─── 语句执行 ──────────────────────────────────────────

    def _exec_body(self, stmts: list) -> None:
        """执行一组语句（含 goto 跳转支持）

        collect 的输出记录到 self._collect_output，不中断执行流。
        仅 break/goto/停止请求 才会提前终止。
        goto 信号会向上传播，直到找到包含目标标签的层级。
        goto 跳转次数与循环迭代共用 ``_loop_limit``：没有计数时
        ``@a ... goto a`` 会一直转到用户点停止，无人值守下白烧 CPU。
        """
        pc = 0
        jumps = 0
        while pc < len(stmts):
            if self._stop_check():
                logger.info("工作流被用户停止")
                return
            self._wait_if_paused()  # 暂停检查：阻塞直到恢复或停止

            node = stmts[pc]

            try:
                self._exec_stmt(node)
            except _GotoSignal as sig:
                target = sig.target
                # 检查当前层级的标签索引
                local_index = self._build_label_index(stmts)
                if target in local_index:
                    jumps += 1
                    if self._loop_limit and jumps > self._loop_limit:
                        logger.error(
                            f"goto 超过 {self._loop_limit} 次跳转，强制退出本层语句防死循环；"
                            "确需更多轮次请在文件头声明 #% requires: [unbounded_loops]")
                        return
                    pc = local_index[target]
                    continue  # 从标签位置继续，不 pc+1
                else:
                    # 当前层级没有该标签，向上传播
                    raise
            except _ReturnSignal:
                raise  # return 直接穿透，不记错误日志
            except _BreakSignal:
                raise  # break 直接穿透，由 loop/for 处理
            except _ContinueSignal:
                raise  # continue 直接穿透，由循环处理
            except WorkflowAbort:
                # 宿主要求中止（无人值守撞弹窗）。这不是执行错误，按异常记账
                # 会在每一层嵌套各打一遍 ERROR + traceback，把一次正常改道
                # 渲染成连环崩溃；要不要记失败由宿主判断。
                raise
            except BaseException as e:
                if self._try_depth and isinstance(
                    e, (WorkflowUserError, KeyError, ValueError, TypeError)
                ):
                    raise
                self._report_statement_failure(e, node)
                raise  # 异常即终止，不跳过继续

            pc += 1

    def _report_statement_failure(self, error: BaseException, node) -> None:
        """按异常类别记一次语句失败，同一次失败只记在最内层。

        `if` / 循环 / 子过程里失败会穿透每一层 `_exec_body`，逐层记账会把一次
        失败打印成多份重复 ERROR + 堆栈，看起来像连环崩溃。所以在异常实例上
        打标记，只让行号最准确的最内层记账。

        预期结果（`ExpectedError`，例如 `profile_reject` 的业务拒绝）消息里已经
        写清原因，按级别记一行；只有意外异常才附堆栈。
        """
        if getattr(error, "_dsl_reported", False):
            return
        try:
            error._dsl_reported = True  # type: ignore[attr-defined]
        except AttributeError:  # 少数内置异常不允许挂属性；宁可重复记也不炸
            pass
        line_info = (
            f"(行 {node.line_no})"
            if getattr(node, "line_no", None) else ""
        )
        if isinstance(error, ExpectedError):
            error.log_reason(f"DSL 执行终止 {line_info}".rstrip())
            return
        logger.error(f"DSL 执行异常 {line_info}: {error}")
        logger.error(f"异常详情:\n{traceback.format_exc()}")

    def _exec_stmt(self, node):
        """执行单条语句"""
        if isinstance(node, SceneDeclaration):
            return
        # 语句边界也检查停止标志，让 F10 在两条语句之间立即生效
        if self._stop_check():
            raise _BreakSignal()
        self._wait_if_paused()  # 暂停检查
        self._ensure_capture_channel()
        self._debug_before_stmt(node)
        match node:
            case AndroidAppAction():
                self._exec_android_app(node)
            case Click():
                self._exec_click(node)
            case Place():
                self._exec_place(node)
            case Move():
                self._exec_move(node)
            case ReplayInputTrace():
                self._exec_replay_input_trace(node)
            case Scroll():
                self._exec_scroll(node)
            case Drag():
                self._exec_drag(node)
            case Press():
                self._exec_press(node)
            case Paste():
                self._exec_paste(node)
            case Wait():
                self._exec_wait(node)
            case WaitStable():
                self._exec_wait_stable(node)
            case Align():
                self._exec_align(node)
            case Scan():
                from_last, screen = self._vision_source_args(node)
                with self.capture_source(from_last=from_last, screen=screen):
                    self._exec_scan(node)
            case Recognize():
                from_last, screen = self._vision_source_args(node)
                with self.capture_source(from_last=from_last, screen=screen):
                    self._exec_recognize(node)
            case Find():
                from_last, screen = self._vision_source_args(node)
                with self.capture_source(from_last=from_last, screen=screen):
                    self._exec_find(node)
            case Collect():
                self._exec_collect(node)
            case Log():
                if isinstance(node.message, FuncCall):
                    msg = str(self._call_func(node.message))
                else:
                    val = self._resolve(node.message)
                    msg = "null" if val is None else val
                _log_func = {
                    "debug": logger.debug,
                    "info": logger.info,
                    "warn": logger.warning,
                    "error": logger.error,
                }.get(node.level, logger.info)
                _log_func(msg)
            case Screenshot():
                self._exec_screenshot(from_last=node.from_last)
            case If():
                self._exec_if(node)
            case For():
                self._exec_for(node)
            case ForRange():
                self._exec_for_range(node)
            case Loop():
                self._exec_loop(node)
            case WhileLoop():
                self._exec_while_loop(node)
            case UntilLoop():
                self._exec_until_loop(node)
            case Break():
                raise _BreakSignal()
            case Continue():
                raise _ContinueSignal()
            case Global():
                self._exec_global(node)
            case Return():
                value = self._resolve(node.value) if node.value is not None else None
                raise _ReturnSignal(value)
            case Label():
                pass  # 标签无操作
            case Goto():
                raise _GotoSignal(node.target)
            case Eval():
                self._exec_eval(node)
            case EvalFieldChainAssign():
                self._exec_eval_field_assign(node)
            case Import():
                pass  # import 在 _execute_dsl 中已处理，运行时跳过
            case CallProc():
                self._exec_call_proc(node)
            case Try():
                self._exec_try(node)
            case Timeline():
                self._exec_timeline(node)
            case _:
                logger.error(f"未知节点类型: {type(node).__name__}")

    def _exec_android_app(self, node: AndroidAppAction) -> None:
        """执行 app stop/start，实际能力统一委托给同名内置函数。"""
        default_timeout = 15.0 if node.action == "stop" else 30.0
        timeout = self._resolve(node.timeout) if node.timeout is not None else default_timeout
        call = FuncCall(
            func_name=f"app_{node.action}",
            func_args=[Literal(self._resolve(node.name)), Literal(timeout)],
            line_no=node.line_no,
        )
        self._call_func(call)

    def _exec_global(self, node: Global) -> None:
        """注册共享变量名，并把当前作用域已有值提升到全局表。"""
        for name in node.names:
            self._global_variable_names.add(name)
            if name in self.variables:
                self._global_variables[name] = self.variables[name]
            elif name in self._global_variables:
                self.variables[name] = self._global_variables[name]

    def _sync_global_variables(self) -> None:
        """把当前作用域中已声明的全局变量写回共享表。"""
        for name in self._global_variable_names:
            if name in self.variables:
                self._global_variables[name] = self.variables[name]

    def _apply_global_variables(self) -> None:
        """把共享表的最新值注入当前作用域。"""
        for name, value in self._global_variables.items():
            if name in self._global_variable_names:
                self.variables[name] = value

    def _exec_replay_input_trace(self, node: ReplayInputTrace):
        """绕过逐条 DSL 调度，一次交给桌面输入后端实时回放。"""
        replay = getattr(self._input, "replay_input_trace", None)
        if replay is None:
            raise WorkflowUserError(
                "replay input_trace 仅支持桌面 SendInput 前台模式")
        path = self._resolve_input_trace_path(node.path)
        trace = self._input_trace_cache.get(path)
        if trace is None:
            # 缓存未命中：正常运行下校验期已填充过，这里只覆盖 call_subcall
            # 等绕过完整校验流程的边界场景，兜底重新解码一次。
            try:
                trace = load_input_trace(path)
            except InputTraceError as exc:
                raise WorkflowUserError(str(exc)) from exc
        if self._capture is None or self._layout is None:
            raise WorkflowUserError("当前工作流运行时没有输入回放能力")
        width, height = self._capture.get_capture_size()
        canvas = self._layout.get_canvas()
        replay(
            trace,
            canvas_width=max(1, round(canvas.w_ratio * width)),
            canvas_height=max(1, round(canvas.h_ratio * height)),
            stop_check=self._stop_check,
            pause_event=self._pause_event,
        )

    def _vision_source_args(self, node) -> tuple[bool, bool]:
        """把 scan/find/recognize 的取帧来源解析成 (from_last, screen)。

        静态 ``from last`` / ``from screen`` 直接取 AST 布尔；``from $var``
        在运行期取值，只接受 default/last/screen（大小写不敏感）。
        default 表示不干预，走后端默认取帧路径（流或设备截图由连接方式决定）。
        """
        source_var = getattr(node, "source_var", None)
        if source_var is None:
            return node.from_last, node.screen
        raw = self._resolve(source_var)
        line_no = getattr(node, "line_no", 0)
        suffix = f"(行 {line_no})" if line_no else ""
        if raw is None:
            raise WorkflowUserError(f"from 变量未定义{suffix}")
        value = str(raw).strip().lower()
        if value == "default":
            return False, False
        if value == "last":
            return True, False
        if value == "screen":
            return False, True
        raise WorkflowUserError(
            f"from 变量取值 {value!r} 无效：只支持 default/last/screen{suffix}")

    def _exec_screenshot(self, *, from_last: bool = False):
        """Save the explicitly selected frame; recording failure is non-fatal."""
        try:
            img = (self.get_last_capture_frame() if from_last
                   else self.capture_frame(source="screenshot"))
            if img is None:
                reason = "没有可复用截图" if from_last else "截图失败"
                logger.warning(f"screenshot: {reason}，未保存图片")
                return

            seq = self.last_capture_seq
            source = self.last_capture_source
            age = self.last_capture_age_seconds
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            out_dir = PROJECT_ROOT / "logs" / "image"
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = out_dir / f"image_{timestamp}_frame_{seq}.png"
            if not cv2.imwrite(str(out_path), img):
                logger.warning(f"screenshot: 图片保存失败 path={out_path} frame_seq={seq}")
                return
            logger.info(
                f"screenshot: 已保存 {out_path.resolve()} frame_seq={seq} "
                f"source={source} age={age:.3f}s")
        except Exception as exc:  # 留图失败不能覆盖原业务问题
            logger.warning(f"screenshot: 图片记录失败: {exc}")
