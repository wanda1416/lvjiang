"""短点击被系统取消后的原地重试。

是否重试、次数和间隔来自「配置管理 → 高级设置 → Android 连接设置」，任务启动时
冻在 ``AndroidRecoveryConfig`` 上。间隔填等待参数名时，从本次运行的
``delay_params`` 里取范围；填数字则按固定秒数等。没绑定时 ``step_interval``
用系统预置 1.0–1.2 秒。

只重试还没走完的短点击。长按、滑动、推杆和时间线被取消时，半截动作可能已经
进了游戏，不在这里重发。回调超时、无障碍未连接同样不重发。
"""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

from loguru import logger

from ..timing import precise_wait

#: 与设备端 ``AgentServer.gestureResult`` 的 error_code 一致。
GESTURE_CANCELLED_ERROR_CODE = "gesture_cancelled"
#: 旧版 App 只回这句中文原因，没有 error_code。两边都认。
GESTURE_CANCELLED_MARK = "手势被系统取消"
#: config/system/app.yaml delay_params.step_interval 的系统预置范围。
_STEP_INTERVAL_DEFAULT = (1.0, 1.2)


def is_gesture_cancelled(message: str, error_code: str = "") -> bool:
    """设备端把这次手势标成被系统取消。"""
    if error_code == GESTURE_CANCELLED_ERROR_CODE:
        return True
    return GESTURE_CANCELLED_MARK in (message or "")


def retry_budget(policy: Any) -> int:
    """第一次被取消之后还能再点几次。未开启时为 0。"""
    if policy is None or not getattr(policy, "gesture_cancel_retry", False):
        return 0
    try:
        return max(0, int(getattr(policy, "gesture_cancel_attempts", 0)))
    except (TypeError, ValueError):
        return 0


def normalize_retry_interval(text: str, delay_names: set[str] | None = None) -> str | None:
    """把输入收成等待参数名或秒数。空、越界、未知参数名返回 None。"""
    raw = text.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        if delay_names is not None and raw not in delay_names:
            return None
        if not raw.isidentifier():
            return None
        return raw
    if seconds < 0 or seconds > 30:
        return None
    return f"{seconds:g}"


def sample_retry_interval(interval: str, delay_params: dict[str, Any] | None) -> float:
    """按配置取一次重试等待：数字是固定秒数，参数名在其范围内随机。"""
    raw = (interval or "step_interval").strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        name = raw or "step_interval"
    params = delay_params or {}
    param = params.get(name)
    if param is None and name != "step_interval":
        logger.warning("打断重试间隔 {} 未定义，改用操作间隔", name)
        param = params.get("step_interval")
    if param is None:
        lo, hi = _STEP_INTERVAL_DEFAULT
    else:
        lo, hi = param.range
    return random.uniform(lo, hi)


def sample_step_interval(delay_params: dict[str, Any] | None) -> float:
    """在操作间隔的配置范围内取一次等待。"""
    return sample_retry_interval("step_interval", delay_params)


def wait_retry_gap(
    seconds: float,
    *,
    stop_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], None] | None = None,
) -> None:
    """等一次操作间隔。用户停止时按工作流停止信号处理，不当成点击失败。"""
    completed = precise_wait(
        seconds, stop_check=stop_check, pause_check=pause_check,
    )
    if not completed:
        from ...workflows.engine.signals import _BreakSignal
        raise _BreakSignal()
