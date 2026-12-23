"""设备端输入后端

两条通道：
  A11yInput   主通道，无障碍 dispatchGesture
  ShellInput  可选通道，input tap/swipe 经 Shizuku（命令与 PC 端 AdbInput 同源）

主通道选无障碍而不是 Shizuku：后者必须由 adb 引导启动，手机重启一次就失效，
要用户重新配对无线调试；无障碍开关开一次即长期有效。

继承 InputBackend：config.py 已去 pydantic（dataclass 实现），基类与 InputSimConfig
在设备端可直接导入，延迟/拟人化参数由 InputSimConfig 统一注入，与 PC 端同源。
"""

import random
import time
from collections.abc import Callable
from typing import Any

from ...core.config import InputSimConfig
from ...core.input.base import InputBackend, InputBackendKind
from ...core.input.gesture_cancel import (
    is_gesture_cancelled_reason,
    retry_budget,
    sample_retry_interval,
    wait_retry_gap,
)
from . import a11y, shell


class _GestureInput(InputBackend):
    """点击/拖拽的共同逻辑

    随机偏移、前后延迟、拖拽时长换算这些是与通道无关的策略，两条通道必须表现
    一致，否则换通道会连带改变操作节奏。子类只实现 _tap / _swipe 两个原语。
    """

    #: 日志前缀，用于在报告里区分实际走的哪条通道
    name = "_GestureInput"

    def __init__(self, input_sim: InputSimConfig | None = None):
        # 供 run_control 访问：设备端无窗口概念，与 AdbInput 取同样的恒定值
        self.background_mode = True
        self.target_hwnd = None

        self.geometry_check: Callable[[], None] | None = None
        self._gesture_retry_policy: Any = None
        self._inject_input_sim(self, input_sim)

    def bind_gesture_retry(self, policy: Any) -> None:
        """挂上本次任务冻结的手势打断重试设置。"""
        self._gesture_retry_policy = policy

    def _tap(self, x: int, y: int) -> None:
        raise NotImplementedError

    def _swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        raise NotImplementedError

    def _long_press(self, x: int, y: int, duration_ms: int) -> None:
        self._swipe(x, y, x, y, duration_ms)

    def click_screen(self, screen_x: int, screen_y: int, poi_name: str = "",
                     *, pre_delay=None, post_delay=None, button: str = "left",
                     hold: float | None = None,
                     random_offset: bool = True):
        """点击设备坐标（带随机偏移 + before/after 延迟）

        触屏没有鼠标键概念，非 left 时按普通点击处理并打印提示。
        """
        if button != "left":
            print(f"[{self.name}] 设备端输入不支持 {button} 键，按普通点击处理")
        radius = self.click_random_offset if random_offset else 0
        sx = screen_x + random.randint(-radius, radius)
        sy = screen_y + random.randint(-radius, radius)

        _pre = pre_delay if pre_delay is not None else self.before_click_wait
        time.sleep(random.uniform(*_pre))
        label = f"({poi_name})" if poi_name else ""
        if hold is None:
            print(f"[{self.name}] 点击 {label}: ({sx},{sy})")
            self._tap(sx, sy)
        else:
            duration_ms = max(1, int(hold * 1000))
            print(f"[{self.name}] 长按 {label}: ({sx},{sy}) {duration_ms}ms")
            self._long_press(sx, sy, duration_ms)
        _post = post_delay if post_delay is not None else self.after_click_wait
        time.sleep(random.uniform(*_post))

    def place_screen(self, screen_x: int, screen_y: int, poi_name: str = ""):
        """设备端不支持鼠标放置，空操作。"""
        print(f"[{self.name}] place 指令无效：设备端输入后端不支持鼠标放置")

    def move_screen(
        self, screen_x: int, screen_y: int, poi_name: str = "",
        duration: float | None = None,
    ):
        """设备端不支持鼠标移动，空操作"""
        print(f"[{self.name}] move 指令无效：设备端输入后端不支持鼠标移动")

    def move_relative(
        self, delta_x: int, delta_y: int, poi_name: str = "",
        duration: float | None = None,
    ):
        print(f"[{self.name}] move by 指令无效：设备端输入后端不支持鼠标移动")

    def scroll_screen(
        self,
        screen_x: int,
        screen_y: int,
        direction: str = "down",
        amount: int = 1,
        poi_name: str = "",
        *,
        interval: float | None = None,
    ):
        """设备端不支持鼠标滚轮，空操作"""
        print(f"[{self.name}] scroll 指令无效：设备端输入后端不支持鼠标滚轮")

    def drag_screen(
        self,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        poi_name: str = "",
        duration: float | tuple[float, float] | None = None,
        hold: float | None = None,
        *, pre_delay=None, post_delay=None,
    ):
        """从起点拖拽到终点（随机化移动时长），到达后可按住 hold 秒再抬起

        语义是「推到位后停住」。怎么实现由通道决定（_drag）：无障碍通道用两段
        stroke 真正停住；shell input swipe 只能把 hold 合并进总时长（手指沿路径
        匀速滑完），推摇杆类场景请用无障碍通道。
        """
        if duration is None:
            move_dur = random.uniform(*self.mouse_move_duration)
        elif isinstance(duration, tuple):
            move_dur = random.uniform(*duration)
        else:
            move_dur = float(duration)

        move_ms = int(move_dur * 1000)
        hold_ms = int(float(hold) * 1000) if hold and hold > 0 else 0

        _pre = pre_delay if pre_delay is not None else self.before_click_wait
        time.sleep(random.uniform(*_pre))
        hold_info = f" + hold {hold_ms}ms" if hold_ms else ""
        print(f"[{self.name}] 拖拽 {poi_name}: ({from_x},{from_y})->({to_x},{to_y}) {move_ms}ms{hold_info}")
        self._drag(from_x, from_y, to_x, to_y, move_ms, hold_ms)
        _post = post_delay if post_delay is not None else self.after_click_wait
        time.sleep(random.uniform(*_post))

    def _drag(self, x1: int, y1: int, x2: int, y2: int, move_ms: int, hold_ms: int) -> None:
        """拖拽原语的缺省实现：hold 合并进 swipe 总时长（与 PC 端 AdbInput 同一套处理）"""
        self._swipe(x1, y1, x2, y2, move_ms + hold_ms)

    #: 设备端能表达的"按键"只有系统全局动作。键名沿用桌面键名表（press 指令先经
    #: normalize_key 校验），所以同一份 .wf 在 PC 上是 Escape、在设备上是 Android BACK——
    #: 游戏里两者语义都是"返回/关闭当前层"。
    _GLOBAL_KEYS = ("ESC", "HOME")

    def _global_key(self, key: str) -> bool:
        raise NotImplementedError

    def key_down(self, key: str) -> None:
        """ESC → 系统 BACK，HOME → 系统 HOME；其余键设备端无法表达"""
        if key in self._GLOBAL_KEYS:
            if not self._global_key(key):
                print(f"[{self.name}] 全局动作 {key} 未成功（无障碍开关未开？）")
            return
        raise NotImplementedError(f"设备端输入后端不支持按键 {key}（仅 ESC/HOME）")

    def key_up(self, key: str) -> None:
        """全局动作在 key_down 时已完成，抬起无事可做"""
        if key in self._GLOBAL_KEYS:
            return
        raise NotImplementedError(f"设备端输入后端不支持按键 {key}（仅 ESC/HOME）")


