"""短点击被系统取消后的原地重试。

是否重试、次数和间隔来自「配置管理 → 高级设置 → Android 连接设置」，任务启动时
冻在 ``AndroidRecoveryConfig`` 上。间隔填等待参数名时，从本次运行的
``delay_params`` 里取范围；填数字则按固定秒数等。冻结的参数里没有这个名字时，
固定等 1 秒，不再另抄一份 ``step_interval`` 的预置范围。

只重发裸 ``tap``（工作流里不带 hold 的 ``click``）。``click hold``、``drag hold``
走 long_press / hold_move，滑动和推杆同理：取消时手指或摇杆可能已经动过，
重发会再来一遍。回调超时、无障碍未连接也不重发。

``onCancelled`` 只说明这下手势没走完，不说明游戏没收到 ``ACTION_DOWN``。
按下即生效的确认、购买，重试可能再生效一次。这和 ``AgentClient.call``
「已发出的输入不自动重发」是两条路：那里防的是断线后不知道发没发出去；
这里是用户显式打开的、只针对短点击的补点。
"""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

from loguru import logger

from ..timing import precise_wait

#: 与设备端 ``AgentServer.gestureResult`` 的 error_code 一致。
GESTURE_CANCELLED_ERROR_CODE = "gesture_cancelled"
#: 设备端 Chaquopy 直接调用 ``A11yBridge.tap()`` 返回的失败原因子串，
#: 改 Kotlin 文案时这里要一起改。
GESTURE_CANCELLED_MARK = "手势被系统取消"
#: 冻结的等待参数里找不到所填名字时的固定等待，不是 step_interval 的预置范围。
_MISSING_INTERVAL_SECONDS = 1.0


def is_gesture_cancelled_code(error_code: str) -> bool:
    """PC Agent TCP 协议通过 error_code 判定手势是否被系统取消。"""
    return error_code == GESTURE_CANCELLED_ERROR_CODE


def is_gesture_cancelled_reason(message: str) -> bool:
    """设备端 A11yInput 通过 A11yBridge 返回文案判定手势是否被系统取消。"""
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
        logger.warning("打断重试间隔 {} 未定义，固定等待 {}s", name, _MISSING_INTERVAL_SECONDS)
        return _MISSING_INTERVAL_SECONDS
    lo, hi = param.range
    return random.uniform(lo, hi)


def wait_retry_gap(
    seconds: float,
    *,
    stop_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], None] | None = None,
) -> bool:
    """等一次重试间隔。用户已经要求停止时返回 False，调用方不再发这一下。

    不在这里抛工作流的停止信号。输入调用正常返回后，引擎在下一条语句边界
    看到停止标志再结束任务。
    """
    return precise_wait(
        seconds, stop_check=stop_check, pause_check=pause_check,
    )
