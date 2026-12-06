"""基础指令 Mixin：click / drag / press / wait

报错还是跳过，按失败原因分：
- 脚本 / 布局配错（变量未定义、panel 不在布局里、距离参数非数值、
  未知目标类型）→ 抛错中断，否则后续步骤会在错误的页面上继续乱点
- 运行时状态（panel 尚未对齐、索引越界）→ 记日志后跳过，越界本身
  就是脚本遍历网格时的终止条件
"""

from __future__ import annotations

import math
import random
from dataclasses import replace
from typing import TYPE_CHECKING, cast

from loguru import logger

if TYPE_CHECKING:
    from .key_state import KeyStateRegistry

from ...core.input.key_names import normalize_pressable
from ...core.layout.coord_types import CircleCoordRef, CoordRef, RectCoordRef
from ...core.layout.models import CanvasConfig
from ...core.layout.models import Point as _LayoutPoint
from ...core.timing import precise_wait
from ...i18n import tr
from ..grammar import (
    Click,
    CoordPoint,
    Drag,
    EntityRef,
    Literal,
    Move,
    PanelGridDrag,
    PanelRef,
    Paste,
    Place,
    Press,
    Scroll,
    SubsceneEntityRef,
    VarRef,
    Wait,
    WaitStable,
)
from ..grammar.ast_nodes import PressMode, TupleLiteral
from ..runtime_layout import require_enabled, resolve_subscene_entity
from ._host import _EngineMixinBase
from .signals import WorkflowUserError

# FoundRegion 延迟导入，避免循环依赖
_FoundRegion = None

def _get_found_region_cls():
    global _FoundRegion
    if _FoundRegion is None:
        from ...core.layout.models import FoundRegion
        _FoundRegion = FoundRegion
    return _FoundRegion


#: 坐标对拖拽没有自带半径，抖动半径沿用布局 Point 的默认 r_ratio
_COORD_DRAG_JITTER_RATIO: float = _LayoutPoint(key="", cx_ratio=0.0, cy_ratio=0.0).r_ratio

