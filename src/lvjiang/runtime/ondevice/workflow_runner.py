"""设备端工作流引擎装配 — 把各硬件后端 + 布局 + DSL 引擎串起来

设备端没有 UI 层，需要自己把各组件装配起来供 DSL 引擎使用：
- A11yCapture（截图）
- A11yInput（输入）
- OCREngine（手机 C++ OCR 后端，共用清洗与区域归属）
- Layout（从 JSON 文件加载）
- WorkflowEngine（DSL 执行）

典型用法：
    from .workflow_runner import run_workflow
    result = run_workflow("scan_equipped")   # 脚本 id；也可传文件名或路径
"""
from __future__ import annotations

from typing import Callable

from loguru import logger

from ...core.config import load_user_config
from ...core.config.interface import get_interface_store
from ...core.layout.models import Layout
from ...core.ocr.engine import OCREngine
from ...i18n import tr
from ...workflows.engine import DeviceWorkflowEngineBuilder, WorkflowEngine
from ...workflows.profile_triggers import install_profile_trigger_executor
from .capture import A11yCapture
from .input import A11yInput

install_profile_trigger_executor()


def _create_capture() -> A11yCapture:
    """创建设备端截图后端"""
    return A11yCapture()


def _create_input(input_sim=None) -> A11yInput:
    """创建设备端输入后端"""
    return A11yInput(input_sim=input_sim)


def _create_ocr() -> OCREngine:
    """设备端原生 OCR；共享清洗、区域归属和业务解析保持不变。"""
    from ...core.ocr.config import load_device_ocr_config
    from .native_ocr import NativeOCRBackend
    config = load_device_ocr_config()
    return OCREngine(backend_factory=lambda: NativeOCRBackend(config),
                     region_pixel_budget=config.max_detector_pixels)


def _default_layout_name() -> str:
    """默认布局 key：session 的 active_layout → layouts.yaml 名册第一个

    Raises:
        RuntimeError: 无任何可用布局时
    """
    from ...core.layout.config import load_layout_entries
    keys = list(load_layout_entries())
    name = get_interface_store().get_active("layout", "")
    if name:
        if name not in keys:
            raise RuntimeError(tr("当前 active_layout 不存在：{name}").format(name=name))
        return name
    if keys:
        return keys[0]
    raise RuntimeError(tr("没有可用布局：session 未指定 active_layout 且 layouts.yaml 名册为空"))


def _load_layout(name: str) -> Layout:
    """加载布局（目录化结构：layouts.yaml + layouts/{name}/{scene}.json）

    Args:
        name: 布局名称

    Returns:
        Layout 实例
    """
    from ...core.layout.manager import load_layout_by_key
    layout = load_layout_by_key(name)
    if layout is None:
        logger.warning(f"布局不存在: {name}，使用空布局")
        return Layout(key=name, name=name)
    return layout


def create_engine(
    layout_name: str | None = None,
    stop_check: Callable[[], bool] | None = None,
    pause_event=None,
) -> WorkflowEngine:
    """创建设备端工作流引擎

    Args:
        layout_name: 布局名称，None 则用 session 活动布局/名册首个布局
        stop_check: 停止判据，引擎每条语句前轮询一次；None 表示不可停止

    Returns:
        装配好的 WorkflowEngine 实例
    """
    # 先加插件：.wf 里的游戏专属内置函数（to_equipment 等）靠插件导入时注册，
    # 未加载则 DSL 调用直接报未知函数（见 plugins 模块说明）。
    from .offline import configuration_status
    from .plugins import ensure_loaded

    if not configuration_status().get("ready"):
        raise RuntimeError("预置配置未就绪，请重新打开或更新应用")
    ensure_loaded()

    capture = _create_capture()
    ocr = _create_ocr()
    layout = _load_layout(layout_name or _default_layout_name())

    # 输入模拟/延迟参数从 app.yaml（system ← local）加载，设备端与 PC 端同源
    user_config = load_user_config()
    input_ctrl = _create_input(user_config.input_sim)
    input_ctrl.geometry_check = capture.validate_geometry
    bind_retry = getattr(input_ctrl, "bind_gesture_retry", None)
    if callable(bind_retry):
        bind_retry(user_config.android_recovery)

    engine = DeviceWorkflowEngineBuilder(
        capture=capture,
        ocr=ocr,
        input_ctrl=input_ctrl,
        layout=layout,
        input_sim=user_config.input_sim,
        delay_params=user_config.delay_params,
        android_apps=user_config.android_apps,
        android_device=_LocalShellDevice(),
        run_env="android",
        window_left=0,
        window_top=0,
        stop_check=stop_check,
        pause_event=pause_event,
    ).build()
    return engine


class _LocalShellDevice:
    """复用公共应用生命周期控制器，命令由本机 Shizuku 通道执行。"""

    def shell(
        self, *args: str, timeout: float = 15.0, retry_safe: bool = False,
    ) -> str:
        from . import shell
        if not shell.is_shizuku_alive() or not shell.has_permission():
            raise RuntimeError("此任务需要重启应用，请先启动并授权 Shizuku")
        output = shell.exec_text(*args)
        if "[stderr]" in output:
            raise RuntimeError(f"本机应用控制失败: {output.strip()}")
        return output


def run_workflow(
    wf_name: str,
    layout_name: str | None = None,
    initial_variables: dict | None = None,
) -> dict:
    """运行指定工作流

    Args:
        wf_name: 脚本 id、工作流文件名（如 "scan_equipped.wf"）或 rel/绝对路径。
            任务的位置不是契约，改目录后旧的 id 与旧路径都仍能落到同一份文件。
        layout_name: 布局名称，None 则用 session 活动布局/名册首个布局
        initial_variables: 初始变量

    Returns:
        collect 累积的结果字典
    """
    # 解析工作流路径（跨层：local 影子优先 → system；允许只给脚本 id）
    from ...workflows.discovery import resolve_workflow_reference

    wf_path = resolve_workflow_reference(wf_name)
    if wf_path is None:
        raise FileNotFoundError(f"工作流文件不存在: {wf_name}")

    engine = create_engine(layout_name)
    logger.info(f"开始执行工作流: {wf_path.name}")
    result = engine.execute(wf_path, initial_variables=initial_variables)
    logger.info(f"工作流执行完成，收集到 {len(result)} 项数据")
    return result