class A11yInput(_GestureInput):
    """基于无障碍 dispatchGesture 的输入后端（主通道）

    与 shell 的 input 命令有一处本质差别：dispatchGesture 是同步等回调的，
    手势真正落地后才返回，所以紧接着截图不会截到「还没生效」的画面。
    """

    name = "A11yInput"
    kind = InputBackendKind.A11Y

    # 失败原因由桥接层给出，不在这里猜「无障碍开关未开？」：实际来源有四种，
    # 猜错一次就会把排查引到完全无关的方向。

    def _tap(self, x: int, y: int) -> None:
        if self.geometry_check is not None:
            self.geometry_check()
        budget = retry_budget(self._gesture_retry_policy)
        attempt = 0
        while True:
            reason = a11y.tap(x, y)
            if not reason:
                return
            if is_gesture_cancelled_reason(reason) and attempt < budget:
                attempt += 1
                interval = getattr(
                    self._gesture_retry_policy, "gesture_cancel_interval", "step_interval")
                seconds = sample_retry_interval(
                    str(interval), getattr(self, "_delay_params", None))
                print(
                    f"[{self.name}] 点击被系统取消，{seconds:.2f}s 后重试 "
                    f"{attempt}/{budget}"
                )
                if not wait_retry_gap(
                    seconds,
                    stop_check=self.stop_check,
                    pause_check=getattr(self, "_pause_check", None),
                ):
                    return
                continue
            print(f"[{self.name}] 点击未成功：{reason}")
            return

    def _swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        if self.geometry_check is not None:
            self.geometry_check()
        if reason := a11y.swipe(x1, y1, x2, y2, duration_ms):
            print(f"[{self.name}] 拖拽未成功：{reason}")

    def _long_press(self, x: int, y: int, duration_ms: int) -> None:
        if self.geometry_check is not None:
            self.geometry_check()
        if reason := a11y.long_press(x, y, duration_ms):
            print(f"[{self.name}] 长按未成功：{reason}")

    def _drag(self, x1: int, y1: int, x2: int, y2: int, move_ms: int, hold_ms: int) -> None:
        """带 hold 时走两段 stroke 真正停住；无 hold 退化为普通 swipe"""
        if hold_ms <= 0:
            self._swipe(x1, y1, x2, y2, move_ms)
            return
        if self.geometry_check is not None:
            self.geometry_check()
        if reason := a11y.hold_move(x1, y1, x2, y2, move_ms, hold_ms):
            print(f"[{self.name}] 推住未成功：{reason}")

    def _global_key(self, key: str) -> bool:
        return a11y.back() if key == "ESC" else a11y.home()

    # ─── 输入时间线 ───────────────────────────────────────
    #: 只落地触点类步骤，与 PC 远程控手机的 AgentInput 一致：安卓侧按键是一次性的，
    #: `press hold` 在任何 Android 路径都不可能真正保持。
    timeline_kinds = frozenset({"touch"})

    def run_timeline(self, steps) -> None:
        """整块编译成一次多 stroke 手势下发（同属一个 GestureDescription 才是真并发）。

        坐标原样交给 A11yBridge，由原生侧 ScreenMap 做截图空间到输入空间的映射，
        与 tap / swipe 同一条路；不加随机偏移，与 AgentInput.run_timeline 一致。
        失败直接抛出：时间线整组原子，没落地还继续往下跑，后面的步骤就建立在
        错误的角色状态上。多路手势被取消时手指可能已经动过，也不做重试。
        """
        from ...core.input.timeline import validate_timeline

        self.check_timeline_kinds(steps)
        validate_timeline(steps, touch=True)
        if self.geometry_check is not None:
            self.geometry_check()
        strokes = [
            (
                int(round(step.offset * 1000)),
                int(round(step.move * 1000)),
                int(round(step.hold * 1000)),
                int(step.x1), int(step.y1), int(step.x2), int(step.y2),
            )
            for step in steps
        ]
        if reason := a11y.timeline(strokes):
            raise RuntimeError(f"时间线未成功：{reason}")


class ShellInput(_GestureInput):
    """基于 ShellBridge input 的输入后端（可选通道）

    hold 只能合并进 swipe 总时长（input swipe 无法"停住"），推摇杆请用 A11yInput。
    """

    name = "ShellInput"
    kind = InputBackendKind.SHELL

    def _global_key(self, key: str) -> bool:
        return shell.key_event(4 if key == "ESC" else 3)

    def _tap(self, x: int, y: int) -> None:
        shell.tap(x, y)

    def _swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        shell.swipe(x1, y1, x2, y2, duration_ms)