class _ActionsMixin(_EngineMixinBase):
    """基础指令执行：_exec_click / _exec_move / _exec_drag / _exec_press / _exec_wait

    状态属性与跨 Mixin 方法由 WorkflowEngine 组合后提供。
    """

    _key_registry: "KeyStateRegistry | None"

    def _subscene_target_to_screen(
        self, target: SubsceneEntityRef,
    ) -> tuple[int, int, str]:
        """把三段引用解析到父画布屏幕坐标，供 click/move/scroll 共用。"""
        scene = str(self._resolve(target.scene))
        reference = str(self._resolve(target.reference))
        entity = str(self._resolve(target.entity))
        item = resolve_subscene_entity(
            self._layout, scene, reference, entity)
        from ...core.layout.models import Point, Region
        workflow = self._ensure_workflow()
        if isinstance(item, Region):
            x, y = workflow._region_to_screen(item, jitter=True)
        elif isinstance(item, Point):
            x, y = workflow._point_to_screen(item)
        else:
            x, y = workflow._ratio_to_screen(
                item.x_ratio + item.w_ratio / 2,
                item.y_ratio + item.h_ratio / 2)
        return x, y, f"{scene}/{reference}/{entity}"

    def _exec_click(self, node: Click):
        """click scene.coord / scene.panel[row][col] — scene 和 coord 都可以是常量或变量。
        若 target 为 CoordPoint，则按画布归一化坐标反算后点击。
        若 target 为 PanelRef，则查 panel 校准缓存获取格子中心坐标。
        """
        # button：鼠标键，默认 left；suppress_defaults：显式 wait_clause 时抑制默认 before/after 延迟
        hold = (
            self._resolve_hold_duration(node.hold, "click")
            if getattr(node, "hold", None) is not None else None
        )
        kw = {"button": getattr(node, "button", "left")}
        if hold is not None:
            kw["hold"] = hold
        if getattr(node, 'suppress_defaults', False):
            kw["pre_delay"] = (0, 0)
            kw["post_delay"] = (0, 0)
        if isinstance(node.target, CoordPoint):
            x, y = self._coord_ratio_to_screen(node.target.rx, node.target.ry)
            self._send_click(x, y, f"coord({node.target.rx},{node.target.ry})", **kw)
            return
        if isinstance(node.target, PanelRef):
            ref = node.target
            scene = self._resolve(ref.scene) if isinstance(ref.scene, VarRef) else ref.scene
            panel = self._resolve(ref.panel) if isinstance(ref.panel, VarRef) else ref.panel
            row = self._resolve(ref.row) if isinstance(ref.row, VarRef) else ref.row
            col = self._resolve(ref.col) if isinstance(ref.col, VarRef) else ref.col
            self.click_panel(str(scene), str(panel), row, col, **kw)
            return
        if isinstance(node.target, SubsceneEntityRef):
            x, y, label = self._subscene_target_to_screen(node.target)
            self._send_click(
                x, y, label, **kw)
            return
        if isinstance(node.target, EntityRef):
            # 解析 scene（可能是 str 或 VarRef）
            if isinstance(node.target.scene, VarRef):
                scene = self.variables.get(node.target.scene.name)
                if scene is None:
                    raise WorkflowUserError(
                        f"变量 ${node.target.scene.name} 未定义，无法点击"
                    )
            else:
                scene = node.target.scene

            # 解析 entity（可能是 str 或 VarRef）
            entity = node.target.entity
            if isinstance(entity, VarRef):
                region_val = self.variables.get(entity.name)
                if region_val is None:
                    raise WorkflowUserError(f"变量 ${entity.name} 未定义，无法点击")
                # 检查是否为 find 指令产出的 FoundRegion
                FoundRegionCls = _get_found_region_cls()
                if isinstance(region_val, FoundRegionCls):
                    x, y = self._found_region_to_screen(region_val)
                    self._send_click(x, y, f"find({region_val.text!r})", **kw)
                    return
                # 尝试从 coord_meta 查找该 key 对应的 Region
                region_obj = self._find_region_in_coord_meta(region_val)
                if region_obj is not None:
                    x, y = self._ensure_workflow()._region_to_screen(region_obj, jitter=True)
                    self._send_click(x, y, f"{scene}/{region_val}", **kw)
                    return
                # 回退：作为 entity key 名查场景配置
                self._ensure_workflow().click_any(str(scene), str(region_val), **kw)
            else:
                self._ensure_workflow().click_any(str(scene), str(entity), **kw)
        elif isinstance(node.target, VarRef):
            # 裸变量引用：可能是 CoordRef、find 产出的 FoundRegion
            region_val = self.variables.get(node.target.name)
            if region_val is None:
                raise WorkflowUserError(
                    f"变量 ${node.target.name} 未定义，无法点击"
                )
            # CoordRef 变量：直接点击中心（+ 抖动）
            if isinstance(region_val, CoordRef):
                x, y = self._coord_ref_to_screen(region_val, jitter=True)
                self._send_click(x, y, f"coord_ref({region_val.cx:.3f},{region_val.cy:.3f})", **kw)
                return
            FoundRegionCls = _get_found_region_cls()
            if isinstance(region_val, FoundRegionCls):
                x, y = self._found_region_to_screen(region_val)
                self._send_click(x, y, f"find({region_val.text!r})", **kw)
                return
            raise WorkflowUserError(
                f"click ${node.target.name}: 变量值不是可点击类型 "
                f"(类型: {type(region_val).__name__})，"
                f"仅支持 CoordRef / find 产出的 FoundRegion"
            )
        else:
            raise WorkflowUserError(f"click: 未知目标类型 {type(node.target).__name__}")

    def _exec_place(self, node: Place):
        """place (rx, ry) — 直接设置鼠标位置，不产生移动过程。"""
        if not isinstance(node.target, CoordPoint):
            raise WorkflowUserError("place: 仅支持画布归一化坐标")
        x, y = self._coord_ratio_to_screen(node.target.rx, node.target.ry)
        self._input.place_screen(
            x, y, f"coord({node.target.rx},{node.target.ry})")

    def _move_duration(self, node: Move) -> float | None:
        duration = node.duration
        if isinstance(duration, VarRef):
            if duration.name not in self.variables:
                raise WorkflowUserError(
                    f"move: 时长变量 ${duration.name} 未定义")
            duration = self.variables[duration.name]
        return cast("float | None", self._resolve_duration(duration)) if duration is not None else None

    def _exec_move(self, node: Move):
        """move to/by — 执行绝对目标或画布比例相对位移。"""
        duration = self._move_duration(node)
        if node.mode == "by":
            if not isinstance(node.target, CoordPoint):
                raise WorkflowUserError("move by: 位移量必须是画布比例坐标")
            w, h = self._capture.get_capture_size()
            canvas = self._layout.get_canvas()
            delta_x = round(node.target.rx * canvas.w_ratio * w)
            delta_y = round(node.target.ry * canvas.h_ratio * h)
            self._input.move_relative(
                delta_x,
                delta_y,
                f"canvas_delta({node.target.rx},{node.target.ry})",
                duration=duration,
            )
            return
        if node.mode != "to":
            raise WorkflowUserError(f"move: 未知移动模式 {node.mode}")
        if isinstance(node.target, CoordPoint):
            x, y = self._coord_ratio_to_screen(node.target.rx, node.target.ry)
            self._send_move(
                x, y, f"coord({node.target.rx},{node.target.ry})",
                duration=duration)
            return
        if isinstance(node.target, PanelRef):
            px, py = self._panel_ref_to_screen(node.target)
            if px is not None and py is not None:
                self._send_move(
                    px, py,
                    f"panel({node.target.scene}.{node.target.panel}[{node.target.row}][{node.target.col}])",
                    duration=duration)
            return
        if isinstance(node.target, SubsceneEntityRef):
            x, y, label = self._subscene_target_to_screen(node.target)
            self._send_move(x, y, label, duration=duration)
            return
        if isinstance(node.target, EntityRef):
            # 解析 scene
            if isinstance(node.target.scene, VarRef):
                scene = self.variables.get(node.target.scene.name)
                if scene is None:
                    raise WorkflowUserError(
                        f"变量 ${node.target.scene.name} 未定义，无法移动"
                    )
            else:
                scene = node.target.scene

            # 解析 entity
            entity = node.target.entity
            if isinstance(entity, VarRef):
                region_val = self.variables.get(entity.name)
                if region_val is None:
                    raise WorkflowUserError(f"变量 ${entity.name} 未定义，无法移动")
                FoundRegionCls = _get_found_region_cls()
                if isinstance(region_val, FoundRegionCls):
                    x, y = self._found_region_to_screen(region_val)
                    self._send_move(
                        x, y, f"find({region_val.text!r})", duration=duration)
                    return
                region_obj = self._find_region_in_coord_meta(region_val)
                if region_obj is not None:
                    x, y = self._ensure_workflow()._region_to_screen(region_obj, jitter=True)
                    self._send_move(
                        x, y, f"{scene}/{region_val}", duration=duration)
                    return
                self._ensure_workflow().move_any(
                    str(scene), str(region_val), duration=duration)
            else:
                self._ensure_workflow().move_any(
                    str(scene), str(entity), duration=duration)
        elif isinstance(node.target, VarRef):
            region_val = self.variables.get(node.target.name)
            if region_val is None:
                raise WorkflowUserError(
                    f"变量 ${node.target.name} 未定义，无法移动"
                )
            if isinstance(region_val, CoordRef):
                x, y = self._coord_ref_to_screen(region_val, jitter=True)
                self._send_move(
                    x, y,
                    f"coord_ref({region_val.cx:.3f},{region_val.cy:.3f})",
                    duration=duration)
                return
            FoundRegionCls = _get_found_region_cls()
            if isinstance(region_val, FoundRegionCls):
                x, y = self._found_region_to_screen(region_val)
                self._send_move(
                    x, y, f"find({region_val.text!r})", duration=duration)
                return
            raise WorkflowUserError(
                f"move ${node.target.name}: 变量值不是可移动目标类型 "
                f"(类型: {type(region_val).__name__})，"
                f"仅支持 CoordRef / find 产出的 FoundRegion"
            )
        else:
            raise WorkflowUserError(f"move: 未知目标类型 {type(node.target).__name__}")

    def _exec_scroll(self, node: Scroll):
        """scroll [目标] up|down [数量] — 鼠标滚轮滚动

        如果指定了目标，先移动光标到目标位置再滚动（与 move 配套）。
        如果未指定目标，在当前光标位置滚动（取画布中心作为默认坐标）。
        """
        # 解析 amount（支持 int 或 VarRef）
        amount = node.amount
        if isinstance(amount, VarRef):
            amount = self.variables.get(amount.name, 1)
        try:
            amount = int(amount)
        except (TypeError, ValueError):
            raise WorkflowUserError(f"scroll: 无效滚动数量: {node.amount}") from None

        direction = node.direction  # "up" | "down"

        # 解析 interval（可选，float 秒数或 None）；None 时后端用默认随机间隔。
        # 非法值（非数值 / 负数）不中断工作流：记 error 后回退成 None 走默认随机间隔，
        # 因为间隔只影响节奏、不影响滚动是否发生，为它中止整条批量任务不划算。
        interval = node.interval
        if interval is not None:
            try:
                interval = float(interval)
            except (TypeError, ValueError):
                logger.error(f"scroll: 无效滚动间隔 {node.interval!r}，按后端默认随机间隔执行")
                interval = None
            else:
                if interval < 0:
                    logger.error(f"scroll: 滚动间隔不能为负 ({interval})，按后端默认随机间隔执行")
                    interval = None

        if node.target is None:
            # 无目标：在画布中心滚动（作为默认位置）
            w, h = self._capture.get_capture_size()
            x, y = w // 2, h // 2
            self._input.scroll_screen(x, y, direction, amount, "canvas_center", interval=interval)
            return

        # 有目标：解析目标坐标（与 _exec_move 完全平行）
        if isinstance(node.target, CoordPoint):
            x, y = self._coord_ratio_to_screen(node.target.rx, node.target.ry)
            self._input.scroll_screen(x, y, direction, amount, f"coord({node.target.rx},{node.target.ry})", interval=interval)
            return
        if isinstance(node.target, PanelRef):
            px, py = self._panel_ref_to_screen(node.target)
            if px is not None and py is not None:
                self._input.scroll_screen(
                    px, py, direction, amount,
                    f"panel({node.target.scene}.{node.target.panel}[{node.target.row}][{node.target.col}])",
                    interval=interval,
                )
            return
        if isinstance(node.target, SubsceneEntityRef):
            x, y, label = self._subscene_target_to_screen(node.target)
            self._input.scroll_screen(x, y, direction, amount, label, interval=interval)
            return
        if isinstance(node.target, EntityRef):
            if isinstance(node.target.scene, VarRef):
                scene = self.variables.get(node.target.scene.name)
                if scene is None:
                    raise WorkflowUserError(
                        f"变量 ${node.target.scene.name} 未定义，无法滚动"
                    )
            else:
                scene = node.target.scene

            entity = node.target.entity
            if isinstance(entity, VarRef):
                region_val = self.variables.get(entity.name)
                if region_val is None:
                    raise WorkflowUserError(f"变量 ${entity.name} 未定义，无法滚动")
                FoundRegionCls = _get_found_region_cls()
                if isinstance(region_val, FoundRegionCls):
                    x, y = self._found_region_to_screen(region_val)
                    self._input.scroll_screen(x, y, direction, amount, f"find({region_val.text!r})", interval=interval)
                    return
                region_obj = self._find_region_in_coord_meta(region_val)
                if region_obj is not None:
                    x, y = self._ensure_workflow()._region_to_screen(region_obj, jitter=True)
                    self._input.scroll_screen(x, y, direction, amount, f"{scene}/{region_val}", interval=interval)
                    return
                # 回退：move_any 逻辑复制（获取坐标后移动 + 滚动）
                self._resolve_and_scroll_at_entity(str(scene), str(region_val), direction, amount, interval)
                return
            else:
                if entity is None:
                    raise WorkflowUserError("scroll: entity 未指定")
                self._resolve_and_scroll_at_entity(str(scene), entity, direction, amount, interval)
                return
        elif isinstance(node.target, VarRef):
            region_val = self.variables.get(node.target.name)
            if region_val is None:
                raise WorkflowUserError(
                    f"变量 ${node.target.name} 未定义，无法滚动"
                )
            if isinstance(region_val, CoordRef):
                x, y = self._coord_ref_to_screen(region_val, jitter=True)
                self._input.scroll_screen(x, y, direction, amount, f"coord_ref({region_val.cx:.3f},{region_val.cy:.3f})", interval=interval)
                return
            FoundRegionCls = _get_found_region_cls()
            if isinstance(region_val, FoundRegionCls):
                x, y = self._found_region_to_screen(region_val)
                self._input.scroll_screen(x, y, direction, amount, f"find({region_val.text!r})", interval=interval)
                return
            raise WorkflowUserError(
                f"scroll ${node.target.name}: 变量值不是可滚动目标类型 "
                f"(类型: {type(region_val).__name__})，"
                f"仅支持 CoordRef / find 产出的 FoundRegion"
            )
        else:
            raise WorkflowUserError(f"scroll: 未知目标类型 {type(node.target).__name__}")

    def _resolve_and_scroll_at_entity(
        self, scene_key: str, key: str, direction: str, amount: int,
        interval: float | None = None,
    ):
        """按公共工作流原语执行，DSL 与 Python 工作流保持同一语义。"""
        try:
            self._ensure_workflow().scroll_any(
                scene_key, key, direction, amount, interval)
        except ValueError as exc:
            raise WorkflowUserError(f"scroll: {exc}") from exc

    def _exec_drag(self, node: Drag):
        """drag scene.arrow / scene.panel[row][col] / scene.point1 scene.point2 — 多种拖拽模式。
        若为坐标模式（from_point/to_point），则两端点按画布归一化坐标反算。
        若为点对模式（from_scene_ref/to_scene_ref），则查找两个命名点的屏幕坐标。
        若为 panel 模式，则查校准缓存获取格子中心坐标。
        """
        if node.hold is not None:
            node = replace(node, hold=self._resolve_hold_duration(node.hold, "drag"))
        kw = {}
        if getattr(node, 'suppress_defaults', False):
            kw["pre_delay"] = (0, 0)
            kw["post_delay"] = (0, 0)
        if isinstance(node.from_point, CoordPoint) and isinstance(node.to_point, CoordPoint):
            self._drag_coord_pair(node, kw)
            return
        if node.from_scene_ref is not None and node.to_scene_ref is not None:
            self._drag_scene_ref_pair(node, kw)
            return
        if isinstance(node.scene, PanelGridDrag):
            self._drag_panel_grid(node, kw)
            return
        if isinstance(node.scene, PanelRef):
            self._drag_panel_ref(node, kw)
            return
        if isinstance(node.scene, EntityRef):
            self._drag_entity(node, kw)
            return
        raise WorkflowUserError(f"drag: 未知目标类型 {type(node.scene).__name__}")

    def drag_grid(
        self, scene_key: str, panel_key: str, direction: str, *,
        distance: float = 1.0, hold: float | None = None,
        duration: float | tuple[float, float] | None = None,
        row=None, col=None,
        **kw,
    ) -> None:
        """WorkflowEngine 的 panel/region grid 拖拽原语。

        ``row`` / ``col`` 都为 None 时起点取 panel/region 中心；给了 1-based
        行号取该行中心、列号取该列中心（仅 panel 支持——region 没有网格）。
        只会给其中一个：方向与维度是否相配在解析期已校验。
        """
        panel_obj = self._find_panel_in_layout(scene_key, panel_key)
        if panel_obj is None:
            regions = self._layout.get_scene_regions(scene_key)
            area = next((r for r in regions if r.key == panel_key), None)
            if area is None:
                raise WorkflowUserError(
                    f"drag grid: 布局中未定义 panel/region "
                    f"{scene_key}.{panel_key}")
            require_enabled(area, scene_key, "region")
            if row is not None or col is not None:
                # region 没有网格，行列号无从解释。静默忽略会让脚本以为起点被
                # 挪过去了，而实际还在区域中心——按模块约定这算脚本配错，抛错。
                raise WorkflowUserError(
                    f"drag grid: {scene_key}.{panel_key} 是 region，没有网格，"
                    "不能指定行号或列号")
            x, y, w, h, canvas = self._area_center_to_screen(area)
            vertical = area.h_ratio * canvas.h_ratio * h * distance
            horizontal = area.w_ratio * canvas.w_ratio * w * distance
        else:
            area = panel_obj
            x, y, w, h, canvas = self._area_center_to_screen(area)
            cal = self.ensure_panel_aligned(scene_key, panel_key)
            if cal is None or cal.row_slot <= 0:
                logger.error(
                    f"drag grid: align 失败，无法计算拖拽距离: "
                    f"{scene_key}.{panel_key}")
                return
            if direction not in ("up", "down") and cal.col_slot <= 0:
                logger.error(
                    f"drag grid: align 列数据无效: {scene_key}.{panel_key}")
                return
            vertical = (
                (cal.row_slot + cal.row_span / 2.0)
                * area.h_ratio * canvas.h_ratio * h * distance
            )
            horizontal = (
                (cal.col_slot + cal.col_span / 2.0)
                * area.w_ratio * canvas.w_ratio * w * distance
            )
            if row is not None or col is not None:
                # 指定行/列：起点取该行（列）中心，另一维仍是 panel 中心。
                # 面板中心起拖会浪费一半行程——向上滚时中心以下那半个面板
                # 本来可以用来起拖。
                anchored = self._axis_anchor_to_screen(
                    panel_obj, cal, row, col, scene_key, panel_key)
                if anchored is None:
                    return
                x, y = anchored
        dx, dy = self._drag_delta(direction, vertical, horizontal)
        self._send_drag(
            x, y, x + dx, y + dy,
            f"grid({scene_key}.{panel_key}) {direction} {distance}",
            duration=duration, hold=hold, **kw,
        )
        if panel_obj is not None:
            self.invalidate_panel_alignment(scene_key, panel_key)
            logger.debug(
                f"drag grid: 已失效对齐缓存: {scene_key}.{panel_key}")
        else:
            logger.debug(
                f"drag grid: region {scene_key}.{panel_key} "
                f"{direction} {distance}")

    def _drag_duration(self, node: Drag):
        return self._resolve_duration(node.duration) if node.duration else None

    def _drag_distance(self, value, error_prefix: str) -> float:
        if isinstance(value, VarRef):
            value = self.variables.get(value.name, 1.0)
        try:
            return float(value)
        except (TypeError, ValueError):
            raise WorkflowUserError(
                f"{error_prefix}: 距离无效: {value}") from None

    # ─── 越界守卫 ─────────────────────────────────────────

    def _guard_screen_point(self, x: int, y: int, label: str) -> tuple[int, int]:
        """坐标必须落在画面内；越界按 input_sim.clamp_out_of_bounds 处置。

        判定放在引擎层而不是后端：同一个越界坐标，设备端无障碍手势是硬拒绝
        （`Path bounds must not be negative`，一句 Java 异常看不出是 wf 的哪
        一行），桌面 SendInput / PostMessage 与 adb shell input 却静默接受并
        自行截断——于是 PC 上一直在悄悄少走位移，没人知道。

        默认报错结束：越界说明脚本的位移参数与当前面板几何不匹配，自动截断会
        把「滚两行」悄悄变成「滚一行」，而脚本和日志都看不出来。开了开关才由
        引擎截断并记 warning。
        """
        width, height = self._capture.get_capture_size()
        # DSL 坐标在换算完成后是屏幕绝对坐标，桌面窗口截图的 (0, 0)
        # 则位于窗口客户区左上角。窗口不在屏幕原点时，直接拿绝对坐标和
        # width / height 比较会把客户区底部、右侧的合法落点误判为越界。
        # Android 后端的窗口原点为 (0, 0)，同样适用这套边界。
        left = int(self._window_left)
        top = int(self._window_top)
        right = left + int(width) - 1
        bottom = top + int(height) - 1
        cx = max(left, min(right, x))
        cy = max(top, min(bottom, y))
        if (cx, cy) == (x, y):
            return x, y
        detail = (
            f"{label}: 坐标 ({x}, {y}) 超出画面 {width}×{height}"
            f"（屏幕区域 ({left}, {top})-({right}, {bottom})）"
        )
        if not self._input_sim.clamp_out_of_bounds:
            raise WorkflowUserError(
                f"{detail}。请调整拖拽距离或起点（panel 形态可用 "
                f"[行] / [][列] 把起点挪向拖拽方向的反侧）；"
                f"若确认截断可接受，到「配置管理 → 输入参数」打开"
                f"「越界坐标自动截断」")
        logger.warning(f"{detail}，已截断到 ({cx}, {cy})")
        return cx, cy

    def _send_click(self, x: int, y: int, label: str, **kw) -> None:
        x, y = self._guard_screen_point(x, y, f"click {label}")
        self._input.click_screen(x, y, label, **kw)

    def _send_move(self, x: int, y: int, label: str, **kw) -> None:
        x, y = self._guard_screen_point(x, y, f"move {label}")
        self._input.move_screen(x, y, label, **kw)

    def _send_drag(self, from_x: int, from_y: int, to_x: int, to_y: int,
                   label: str, **kw) -> None:
        # 起点和终点都要检查：起点越界等于按在画面外，终点越界会被设备端拒绝
        from_x, from_y = self._guard_screen_point(
            from_x, from_y, f"drag 起点 {label}")
        to_x, to_y = self._guard_screen_point(
            to_x, to_y, f"drag 终点 {label}")
        self._input.drag_screen(from_x, from_y, to_x, to_y, label, **kw)

    def _axis_anchor_to_screen(
        self, panel_obj, cal, row, col, scene_key: str, panel_key: str,
    ) -> tuple[int, int] | None:
        """行号/列号 → 该行（列）中心的屏幕坐标；不可用时记日志返回 None。

        行列数来自运行期对齐，所以越界属于「运行时状态」而不是脚本写错：按本
        模块约定记日志后跳过，不抛错中断（见模块 docstring）。

        另一维一律取 panel 中心 0.5：上下滚时列不参与、左右滚时行不参与，钉到
        某一格只会让读者以为两维都有影响。
        """
        axis, value, centers, total = (
            ("行", row, cal.row_centers, cal.n_rows) if row is not None
            else ("列", col, cal.col_centers, cal.n_cols))
        resolved = self._resolve(value) if isinstance(value, VarRef) else value
        try:
            index = int(float(resolved)) - 1
        except (TypeError, ValueError):
            raise WorkflowUserError(
                f"drag grid: {axis}号非数值: {resolved!r}") from None
        if not 0 <= index < total:
            logger.error(
                f"drag grid: {axis}号越界 [{index + 1}]，"
                f"{scene_key}.{panel_key} 对齐到 {total} {axis}")
            return None
        if row is not None:
            return self._panel_ratio_to_screen(panel_obj, 0.5, centers[index])
        return self._panel_ratio_to_screen(panel_obj, centers[index], 0.5)

    @staticmethod
    def _drag_delta(
        direction: str,
        vertical_pixels: float,
        horizontal_pixels: float,
    ) -> tuple[int, int]:
        dx, dy = 0, 0
        if direction in ("up", "down"):
            dy = int(vertical_pixels)
            if direction == "up":
                dy = -dy
            if abs(dy) < 10:
                dy = 10 if dy >= 0 else -10
        else:
            dx = int(horizontal_pixels)
            if direction == "left":
                dx = -dx
            if abs(dx) < 10:
                dx = 10 if dx >= 0 else -10
        return dx, dy

    def _area_center_to_screen(self, area) -> tuple[int, int, int, int, CanvasConfig]:
        cx = area.x_ratio + area.w_ratio / 2
        cy = area.y_ratio + area.h_ratio / 2
        w, h = self._capture.get_capture_size()
        canvas = self._layout.get_canvas()
        x = int((canvas.x_ratio + cx * canvas.w_ratio) * w + self._window_left)
        y = int((canvas.y_ratio + cy * canvas.h_ratio) * h + self._window_top)
        return x, y, w, h, canvas

    def _drag_scale(self, node: Drag) -> float:
        """解析 scale 子句：Literal / VarRef → 正数，缺省 1.0。"""
        if node.scale is None:
            return 1.0
        value = self._resolve(node.scale)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise WorkflowUserError(f"drag scale 必须是数值，实际得到: {value!r}")
        if not math.isfinite(value) or value <= 0:
            raise WorkflowUserError(f"drag scale 必须是 > 0 的有限数值，得到 {value}")
        return float(value)

    def _drag_vector(self, node: Drag, from_cx, from_cy, from_r, to_cx, to_cy, to_r,
                     label: str, kw: dict) -> None:
        """arrow / A to B 共用的向量拖拽出口，把 scale/exact 交给 Base 层统一实现。"""
        try:
            self._ensure_workflow().drag_between(
                from_cx, from_cy, from_r, to_cx, to_cy, to_r, label,
                scale=self._drag_scale(node), exact=node.exact,
                duration=self._drag_duration(node), hold=node.hold, **kw,
            )
        except ValueError as exc:
            raise WorkflowUserError(str(exc)) from exc

    def _drag_coord_pair(self, node: Drag, kw: dict) -> None:
        start = node.from_point
        end = node.to_point
        # 坐标对没有自带半径，抖动半径沿用 Point 的默认值
        self._drag_vector(
            node, start.rx, start.ry, _COORD_DRAG_JITTER_RATIO,
            end.rx, end.ry, _COORD_DRAG_JITTER_RATIO,
            f"coord({start.rx},{start.ry})->({end.rx},{end.ry})", kw,
        )

    def _drag_scene_ref_pair(self, node: Drag, kw: dict) -> None:
        start = node.from_scene_ref
        end = node.to_scene_ref
        from_point = self._resolve_point_ref(start, tr("起点"))
        to_point = self._resolve_point_ref(end, tr("终点"))
        self._drag_vector(
            node, from_point.cx_ratio, from_point.cy_ratio, from_point.r_ratio,
            to_point.cx_ratio, to_point.cy_ratio, to_point.r_ratio,
            f"point({start.scene}.{start.entity})->({end.scene}.{end.entity})", kw,
        )

    def _drag_panel_grid(self, node: Drag, kw: dict) -> None:
        """DSL PanelGridDrag AST → WorkflowEngine 拖拽原语。"""
        grid = node.scene
        distance = self._drag_distance(grid.distance, "drag grid")
        self.drag_grid(
            grid.scene, grid.panel, grid.direction,
            distance=distance, row=grid.row, col=grid.col,
            duration=self._drag_duration(node), hold=node.hold, **kw,
        )

    def _drag_panel_ref(self, node: Drag, kw: dict) -> None:
        ref = node.scene
        x, y = self._panel_ref_to_screen(ref)
        if x is None or y is None:
            return
        scene_key = self._resolve(ref.scene) if isinstance(ref.scene, VarRef) else ref.scene
        panel_key = self._resolve(ref.panel) if isinstance(ref.panel, VarRef) else ref.panel
        panel_obj = self._find_panel_in_layout(scene_key, panel_key)
        if panel_obj is None:
            raise WorkflowUserError(
                f"drag panel: 布局中未定义 panel {scene_key}.{panel_key}"
            )
        distance = self._drag_distance(node.distance, "drag")
        w, h = self._capture.get_capture_size()
        canvas = self._layout.get_canvas()
        direction = node.direction or "down"
        cal = self._panel_alignments.get((scene_key, panel_key))
        if cal is None:
            logger.error(f"drag panel: align 失败: {scene_key}.{panel_key}")
            return
        dx, dy = self._drag_delta(
            direction,
            (cal.row_slot + cal.row_span / 2.0)
            * panel_obj.h_ratio * canvas.h_ratio * h * distance,
            (cal.col_slot + cal.col_span / 2.0)
            * panel_obj.w_ratio * canvas.w_ratio * w * distance,
        )
        self._send_drag(
            x, y, x + dx, y + dy,
            f"panel({ref.scene}.{ref.panel}[{ref.row}][{ref.col}]) "
            f"{direction} {distance}",
            duration=self._drag_duration(node), hold=node.hold, **kw,
        )
        # 用解析后的 key：缓存是按 (scene_key, panel_key) 存的（见上方 get）。
        # 拿未解析的 ref 去 pop，`drag $sc.$pn[1][2]` 这种变量写法永远命中不了，
        # 滚动之后对齐缓存不失效，后续格子坐标全部按滚动前算。
        self._panel_alignments.pop((scene_key, panel_key), None)
        logger.debug(
            f"drag panel: 已失效对齐缓存: {scene_key}.{panel_key}"
        )

    def _drag_entity(self, node: Drag, kw: dict) -> None:
        ref = node.scene
        if isinstance(ref.scene, VarRef):
            scene = self.variables.get(ref.scene.name)
            if scene is None:
                raise WorkflowUserError(
                    f"变量 ${ref.scene.name} 未定义，无法拖拽"
                )
        else:
            scene = ref.scene
        key = ref.entity
        if isinstance(key, VarRef):
            key_val = self.variables.get(key.name)
            if key_val is None:
                raise WorkflowUserError(f"变量 ${key.name} 未定义，无法拖拽")
            key = key_val
        duration = self._drag_duration(node)
        scene_text, key_text = str(scene), str(key)
        arrows = self._layout.get_scene_arrows(scene_text)
        if next((a for a in arrows if a.key == key_text), None) is not None:
            try:
                self._ensure_workflow().drag_arrow(
                    scene_text, key_text, duration=duration, hold=node.hold,
                    scale=self._drag_scale(node), exact=node.exact, **kw,
                )
            except ValueError as exc:
                raise WorkflowUserError(str(exc)) from exc
            return
        if node.scale is not None or node.exact:
            raise WorkflowUserError(
                f"drag: scale / exact 只适用于 arrow 与 A to B 两点形态，"
                f"{scene_text}.{key_text} 不是 arrow")
        regions = self._layout.get_scene_regions(scene_text)
        region = next((r for r in regions if r.key == key_text), None)
        if region is not None:
            self._drag_entity_region(
                scene_text, key_text, region, duration, node.hold, kw,
            )
            return
        points = self._layout.get_scene_points(scene_text)
        point = next((p for p in points if p.key == key_text), None)
        if point is not None:
            require_enabled(point, scene_text, "point")
            raise WorkflowUserError(
                f"drag [{scene}].[{key}]: Point 无法单独 drag（无 w/h 计算终点），"
                f"请使用两点模式 drag [{scene}].{key} [{scene}].<另一个点>"
            )
        raise WorkflowUserError(
            f"drag: 场景 [{scene}] 的 arrow/region/point 未绑定: {key}，"
            f"请在场景布局编辑器中绑定后重试"
        )

    def _drag_entity_region(
        self, scene: str, key: str, region, duration, hold, kw: dict,
    ) -> None:
        require_enabled(region, scene, "region")
        x, y, _w, h, canvas = self._area_center_to_screen(region)
        dy = int(region.h_ratio * canvas.h_ratio * h)
        if abs(dy) < 10:
            dy = 10
        self._send_drag(
            x, y, x, y - dy, f"region({scene}.{key}) up",
            duration=duration, hold=hold, **kw,
        )
        logger.debug(f"drag region: {scene}.{key} up (default)")

    def _exec_press(self, node: Press):
        """press "KEY" [hold N|范围|变量 | down | up] — 模拟键盘键或鼠标按钮

        四种模式：
        - PRESS: 一次完整按键（down + up）
        - HOLD: 按住指定时长后释放（down + sleep + up）
        - DOWN: 按下保持
        - UP: 释放此前按下的键
        """
        keys: list[str] = []
        for item in node.keys or (node.key,):
            key_raw = self._resolve(item)
            if key_raw is None:
                raise WorkflowUserError("press: 按键变量未定义")
            keys.append(str(key_raw))
        duration = (
            self._resolve_hold_duration(node.duration, "press")
            if node.mode is PressMode.HOLD else None
        )
        self.press_keys(keys, mode=node.mode, duration=duration)

    def _resolve_hold_duration(
        self, value, command: str, *,
        term: str = "hold", noun: str = "", allow_zero: bool = False,
    ) -> float:
        """解析固定或区间时长；click/press/timeline 共用同一套严格校验。

        Args:
            term: 出现在报错里的术语。时间线的 ``@偏移`` 与 hold 是两回事，
                消息里不能都叫 hold。
            noun: 标量报错里的完整名词，默认 ``"<term> 时长"``。hold 说的是
                时长，而时间线的偏移不是，所以让调用方给出准确说法。
            allow_zero: 允许 0。hold 为 0 等于没按，是写错；而偏移 0 就是
                "本块一开始"，是最常见的第一条。
        """
        noun = noun or f"{term} 时长"
        resolved = self._resolve(value)
        if isinstance(resolved, tuple):
            if len(resolved) != 2:
                raise WorkflowUserError(
                    f"{command} {term} 区间必须正好包含两个数值，"
                    f"实际得到: {resolved!r}")
            lo_raw, hi_raw = resolved
            if (isinstance(lo_raw, bool) or isinstance(hi_raw, bool)
                    or not isinstance(lo_raw, (int, float))
                    or not isinstance(hi_raw, (int, float))):
                raise WorkflowUserError(
                    f"{command} {term} 区间元素必须是数值，"
                    f"实际得到: {resolved!r}")
            lo, hi = float(lo_raw), float(hi_raw)
            if not math.isfinite(lo) or not math.isfinite(hi):
                raise WorkflowUserError(
                    f"{command} {term} 区间端点必须是有限数值，"
                    f"实际得到: ({lo}, {hi})")
            invalid = (lo < 0 or hi < 0) if allow_zero else (lo <= 0 or hi <= 0)
            if invalid:
                limit = ">= 0" if allow_zero else "> 0"
                raise WorkflowUserError(
                    f"{command} {term} 区间端点必须 {limit}，"
                    f"实际得到: ({lo}, {hi})")
            if lo > hi:
                raise WorkflowUserError(
                    f"{command} {term} 区间下限不能大于上限，"
                    f"实际得到: ({lo}, {hi})")
            duration = random.uniform(lo, hi)
            logger.debug(
                f"{command} {term} 随机区间 ({lo}, {hi}) → {duration:.4f}s")
            return duration

        if isinstance(resolved, bool) or not isinstance(resolved, (int, float)):
            raise WorkflowUserError(
                f"{command} {term} 时长必须是数值或二元数值 tuple，"
                f"实际得到: {resolved!r}")
        duration = float(resolved)
        if not math.isfinite(duration):
            raise WorkflowUserError(
                f"{command} {term} 时长必须是有限数值，得到 {duration}")
        if duration < 0 or (duration == 0 and not allow_zero):
            limit = ">= 0" if allow_zero else "> 0"
            raise WorkflowUserError(
                f"{command} {noun}必须 {limit}，得到 {duration}")
        return duration

    def press_key(self, key: str) -> None:
        """WorkflowEngine 的单次按键原语。"""
        self.press_keys([key])

    def press_key_hold(self, key: str, duration: float) -> None:
        """按住单键 ``duration`` 秒后释放（``click ... hold`` 命中按键绑定时使用）。"""
        self.press_keys([key], mode=PressMode.HOLD, duration=duration)

    def press_keys(
        self,
        raw_keys: list[str],
        *,
        mode: PressMode = PressMode.PRESS,
        duration: float | None = None,
    ) -> None:
        """执行已解析的按键原语；不依赖 DSL AST。"""
        # 懒初始化 KeyStateRegistry（绑定当前 backend）
        if self._key_registry is None:
            from .key_state import KeyStateRegistry
            self._key_registry = KeyStateRegistry(self._input)

        keys = [normalize_pressable(str(key)) for key in raw_keys]
        if len(set(keys)) != len(keys):
            raise WorkflowUserError(f"press 组合键包含重复按键: {' + '.join(keys)}")

        # SendInput 进入系统全局键盘钩子；发送当前配置的开始/停止/暂停/录制
        # 热键会反过来控制本程序。PostMessage 只投递目标窗口，不作此限制。
        from ...core.input.base import InputBackendKind
        if getattr(self._input, "kind", InputBackendKind.UNKNOWN) is InputBackendKind.SEND:
            from ...core.config import HotkeyConfig, load_settings
            raw_hotkeys = load_settings().get("hotkeys", {})
            known_hotkeys = {"start", "stop", "pause", "record"}
            hotkeys = (HotkeyConfig(**{
                name: value for name, value in raw_hotkeys.items()
                if name in known_hotkeys
            }) if isinstance(raw_hotkeys, dict) else HotkeyConfig())
            reserved = {
                hotkeys.start, hotkeys.stop, hotkeys.pause, hotkeys.record,
            }
            conflicts = [key for key in keys if key in reserved]
            if conflicts:
                raise WorkflowUserError(
                    "SendInput 前台模式禁止 press 当前全局热键 "
                    f"{', '.join(conflicts)}；请改用 PostMessage 后台模式，"
                    "或先在配置管理→热键设置中改绑")

        reg = self._key_registry

        def down_all() -> list[str]:
            pressed: list[str] = []
            try:
                for key in keys:
                    reg.key_down(key)
                    pressed.append(key)
            except Exception:
                for key in reversed(pressed):
                    try:
                        reg.key_up(key)
                    except Exception:
                        logger.exception(f"press 组合键回滚释放 {key} 失败")
                raise
            return pressed

        def up_all(pressed: list[str]) -> None:
            first_error: Exception | None = None
            for key in reversed(pressed):
                try:
                    reg.key_up(key)
                except Exception as exc:
                    first_error = first_error or exc
            if first_error is not None:
                raise first_error

        match mode:
            case PressMode.PRESS:
                logger.debug(f"press: {' + '.join(keys)}")
                pressed = down_all()
                try:
                    # down/up 之间留短暂随机间隔，确保 Windows/目标应用识别为
                    # 一次有效按键（零间隔时部分应用会忽略，认为从未真正按下）
                    completed = precise_wait(
                        random.uniform(0.025, 0.035),
                        stop_check=self._stop_check,
                        clock=getattr(self, "runtime_clock", None),
                        pause_check=self._wait_if_paused,
                    )
                    if not completed:
                        from .signals import _BreakSignal
                        raise _BreakSignal()
                finally:
                    up_all(pressed)

            case PressMode.HOLD:
                if duration is None or duration <= 0:
                    raise WorkflowUserError(f"press hold 时长必须 > 0，得到 {duration}")
                logger.debug(f"press: {' + '.join(keys)} hold {duration}s")
                pressed = down_all()
                try:
                    completed = precise_wait(
                        duration,
                        stop_check=self._stop_check,
                        clock=getattr(self, "runtime_clock", None),
                        pause_check=self._wait_if_paused,
                    )
                    if not completed:
                        from .signals import _BreakSignal
                        raise _BreakSignal()
                finally:
                    up_all(pressed)

            case PressMode.DOWN:
                logger.debug(f"press: {' + '.join(keys)} down")
                down_all()

            case PressMode.UP:
                logger.debug(f"press: {' + '.join(keys)} up")
                # 先完整校验，避免组合键只释放一半才发现状态错误。
                missing = [key for key in keys if not reg.is_pressed(key)]
                if missing:
                    raise WorkflowUserError(
                        f"Key '{missing[0]}' is not pressed")
                up_all(keys)

    def _exec_paste(self, node: Paste) -> None:
        """paste <expr> — 将表达式结果转换为字符串并交给输入后端。"""
        value = self._resolve(node.value)
        if value is None:
            raise WorkflowUserError("paste: 文本变量未定义或值为 null")
        text = str(value)
        logger.debug(f"paste: {len(text)} 个字符")
        try:
            self._input.paste_text(text)
        except NotImplementedError as exc:
            raise WorkflowUserError(str(exc)) from exc

    def _exec_wait(self, node: Wait):
        delay = node.delay
        if isinstance(delay, TupleLiteral):
            # 泛化元组等待：wait ($a, $b) / wait (1, $b) / wait ($a, 2)
            import random
            lo_raw = self._resolve(delay.elements[0])
            hi_raw = self._resolve(delay.elements[1])
            if not isinstance(lo_raw, (int, float)) or not isinstance(hi_raw, (int, float)):
                raise WorkflowUserError(
                    f"wait 元组元素必须是数值，实际得到: ({lo_raw!r}, {hi_raw!r})，"
                    f"请检查变量是否已定义"
                )
            lo, hi = float(lo_raw), float(hi_raw)
            seconds = random.uniform(lo, hi)
            logger.debug(f"元组随机等待 ({lo}, {hi}) → {seconds:.2f}s")
            self._ensure_workflow().wait_seconds(seconds)
        elif isinstance(delay, tuple) and len(delay) == 2:
            # 向后兼容：旧式 Python tuple
            import random
            lo, hi = float(delay[0]), float(delay[1])
            seconds = random.uniform(lo, hi)
            logger.debug(f"随机等待 {lo}~{hi}s → {seconds:.2f}s")
            self._ensure_workflow().wait_seconds(seconds)
        elif isinstance(delay, VarRef):
            # 动态等待：wait $var → 解析变量值
            val = self.variables.get(delay.name)
            if isinstance(val, tuple) and len(val) == 2:
                # 随机范围等待：wait $var 其中 $var = (min, max)
                import random
                lo, hi = float(val[0]), float(val[1])
                seconds = random.uniform(lo, hi)
                logger.debug(f"动态随机等待 ${delay.name} = ({lo}, {hi}) → {seconds:.2f}s")
                self._ensure_workflow().wait_seconds(seconds)
            elif isinstance(val, (int, float)):
                self._ensure_workflow().wait_seconds(float(val))
                logger.debug(f"动态等待 ${delay.name} = {val}s")
            else:
                raise WorkflowUserError(
                    f"wait ${delay.name} 不是数值或范围类型: {val}"
                )
        elif isinstance(delay, Literal):
            val = delay.value
            if isinstance(val, (int, float)):
                self._ensure_workflow().wait_seconds(float(val))
            else:
                # 命名延迟
                self._ensure_workflow().wait_delay(str(val))
        else:
            self._ensure_workflow().wait_delay(str(delay))

    def _exec_wait_stable(self, node: WaitStable):
        """等待画面稳定：连续截图对比，差异低于阈值持续 stable_duration 秒后继续；
        超时仅记警告不中断流程

        参数支持三种形式：float / Literal(@delay / 数值) / VarRef($var)
        支持 on [scene].[region] 区域限定，只对指定区域做 diff 对比。
        """
        timeout = self._resolve_ws_param(node.timeout, "timeout")
        threshold = self._resolve_ws_param(node.threshold, "threshold")
        interval = self._resolve_ws_param(node.interval, "interval")
        stable_duration = self._resolve_ws_param(node.stable_duration, "duration")
        least = self._resolve_ws_param(node.least, "least")
        crop_box = self._resolve_area_crop(node.area)
        self._ensure_workflow().wait_stable(
            timeout=timeout,
            threshold=threshold,
            interval=interval,
            stable_duration=stable_duration,
            least=least,
            crop_box=crop_box,
        )

    def _resolve_ws_param(self, param, name: str) -> float:
        """解析 wait stable 参数：float / Literal / VarRef → float

        - float: 直接返回
        - Literal(数值): 直接返回
        - Literal(字符串): 命名延迟，取范围中值
        - VarRef: 从变量表查找，必须为数值
        """
        if isinstance(param, (int, float)):
            return float(param)
        if isinstance(param, Literal):
            val = param.value
            if isinstance(val, (int, float)):
                return float(val)
            # 命名延迟：取范围中值
            delay_param = self._delay_params.get(str(val))
            if delay_param is None:
                raise WorkflowUserError(
                    f"wait stable {name}: 等待参数 @{val} 未定义"
                )
            lo, hi = delay_param.range
            return (lo + hi) / 2.0
        if isinstance(param, VarRef):
            val = self.variables.get(param.name)
            if val is None:
                raise WorkflowUserError(
                    f"wait stable {name}: 变量 ${param.name} 未定义"
                )
            if not isinstance(val, (int, float)):
                raise WorkflowUserError(
                    f"wait stable {name}: ${param.name} 不是数值类型: {val}"
                )
            return float(val)
        # fallback: 尝试直接转换
        return float(param)

    def _resolve_area_crop(self, area) -> dict | None:
        """将 area (EntityRef) 解析为像素裁剪框 {'x', 'y', 'w', 'h'}

        用于 wait stable on [scene].[entity] 的区域限定。
        返回 None 表示全画面检测（area 为 None 时）。
        scene 和 entity 均支持 $var 动态引用。
        """
        if area is None:
            return None
        if isinstance(area, EntityRef):
            # 解析 scene（支持 VarRef）
            if isinstance(area.scene, VarRef):
                scene = self.variables.get(area.scene.name)
                if scene is None:
                    raise WorkflowUserError(
                        f"wait stable on: 变量 ${area.scene.name} 未定义"
                    )
                scene = str(scene)
            else:
                scene = str(area.scene)

            # 解析 entity（支持 VarRef）
            entity_key = area.entity
            if isinstance(entity_key, VarRef):
                entity_key = self.variables.get(entity_key.name)
                if entity_key is None:
                    raise WorkflowUserError(
                        f"wait stable on: 变量 ${area.entity.name} 未定义"
                    )
            entity_key = str(entity_key)

            regions = self._layout.get_scene_regions(scene)
            region_obj = next((r for r in regions if r.key == entity_key), None)
            if region_obj is None:
                raise WorkflowUserError(
                    f"wait stable on [{scene}].[{entity_key}]: 区域未绑定"
                )
            require_enabled(region_obj, scene, "region")
            x_r, y_r, w_r, h_r = (
                region_obj.x_ratio, region_obj.y_ratio,
                region_obj.w_ratio, region_obj.h_ratio,
            )
            # 归一化坐标 → 像素（相对于截图，不含窗口偏移）
            w, h = self._capture.get_capture_size()
            canvas = self._layout.get_canvas()
            px = int((canvas.x_ratio + x_r * canvas.w_ratio) * w)
            py = int((canvas.y_ratio + y_r * canvas.h_ratio) * h)
            pw = max(1, int(w_r * canvas.w_ratio * w))
            ph = max(1, int(h_r * canvas.h_ratio * h))
            return {"x": px, "y": py, "w": pw, "h": ph}
        raise WorkflowUserError(f"wait stable on: 不支持的区域类型: {type(area)}")

    def _found_region_to_screen(self, found_region, jitter: bool = True) -> tuple[int, int]:
        """FoundRegion → 屏幕坐标（取区域中心，可选抖动）"""
        import random
        w, h = self._capture.get_capture_size()
        canvas = self._layout.get_canvas()

        canvas_x = canvas.x_ratio * w
        canvas_y = canvas.y_ratio * h
        canvas_w = canvas.w_ratio * w
        canvas_h = canvas.h_ratio * h

        cx = canvas_x + (found_region.x_ratio + found_region.w_ratio / 2) * canvas_w
        cy = canvas_y + (found_region.y_ratio + found_region.h_ratio / 2) * canvas_h

        if jitter:
            jitter_ratio = self._input_sim.region_jitter_ratio
            region_w = found_region.w_ratio * canvas_w
            region_h = found_region.h_ratio * canvas_h
            cx += region_w * random.uniform(-jitter_ratio, jitter_ratio)
            cy += region_h * random.uniform(-jitter_ratio, jitter_ratio)

        return int(self._window_left + cx), int(self._window_top + cy)

    def _resolve_point_ref(self, scene_ref: EntityRef, label: str = ""):
        """EntityRef(scene=场景名, entity=点名) → 布局中的 Point

        用于 drag ``A to B`` 点对模式；坐标换算与抖动交给 drag_between。
        """
        # 解析场景名（支持 VarRef）
        if isinstance(scene_ref.scene, VarRef):
            scene = self.variables.get(scene_ref.scene.name)
            if scene is None:
                raise WorkflowUserError(
                    f"drag {label}: 变量 ${scene_ref.scene.name} 未定义"
                )
        else:
            scene = str(scene_ref.scene)

        # 解析点名（支持 VarRef）
        if isinstance(scene_ref.entity, VarRef):
            point_key = self.variables.get(scene_ref.entity.name)
            if point_key is None:
                raise WorkflowUserError(
                    f"drag {label}: 变量 ${scene_ref.entity.name} 未定义"
                )
        else:
            point_key = str(scene_ref.entity)

        # 从布局中查找 Point
        points = self._layout.get_scene_points(str(scene))
        point = next((p for p in points if p.key == str(point_key)), None)
        if point is None:
            raise WorkflowUserError(
                f"drag {label}: 场景 [{scene}] 的坐标点未绑定: {point_key}"
            )
        require_enabled(point, str(scene), "point")
        return point

    def _coord_ref_to_screen(self, coord_ref: CoordRef, jitter: bool = True) -> tuple[int, int]:
        """CoordRef → 屏幕绝对坐标（可选抖动）

        RectCoordRef: 在 w/h 范围内抖动
        CircleCoordRef: 在 r 范围内抖动
        CoordRef (基类): 仅像素级抖动
        """
        import random
        w, h = self._capture.get_capture_size()
        canvas = self._layout.get_canvas()

        canvas_x = canvas.x_ratio * w
        canvas_y = canvas.y_ratio * h
        canvas_w = canvas.w_ratio * w
        canvas_h = canvas.h_ratio * h

        cx = canvas_x + coord_ref.cx * canvas_w
        cy = canvas_y + coord_ref.cy * canvas_h

        if jitter:
            jitter_ratio = self._input_sim.region_jitter_ratio
            if isinstance(coord_ref, RectCoordRef) and coord_ref.w > 0 and coord_ref.h > 0:
                # RectCoordRef: 在 w/h 范围内抖动
                region_w = coord_ref.w * canvas_w
                region_h = coord_ref.h * canvas_h
                cx += region_w * random.uniform(-jitter_ratio, jitter_ratio)
                cy += region_h * random.uniform(-jitter_ratio, jitter_ratio)
            elif isinstance(coord_ref, CircleCoordRef) and coord_ref.r > 0:
                # CircleCoordRef: 在 r 范围内抖动
                region_r = coord_ref.r * min(canvas_w, canvas_h)
                cx += region_r * random.uniform(-jitter_ratio, jitter_ratio)
                cy += region_r * random.uniform(-jitter_ratio, jitter_ratio)
            else:
                # 基类 CoordRef: 仅像素级随机偏移
                pixel_jitter = self._input_sim.click_random_offset
                cx += random.uniform(-pixel_jitter, pixel_jitter)
                cy += random.uniform(-pixel_jitter, pixel_jitter)

        return int(self._window_left + cx), int(self._window_top + cy)
