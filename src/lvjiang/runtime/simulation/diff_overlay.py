"""动作失配失败时的可视化 Diff 标注图生成（P1.2）。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np


def _box_distance(box: list[float], xy: tuple[float, float]) -> tuple[float, float, float]:
    """计算点 xy 到矩形 box=[x1,y1,x2,y2] 的偏移 (dx, dy, euclidean_dist)。"""
    x, y = float(xy[0]), float(xy[1])
    x1, y1, x2, y2 = (float(v) for v in box)
    dx = 0.0 if x1 <= x <= x2 else (x - x1 if x < x1 else x - x2)
    dy = 0.0 if y1 <= y <= y2 else (y - y1 if y < y1 else y - y2)
    return dx, dy, math.hypot(dx, dy)


def render_mismatch_diff(
    frame_path: Path,
    destination: Path,
    *,
    case_name: str,
    state_id: str,
    workflow_name: str,
    line: int,
    mismatch: dict[str, Any],
) -> Path | None:
    """在当前状态原图上叠加期望 box / 容差框 / 实际落点与顶部诊断信息条。"""
    if not frame_path.is_file():
        return None
    image = cv2.imdecode(
        np.frombuffer(frame_path.read_bytes(), np.uint8), cv2.IMREAD_COLOR
    )
    if image is None:
        return None

    h, w = image.shape[:2]
    action = str(mismatch.get("action", ""))
    args = mismatch.get("args") or {}
    candidates = mismatch.get("candidates") or []

    actual_xy = args.get("xy") or args.get("from_xy")
    actual_to = args.get("to_xy")

    best_dist_text = "n/a"
    min_dist = float("inf")

    for cand in candidates:
        tol = float(cand.get("tolerance") or 0.0)
        pad_x = int(round(tol * w))
        pad_y = int(round(tol * h))
        for field in ("box", "from_box", "to_box"):
            box = cand.get(field)
            if not isinstance(box, list) or len(box) != 4:
                continue
            x1, y1, x2, y2 = (int(round(v)) for v in box)
            # 期望严格框：绿色
            cv2.rectangle(image, (x1, y1), (x2, y2), (0, 220, 0), 2)
            # 若存在比例容差：黄色外框
            if tol > 0:
                tx1, ty1 = max(0, x1 - pad_x), max(0, y1 - pad_y)
                tx2, ty2 = min(w - 1, x2 + pad_x), min(h - 1, y2 + pad_y)
                cv2.rectangle(image, (tx1, ty1), (tx2, ty2), (0, 220, 255), 1)
            ref_xy = actual_to if field == "to_box" else actual_xy
            if ref_xy is not None:
                dx, dy, dist = _box_distance(box, ref_xy)
                if dist < min_dist:
                    min_dist = dist
                    best_dist_text = f"dx={dx:+.1f},dy={dy:+.1f} ({dist:.1f}px)"

    # 实际落点：红色十字 + 圆圈（拖拽补红色箭头）
    if actual_xy is not None:
        ax, ay = int(round(actual_xy[0])), int(round(actual_xy[1]))
        cv2.circle(image, (ax, ay), 8, (0, 0, 255), 2)
        cv2.line(image, (ax - 12, ay), (ax + 12, ay), (0, 0, 255), 2)
        cv2.line(image, (ax, ay - 12), (ax, ay + 12), (0, 0, 255), 2)
        if actual_to is not None:
            tx, ty = int(round(actual_to[0])), int(round(actual_to[1]))
            cv2.arrowedLine(image, (ax, ay), (tx, ty), (0, 0, 255), 2, tipLength=0.15)

    # 顶部诊断信息条（ASCII 确保 OpenCV putText 无乱码）
    banner_h = 44
    canvas = np.zeros((h + banner_h, w, 3), dtype=np.uint8)
    canvas[:banner_h, :] = (28, 28, 32)
    canvas[banner_h:, :] = image
    line1 = f"case={case_name} | state={state_id} | wf={workflow_name}:{line}"
    line2 = f"action={action} | actual={actual_xy} | offset={best_dist_text}"
    cv2.putText(
        canvas, line1[:120], (8, 17), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (230, 230, 230), 1, cv2.LINE_AA
    )
    cv2.putText(
        canvas, line2[:120], (8, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (120, 210, 255), 1, cv2.LINE_AA
    )

    ok, encoded = cv2.imencode(".png", canvas)
    if not ok:
        return None
    destination.write_bytes(encoded.tobytes())
    return destination
