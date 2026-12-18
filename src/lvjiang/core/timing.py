"""Shared high-precision timing primitives.

Input backends and workflow execution both use this module so user-visible
durations do not drift merely because an action crosses abstraction layers.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Protocol


class RuntimeClock(Protocol):
    """Explicit runtime clock, e.g. a bounded offline device; never global patching."""
    def monotonic(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


class ActiveClock:
    """扣除暂停时长的单调活动时钟（纯 Python、线程安全）。

    仅用于单任务进度展示、历史耗时估算与任务历史实际运行耗时统计；
    不改动 RPA 墙钟契约（``clock()``、动作/轮询超时与 ``duration_ms``）。
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._paused_total: float = 0.0
        self._pause_started: float | None = None
        self._active_sources: set[object] = set()

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return bool(self._active_sources)

    def begin_pause(self, source: object, *, now: float | None = None) -> None:
        """进入暂停（按 source 去重，同源重复调用幂等）。"""
        t = self._clock() if now is None else float(now)
        with self._lock:
            if source in self._active_sources:
                return
            was_empty = not self._active_sources
            self._active_sources.add(source)
            if was_empty:
                self._pause_started = t

    def end_pause(self, source: object, *, now: float | None = None) -> None:
        """退出暂停（仅移除对应 source；最后一个来源退出时累计暂停时长）。"""
        t = self._clock() if now is None else float(now)
        with self._lock:
            if source not in self._active_sources:
                return
            self._active_sources.remove(source)
            if not self._active_sources and self._pause_started is not None:
                self._paused_total += max(0.0, t - self._pause_started)
                self._pause_started = None

    @contextmanager
    def paused(self, source: object | None = None) -> Iterator[None]:
        """在上下文期间将当前实例标记为暂停并扣除耗时。"""
        token = object() if source is None else source
        self.begin_pause(token)
        try:
            yield
        finally:
            self.end_pause(token)

    def paused_seconds(self, now: float | None = None) -> float:
        """截至 ``now`` 累计的暂停总秒数。"""
        t = self._clock() if now is None else float(now)
        with self._lock:
            active_pause = (
                max(0.0, t - self._pause_started)
                if self._pause_started is not None
                else 0.0
            )
            return self._paused_total + active_pause

    def active_time(self, now: float | None = None) -> float:
        """返回扣除暂停后的单调活动时间戳（暂停期间冻结不变）。"""
        t = self._clock() if now is None else float(now)
        return t - self.paused_seconds(t)

    def reset(self) -> None:
        """清空累计暂停状态。"""
        with self._lock:
            self._paused_total = 0.0
            self._pause_started = None
            self._active_sources.clear()


NS_PER_SECOND = 1_000_000_000
_COARSE_THRESHOLD_NS = 10_000_000
_DEFAULT_SPIN_TAIL_NS = 2_000_000
_COARSE_SLICE_SECONDS = 0.005
_FINE_SLICE_SECONDS = 0.001


def precise_wait_until(
    deadline_ns: int,
    *,
    stop_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], None] | None = None,
    spin_tail_ns: int = _DEFAULT_SPIN_TAIL_NS,
    _clock_ns: Callable[[], int] = time.perf_counter_ns,
    _sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Wait until an absolute monotonic deadline.

    Returns ``False`` if ``stop_check`` requests cancellation.  ``spin_tail_ns``
    may be set to zero for dense timelines such as smooth mouse movement; this
    avoids paying a busy-spin tail at every intermediate sample.
    """
    spin_tail_ns = max(0, int(spin_tail_ns))
    while True:
        if pause_check is not None:
            pause_check()
        if stop_check is not None and stop_check():
            return False

        remaining_ns = int(deadline_ns) - _clock_ns()
        if remaining_ns <= 0:
            return True

        if remaining_ns > _COARSE_THRESHOLD_NS:
            _sleep(_COARSE_SLICE_SECONDS)
        elif remaining_ns > spin_tail_ns:
            # Leave the optional precision tail unslept.  With no spin tail,
            # sleep no longer than the actual remaining duration.
            available_ns = remaining_ns - spin_tail_ns
            _sleep(min(_FINE_SLICE_SECONDS, available_ns / NS_PER_SECOND))
        # Otherwise intentionally spin for the final precision tail.


def precise_wait(
    seconds: float,
    *,
    stop_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], None] | None = None,
    spin_tail_ns: int = _DEFAULT_SPIN_TAIL_NS,
    _clock_ns: Callable[[], int] = time.perf_counter_ns,
    _sleep: Callable[[float], None] = time.sleep,
    clock: RuntimeClock | None = None,
) -> bool:
    """Wait at least ``seconds`` using a monotonic absolute deadline."""
    if clock is not None:
        if pause_check is not None:
            pause_check()
        if stop_check is not None and stop_check():
            return False
        clock.sleep(max(0.0, float(seconds)))
        return stop_check is None or not stop_check()
    duration_ns = max(0, int(float(seconds) * NS_PER_SECOND))
    deadline_ns = _clock_ns() + duration_ns
    return precise_wait_until(
        deadline_ns,
        stop_check=stop_check,
        pause_check=pause_check,
        spin_tail_ns=spin_tail_ns,
        _clock_ns=_clock_ns,
        _sleep=_sleep,
    )
