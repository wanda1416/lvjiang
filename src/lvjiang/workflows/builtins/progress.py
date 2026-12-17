"""内置函数 - 单任务进度上报。"""
from __future__ import annotations

from ._registry import builtin_func

GROUP = "任务进度"


def _to_optional_int(value) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


@builtin_func(
    "progress",
    params={
        "current": "当前完成量（可为 null 表示仅报阶段）",
        "total": "总量（<=0 或 null 表示不定总量）",
        "stage": "当前阶段短文案（null 保持原阶段）",
        "detail": "可选次级说明（null 清空）",
        "unit": "量纲短词（如 轮 / 方案 / 张；null 保持原量纲）",
    },
)
def _progress(
    _engine=None,
    current=None,
    total=None,
    stage=None,
    detail=None,
    unit=None,
) -> str:
    """上报单工作流主进度（需在文件头声明 ``#% provides: [progress]``）。"""
    if _engine is None or not hasattr(_engine, "report_progress"):
        return ""
    _engine.report_progress(
        current=_to_optional_int(current),
        total=_to_optional_int(total),
        stage=None if stage is None else str(stage),
        detail="" if detail is None else str(detail),
        unit="" if unit is None else str(unit),
    )
    return ""


@builtin_func(
    "progress_step",
    params={
        "delta": "本次增量，默认 1",
        "stage": "可选阶段更新（空串保持原阶段）",
        "detail": "可选次级说明更新（null 保持原说明）",
    },
)
def _progress_step(
    _engine=None,
    delta=1,
    stage: str = "",
    detail=None,
) -> str:
    """在已设定的总量基础上推进当前进度。"""
    if _engine is None or not hasattr(_engine, "step_progress"):
        return ""
    step = _to_optional_int(delta)
    _engine.step_progress(
        delta=1 if step is None else step,
        stage="" if stage is None else str(stage),
        detail=None if detail is None else str(detail),
    )
    return ""


@builtin_func(
    "progress_stage",
    params={
        "stage": "当前阶段短文案",
        "detail": "可选次级说明（null 保持原说明）",
    },
)
def _progress_stage(
    _engine=None,
    stage: str = "",
    detail=None,
) -> str:
    """仅更新当前阶段与次级说明，保留现有 current/total 不变。"""
    if _engine is None or not hasattr(_engine, "update_progress_stage"):
        return ""
    _engine.update_progress_stage(
        "" if stage is None else str(stage),
        detail=None if detail is None else str(detail),
    )
    return ""


@builtin_func(
    "progress_detail",
    params={
        "detail": "次级说明文案",
    },
)
def _progress_detail(_engine=None, detail: str = "") -> str:
    """仅更新次级说明文案（适合子过程补充当前动作）。"""
    if _engine is None or not hasattr(_engine, "update_progress_detail"):
        return ""
    _engine.update_progress_detail("" if detail is None else str(detail))
    return ""


@builtin_func("progress_reset")
def _progress_reset(_engine=None) -> str:
    """清空当前进度（用于脚本内部进入全新大阶段）。"""
    if _engine is None or not hasattr(_engine, "reset_progress"):
        return ""
    _engine.reset_progress()
    return ""
