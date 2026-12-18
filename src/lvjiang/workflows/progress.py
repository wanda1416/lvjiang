"""单工作流任务内进度模型与统一派生视图（纯 Python，无 Qt 依赖）。"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Literal

from ..core.history.daily import DurationEstimate

ProgressMode = Literal["explicit", "historical", "none"]


@dataclass(frozen=True)
class TaskProgress:
    """引擎内部上报的单任务进度快照。"""

    current: int | None = None
    total: int | None = None
    unit: str = ""
    stage: str = ""
    detail: str = ""
    lifecycle_stage: str = ""  # "" | "prepare" | "task" | "finish"
    anchor_monotonic: float | None = None
    updated_monotonic: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "current": self.current,
            "total": self.total,
            "unit": self.unit,
            "stage": self.stage,
            "detail": self.detail,
            "lifecycle_stage": self.lifecycle_stage,
        }


@dataclass(frozen=True)
class ProgressView:
    """供桌面、批量、插件与 Android 悬浮窗共用的派生进度视图（基于活动时间坐标系）。"""

    mode: ProgressMode
    lifecycle_stage: str = ""
    current: int | None = None
    total: int | None = None
    unit: str = ""
    stage: str = ""
    detail: str = ""
    estimated_ms: int | None = None
    sample_count: int = 0
    ratio: float | None = None
    elapsed_ms: int = 0
    eta_ms: int | None = None
    overtime_ms: int = 0
    paused: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "lifecycle_stage": self.lifecycle_stage,
            "current": self.current,
            "total": self.total,
            "unit": self.unit,
            "stage": self.stage,
            "detail": self.detail,
            "estimated_ms": self.estimated_ms,
            "sample_count": self.sample_count,
            "ratio": self.ratio,
            "elapsed_ms": self.elapsed_ms,
            "eta_ms": self.eta_ms,
            "overtime_ms": self.overtime_ms,
            "paused": self.paused,
        }


def format_duration_ms(ms: int | None) -> str:
    """将毫秒格式化为紧凑时长文案（如 ``00:32`` / ``02:34`` / ``1:05:12``）。"""
    if ms is None:
        return ""
    total_sec = max(0, int(round(ms / 1000.0)))
    hours, rem = divmod(total_sec, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def build_progress_view(
    *,
    provides_progress: bool,
    started_monotonic: float,
    now_monotonic: float | None = None,
    progress: TaskProgress | None = None,
    estimate: DurationEstimate | None = None,
    paused: bool = False,
) -> ProgressView:
    """按「层 1 显式进度 / 层 2 历史推算 / 层 0 无推算」生成统一展示视图。

    ``started_monotonic``、``now_monotonic`` 与 ``progress`` 内的时间戳均应处于
    同一单调活动时间坐标系（已扣除暂停时长）。
    """
    now = time.monotonic() if now_monotonic is None else float(now_monotonic)
    elapsed_ms = max(0, int((now - started_monotonic) * 1000))
    lifecycle_stage = progress.lifecycle_stage if progress is not None else ""

    if lifecycle_stage in {"prepare", "finish"}:
        default_stage = "准备账号中" if lifecycle_stage == "prepare" else "收尾中"
        stage = (progress.stage if progress is not None else "") or default_stage
        detail = progress.detail if progress is not None else ""
        return ProgressView(
            mode="none",
            lifecycle_stage=lifecycle_stage,
            stage=stage,
            detail=detail,
            elapsed_ms=elapsed_ms,
            paused=paused,
        )

    if provides_progress:
        if progress is not None and progress.total is not None and progress.total > 0:
            current = max(0, int(progress.current or 0))
            total = int(progress.total)
            ratio = min(1.0, current / total)
            eta_ms: int | None = None
            if current >= total:
                eta_ms = 0
            elif current > 0:
                anchor = (
                    progress.anchor_monotonic
                    if progress.anchor_monotonic is not None
                    else started_monotonic
                )
                ref_now = progress.updated_monotonic or now
                elapsed_for_rate = max(0.0, ref_now - anchor)
                if elapsed_for_rate > 0:
                    raw_remaining = (elapsed_for_rate / current) * (total - current)
                    drift = max(0.0, now - ref_now)
                    eta_ms = max(0, int(round((raw_remaining - drift) * 1000)))
            return ProgressView(
                mode="explicit",
                lifecycle_stage=lifecycle_stage,
                current=current,
                total=total,
                unit=progress.unit,
                stage=progress.stage,
                detail=progress.detail,
                ratio=ratio,
                elapsed_ms=elapsed_ms,
                eta_ms=eta_ms,
                paused=paused,
            )
        return ProgressView(
            mode="none",
            lifecycle_stage=lifecycle_stage,
            current=progress.current if progress is not None else None,
            total=None,
            unit=progress.unit if progress is not None else "",
            stage=progress.stage if progress is not None else "",
            detail=progress.detail if progress is not None else "",
            elapsed_ms=elapsed_ms,
            paused=paused,
        )

    stage = progress.stage if progress is not None else ""
    detail = progress.detail if progress is not None else ""
    if estimate is not None and estimate.estimated_ms > 0:
        est_ms = int(estimate.estimated_ms)
        ratio = min(0.95, elapsed_ms / est_ms)
        if elapsed_ms < est_ms:
            eta_ms = est_ms - elapsed_ms
            overtime_ms = 0
        else:
            eta_ms = None
            overtime_ms = elapsed_ms - est_ms
        return ProgressView(
            mode="historical",
            lifecycle_stage=lifecycle_stage,
            stage=stage,
            detail=detail,
            estimated_ms=est_ms,
            sample_count=estimate.sample_count,
            ratio=ratio,
            elapsed_ms=elapsed_ms,
            eta_ms=eta_ms,
            overtime_ms=overtime_ms,
            paused=paused,
        )

    return ProgressView(
        mode="none",
        lifecycle_stage=lifecycle_stage,
        stage=stage,
        detail=detail,
        elapsed_ms=elapsed_ms,
        paused=paused,
    )
