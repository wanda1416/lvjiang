"""基础操作：点击 / point / arrow 拖拽 / 等待

定位失败（区域 / point / arrow 在当前布局没绑定、等待参数未定义）一律
抛错：这类失败意味着脚本或布局配错了，静默空转只会让后续步骤在错误
的页面上继续乱点，比当场停下来危险得多。
"""

import random
import time

from loguru import logger

from ...core.input.capture_base import capture_for_run
from ...core.input.key_names import normalize_pressable
from ...core.timing import precise_wait
from ..runtime_layout import require_enabled
from ._host import _BaseWorkflowMixinBase
from .engine_ref import require_engine


class _ActionMixin(_BaseWorkflowMixinBase):
    """点击、拖拽与等待原语"""

    _rng: random.Random | None = None

    def _wait_action_delay(self, seconds: float) -> None:
        """等待动作内部延迟，并保持工作流暂停/停止语义。"""
        completed = precise_wait(
            seconds,
            stop_check=self._stop_check,
            clock=getattr(self, "runtime_clock", None),
            pause_check=getattr(self, "_wait_if_paused", None),
        )
        if not completed:
            from ..engine.signals import _BreakSignal
            raise _BreakSignal()

    # ─── 点击操作 ──────────────────────────────────────────

    def _activate_bound_key(self, key: str, target: str, **kw) -> None:
        """以按键激活实体，同时保持 click 的默认/显式前后等待语义。

        ``hold`` 转成 ``press <key> hold``：跨端脚本写
        ``click [general_combat].[xuli] hold 1.4``，在安卓端是触屏长按，
        在绑了 R 的桌面布局上就是 ``press R hold 1.4``——两端语义一致，
        不会退化成在图标坐标上按住鼠标。
        """
        pre_delay = kw.pop("pre_delay", None)
        post_delay = kw.pop("post_delay", None)
        button = kw.pop("button", "left")
        hold = kw.pop("hold", None)
        if kw:
            unknown = ", ".join(sorted(kw))
            raise TypeError(f"按键激活不支持参数: {unknown}")
        if button != "left":
            raise ValueError(f"按键激活仅支持默认左键语义，收到 mouse button={button!r}")

        normalized = normalize_pressable(key)
        before = self._input.before_click_wait if pre_delay is None else pre_delay
        after = self._input.after_click_wait if post_delay is None else post_delay
        rng = self._rng or random
        if before != (0, 0):
            self._wait_action_delay(rng.uniform(*before))
        engine = require_engine(self, "按键原语")
        if hold is None:
            logger.debug(f"激活: {target} -> press {normalized}")
            engine.press_key(normalized)
        else:
            logger.debug(f"激活: {target} -> press {normalized} hold {hold}s")
            engine.press_key_hold(normalized, float(hold))
        if after != (0, 0):
            self._wait_action_delay(rng.uniform(*after))

    def click_region(self, scene_key: str, field_key: str, jitter: bool = True, **kw):
        """激活区域：默认点击中心，布局绑定 activation_key 时改为按键。"""
        regions = self._layout.get_scene_regions(scene_key)
        region = next((r for r in regions if r.key == field_key), None)
        if region is None:
            raise ValueError(
                f"场景 {scene_key} 的区域未绑定坐标: {field_key}，"
                f"请在场景布局编辑器中绑定后重试"
            )
        # 非左键是明确的鼠标操作，不应用语义激活绑定；hold 则转为按键长按。
        activation_key = getattr(region, "activation_key", "")
        if (isinstance(activation_key, str) and activation_key
                and kw.get("button", "left") == "left"):
            self._activate_bound_key(
                activation_key, f"{scene_key}/{field_key}", **kw)
            return

        require_enabled(region, scene_key, "region")
        screen_x, screen_y = self._region_to_screen(region, jitter)
        logger.debug(f"点击: {scene_key}/{field_key} -> 屏幕({screen_x},{screen_y})")
        if region.click_rect is None:
            self._input.click_screen(
                screen_x, screen_y, f"{scene_key}/{field_key}", **kw)
        else:
            self._input.click_screen(
                screen_x, screen_y, f"{scene_key}/{field_key}",
                random_offset=False, **kw)

    def click_at(self, x: int, y: int, **kw):
        """点击屏幕绝对坐标"""
        logger.debug(f"点击坐标: ({x}, {y})")
        self._input.click_screen(x, y, "dynamic", **kw)

    # ─── Point / Arrow 操作 ────────────────────────────────

    def click_any(self, scene_key: str, key: str, **kw):
        """激活 region / point；panel 仍点击中心。"""
        regions = self._layout.get_scene_regions(scene_key)
        region = next((r for r in regions if r.key == key), None)
        if region is not None:
            self.click_region(scene_key, key, **kw)
            return
        points = self._layout.get_scene_points(scene_key)
        point = next((p for p in points if p.key == key), None)
        if point is not None:
            self.click_point(scene_key, key, **kw)
            return
        # 尝试作为 panel 查找，点击面板中心
        panels = self._layout.get_scene_panels(scene_key)
        panel = next((p for p in panels if p.key == key), None)
        if panel is not None:
            require_enabled(panel, scene_key, "panel")
            # 面板中心点坐标
            cx = panel.x_ratio + panel.w_ratio / 2
            cy = panel.y_ratio + panel.h_ratio / 2
            screen_x, screen_y = self._ratio_to_screen(cx, cy)
            logger.debug(f"点击 panel 中心: {scene_key}/{key} -> 屏幕({screen_x},{screen_y})")
            self._input.click_screen(screen_x, screen_y, f"{scene_key}/{key}(panel)", **kw)
            return
        raise ValueError(
            f"场景 {scene_key} 的 region / point / panel 未绑定坐标: {key}，"
            f"请在场景布局编辑器中绑定后重试"
        )

    def scroll_any(self, scene_key: str, key: str, direction: str,
                   amount: int = 1, interval: float | None = None):
        """在 region / point / panel 上滚动；DSL 与 Python 工作流共用。"""
        panel_target = False
        regions = self._layout.get_scene_regions(scene_key)
        region = next((r for r in regions if r.key == key), None)
        if region is not None:
            require_enabled(region, scene_key, "region")
            x, y = self._region_to_screen(region, jitter=True)
            label = f"{scene_key}/{key}"
        else:
            points = self._layout.get_scene_points(scene_key)
            point = next((p for p in points if p.key == key), None)
            if point is not None:
                require_enabled(point, scene_key, "point")
                x, y = self._point_to_screen(point)
                label = f"{scene_key}/{key}"
            else:
                panels = self._layout.get_scene_panels(scene_key)
                panel = next((p for p in panels if p.key == key), None)
                if panel is None:
                    raise ValueError(
                        f"场景 {scene_key} 的 region / point / panel "
                        f"未绑定坐标: {key}，请在场景布局编辑器中绑定后重试")
                require_enabled(panel, scene_key, "panel")
                panel_target = True
                cx = panel.x_ratio + panel.w_ratio / 2
                cy = panel.y_ratio + panel.h_ratio / 2
                x, y = self._ratio_to_screen(cx, cy)
                label = f"{scene_key}/{key}(panel)"
        self._input.move_screen(x, y, label)
        self._input.scroll_screen(
            x, y, direction, amount, label, interval=interval)
        if panel_target:
            self._invalidate_align(scene_key, key)

    def move_any(self, scene_key: str, key: str, duration: float | None = None):
        """移动鼠标到 region / point / panel 中心（自动识别，region → point → panel 顺序）"""
        regions = self._layout.get_scene_regions(scene_key)
        region = next((r for r in regions if r.key == key), None)
        if region is not None:
            require_enabled(region, scene_key, "region")
            screen_x, screen_y = self._region_to_screen(region, jitter=True)
            logger.debug(f"移动: {scene_key}/{key} -> 屏幕({screen_x},{screen_y})")
            self._input.move_screen(
                screen_x, screen_y, f"{scene_key}/{key}", duration=duration)
            return
        points = self._layout.get_scene_points(scene_key)
        point = next((p for p in points if p.key == key), None)
        if point is not None:
            require_enabled(point, scene_key, "point")
            screen_x, screen_y = self._point_to_screen(point)
            logger.debug(f"移动 point: {scene_key}/{key} -> 屏幕({screen_x},{screen_y})")
            self._input.move_screen(
                screen_x, screen_y, f"{scene_key}/{key}", duration=duration)
            return
        panels = self._layout.get_scene_panels(scene_key)
        panel = next((p for p in panels if p.key == key), None)
        if panel is not None:
            require_enabled(panel, scene_key, "panel")
            cx = panel.x_ratio + panel.w_ratio / 2
            cy = panel.y_ratio + panel.h_ratio / 2
            screen_x, screen_y = self._ratio_to_screen(cx, cy)
            logger.debug(f"移动 panel 中心: {scene_key}/{key} -> 屏幕({screen_x},{screen_y})")
            self._input.move_screen(
                screen_x, screen_y, f"{scene_key}/{key}(panel)",
                duration=duration)
            return
        raise ValueError(
            f"场景 {scene_key} 的 region / point / panel 未绑定坐标: {key}，"
            f"请在场景布局编辑器中绑定后重试"
        )

    def click_point(self, scene_key: str, point_key: str, **kw):
        """激活 point：默认点击中心，布局绑定 activation_key 时改为按键。"""
        points = self._layout.get_scene_points(scene_key)
        point = next((p for p in points if p.key == point_key), None)
        if point is None:
            raise ValueError(f"场景 {scene_key} 的坐标点未绑定: {point_key}")
        activation_key = getattr(point, "activation_key", "")
        if (isinstance(activation_key, str) and activation_key
                and kw.get("button", "left") == "left"):
            self._activate_bound_key(
                activation_key, f"{scene_key}/{point_key}", **kw)
            return
        require_enabled(point, scene_key, "point")
        screen_x, screen_y = self._point_to_screen(point)
        logger.debug(f"点击 point: {scene_key}/{point_key} -> 屏幕({screen_x},{screen_y})")
        self._input.click_screen(screen_x, screen_y, f"{scene_key}/{point_key}", **kw)

    def drag_between(
        self,
        from_cx: float, from_cy: float, from_r: float,
        to_cx: float, to_cy: float, to_r: float,
        label: str,
        *,
        scale: float = 1.0,
        exact: bool = False,
        duration: float | tuple[float, float] | None = None,
        hold: float | None = None,
        **kw,
    ) -> None:
        """两点之间拖拽的唯一实现：arrow、``A to B`` 点对与坐标对都收敛到这里。

        ``scale`` 把起点→终点向量按倍数放大/缩小后再取终点；``exact`` 关掉两端
        的半径内随机抖动。默认两端都抖动——拖拽本来就不可能作为精确依据，
        方向类拖拽（摇杆、视角）要精确时显式写 ``exact``。
        """
        if scale <= 0:
            raise ValueError(f"drag scale 必须 > 0，得到 {scale}")
        end_cx = from_cx + (to_cx - from_cx) * scale
        end_cy = from_cy + (to_cy - from_cy) * scale
        # 放大后越界按画布边缘截断：拖拽本就不精确，推到边缘就是"推满"，
        # 报错只会让 scale 在靠边的摇杆/视角区上没法用。
        clamped_cx = min(max(end_cx, 0.0), 1.0)
        clamped_cy = min(max(end_cy, 0.0), 1.0)
        if (clamped_cx, clamped_cy) != (end_cx, end_cy):
            logger.debug(
                f"拖拽 {label}: scale {scale} 后终点 ({end_cx:.3f}, {end_cy:.3f}) "
                f"超出画布，截断到 ({clamped_cx:.3f}, {clamped_cy:.3f})")
            end_cx, end_cy = clamped_cx, clamped_cy
        fx, fy = self._ratio_point_to_screen(
            from_cx, from_cy, from_r,
            jitter=not exact, clamp_to_canvas=True,
        )
        tx, ty = self._ratio_point_to_screen(
            end_cx, end_cy, to_r,
            jitter=not exact, clamp_to_canvas=True,
        )
        extras = "".join((
            f" scale {scale}" if scale != 1.0 else "",
            " exact" if exact else "",
            f" hold {hold}s" if hold else "",
        ))
        logger.debug(f"拖拽 {label}: ({fx},{fy})->({tx},{ty}){extras}")
        self._input.drag_screen(fx, fy, tx, ty, label, duration=duration, hold=hold, **kw)

    def drag_arrow(
        self, scene_key: str, arrow_key: str,
        duration: float | tuple[float, float] | None = None,
        hold: float | None = None,
        *, scale: float = 1.0, exact: bool = False, **kw,
    ):
        """执行 arrow 定义的拖拽

        Args:
            duration: 拖拽移动时长（秒）。单值固定，二元组则范围内随机。None 使用默认值。
            hold: 到达目标后按住不放的时长（秒）。None 表示不按住。
            scale: 起点→终点向量的放大倍数。
            exact: 两端都不抖动。
        """
        arrows = self._layout.get_scene_arrows(scene_key)
        arrow = next((a for a in arrows if a.key == arrow_key), None)
        if arrow is None:
            raise ValueError(f"场景 {scene_key} 的方向未绑定: {arrow_key}")
        require_enabled(arrow, scene_key, "arrow")
        points = self._layout.get_scene_points(scene_key)
        from_point = next((p for p in points if p.key == arrow.from_key), None)
        if from_point is None:
            raise ValueError(f"方向 {arrow_key} 的起点坐标点未定义: {arrow.from_key}")
        require_enabled(from_point, scene_key, "point")
        # 终点：吸附态动态查 point，绝对态直接用坐标（抖动半径沿用起点的）
        if arrow.to_key is not None:
            to_point = next((p for p in points if p.key == arrow.to_key), None)
            if to_point is None:
                raise ValueError(f"方向 {arrow_key} 的终点坐标点未定义: {arrow.to_key}")
            require_enabled(to_point, scene_key, "point")
            to_cx, to_cy, to_r = to_point.cx_ratio, to_point.cy_ratio, to_point.r_ratio
        else:
            assert arrow.to_cx_ratio is not None and arrow.to_cy_ratio is not None
            to_cx, to_cy, to_r = arrow.to_cx_ratio, arrow.to_cy_ratio, from_point.r_ratio
        self.drag_between(
            from_point.cx_ratio, from_point.cy_ratio, from_point.r_ratio,
            to_cx, to_cy, to_r, f"{scene_key}/{arrow_key}",
            scale=scale, exact=exact, duration=duration, hold=hold, **kw,
        )

    # ─── 键盘 ──────────────────────────────────────────────

    def press(self, key: str, wait: str | None = "step_interval"):
        """模拟一次完整按键（down + up），默认跟随 step_interval 等待。

        Args:
            key: 按键名称（如 "ESC"、"B"、"X"），后端内部自动 normalize。
            wait: 按键后的命名等待参数，默认 "step_interval"。
                  传 None 表示不等待。
        """
        logger.debug(f"press: {key}")
        require_engine(self, "按键原语").press_key(key)
        if wait is not None:
            self.wait_delay(wait)

    # ─── 等待 ──────────────────────────────────────────────

    def wait_delay(self, delay_name: str):
        """按命名等待参数等待（可被停止请求打断）

        参数在配置管理「等待参数」页维护（app.yaml delay_params），
        按 key 查找，在定义的范围内随机取值。
        """
        param = self._delay_params.get(delay_name)
        if param is None:
            raise ValueError(
                f"未知的等待参数: {delay_name}，请先在配置管理→等待参数中定义"
            )
        rng = self._rng or random
        actual = rng.uniform(*param.range)
        logger.debug(f"等待 {delay_name} = {actual:.2f}s")
        self.wait_seconds(actual)

    def wait_seconds(self, seconds: float):
        """高精度固定等待（可被暂停或停止请求打断）。"""
        logger.debug(f"等待 {seconds}s")
        completed = precise_wait(
            seconds,
            stop_check=self._stop_check,
            clock=getattr(self, "runtime_clock", None),
            # _ActionMixin is also used by a few lightweight adapters that do
            # not inherit BaseWorkflow.  They still get precise, stoppable
            # waits without being forced to implement pause support.
            pause_check=getattr(self, "_wait_if_paused", None),
        )
        if not completed:
            logger.info("等待期间收到停止请求，提前结束")

    def wait_stable(self, timeout: float | str, threshold: float = 0.02,
                    interval: float = 0.3, stable_duration: float = 0.5,
                    least: float = 0.5, crop_box: dict | None = None,
                    *, _clock=None, _sleep=None):
        """等待画面稳定（连续截图对比）

        每 interval 秒截图一次，相邻两帧的像素差异率低于 threshold 时
        视为「画面没变」。连续稳定时长达到 stable_duration 秒后返回。
        interval 会被抬到截图后端自身的限流间隔之上（Android 无障碍通道），
        PC 后端不限频，取值保持原样。

        crop_box: 像素裁剪框 {'x', 'y', 'w', 'h'}，只对指定区域做 diff 对比。
        用于半屏 UI + 半屏动画场景，避免游戏画面动画干扰稳定检测。
        为 None 时检测全画面（向后兼容）。

        timeout 是等待预算而非硬性断言：预算内未稳定时记录警告并继续
        执行（游戏画面常有持续动画，永远达不到阈值是常态，不应终止流程）。
        实际书写时建议把 timeout 设得宽裕些，至少不会比固定等待差。

        timeout 可以是数值（秒）或命名延迟参数名（如 "page_refresh"），
        命名参数从 delay_params 配置取范围中值。

        least 参数：点击后至少等待这么久再开始稳定检测。
        防止转场动画未开始就被误判为「画面已稳定」。

        与 wait_seconds 相同，期间持续检查停止标志。
        """
        import cv2

        clock = getattr(self, "runtime_clock", None)
        _clock = _clock or (clock.monotonic if clock is not None else time.monotonic)
        _sleep = _sleep or (clock.sleep if clock is not None else time.sleep)

        # 命名延迟参数：取范围中值
        if isinstance(timeout, str):
            delay_param = self._delay_params.get(timeout)
            if delay_param is None:
                raise ValueError(
                    f"wait stable: 等待参数 @{timeout} 未定义"
                )
            lo, hi = delay_param.range
            timeout_val = (lo + hi) / 2.0
        else:
            timeout_val = float(timeout)

        # 采样间隔不得低于截图后端自身的限流间隔：Android 无障碍 takeScreenshot
        # 在框架侧按 <=333ms 判定「间隔过短」，0.3s 的默认值正好踩在线上。
        # PC 后端声明 0（不限频），取 max 后行为不变。
        interval = max(interval, getattr(self._capture, "min_capture_interval", 0.0))

        start_time = _clock()
        deadline = start_time + max(0.0, timeout_val)
        least_until = start_time + max(0.0, least)
        prev = None
        stable_since = None

        while _clock() < deadline:
            if self._stop_check():
                logger.debug("wait stable: 收到停止请求，提前结束")
                return

            # 稳定检测是临时采样，不覆盖识别依据，也不分配诊断帧序号。
            img = capture_for_run(self._capture)
            if img is None:
                _sleep(interval)
                continue

            # 区域限定：裁剪到指定区域后再做 diff 对比
            if crop_box is not None:
                x, y, w, h = crop_box["x"], crop_box["y"], crop_box["w"], crop_box["h"]
                ih, iw = img.shape[:2]
                x1, y1 = max(0, min(x, iw)), max(0, min(y, ih))
                x2, y2 = max(0, min(x + w, iw)), max(0, min(y + h, ih))
                if x2 <= x1 or y2 <= y1:
                    # 裁剪区域无效，回退到全画面
                    pass
                else:
                    img = img[y1:y2, x1:x2]

            # least 期间：只截图建立基准，不判断稳定
            if prev is not None and prev.shape != img.shape:
                # 横竖屏切换（例如游戏退出/重启）不是稳定画面，重新建立基准。
                stable_since = None
                prev = None
                logger.debug("wait stable: 截图尺寸变化，重建稳定基准")
            if prev is not None and _clock() >= least_until:
                diff = float(cv2.absdiff(prev, img).mean()) / 255.0
                if diff < threshold:
                    if stable_since is None:
                        stable_since = _clock()
                        logger.debug(f"wait stable: 差异 {diff:.4f} < {threshold}，开始计时")
                    elif _clock() - stable_since >= stable_duration:
                        elapsed = _clock() - start_time
                        logger.debug(f"wait stable: 画面已稳定 {elapsed:.1f}s (差异 {diff:.4f})")
                        return
                else:
                    if stable_since is not None:
                        logger.debug(f"wait stable: 差异 {diff:.4f} >= {threshold}，重置")
                    stable_since = None

            prev = img.copy()
            remaining = deadline - _clock()
            _sleep(min(interval, max(0.0, remaining)))

        elapsed = _clock() - start_time
        logger.warning(
            f"wait stable: 画面在 {elapsed:.1f}s 内未稳定（差异阈值 {threshold}），继续执行"
        )
