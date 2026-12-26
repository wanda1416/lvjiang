"""输入后端抽象基类

定义所有输入后端（SendInput / PostMessage / ADB shell input）的统一公开面。
工作流与上层代码仅依赖此抽象，不感知具体实现。

子类职责：
- SendInputInput：移动真实光标，需窗口在前台
- PostMessageInput：向目标窗口投递鼠标消息，不移动光标
- AdbInput：通过 adb shell input 命令注入触摸事件
"""

from abc import ABC, abstractmethod
from collections.abc import Callable
from enum import Enum

from ..config import InputSimConfig
from .timeline import TimelineStep


class TimelineUnsupported(RuntimeError):
    """当前输入通道无法落地这条时间线。

    单独一个类型，方便上层把它转成面向用户的改写建议——而不是当成后端故障。
    """



class InputTransportError(RuntimeError):
    """输入或设备连接传输层错误基类（平台无关）。

    具体平台实现（如 Android 代理传输异常、ADB 连接异常）继承此类，
    供通用工作流引擎在不依赖具体平台实现的前提下识别传输中断。
    """

class InputBackendKind(str, Enum):
    """输入后端的稳定身份；通用层不得通过具体实现类判断运行模式。"""

    UNKNOWN = "unknown"
    SEND = "send"
    POST = "post"
    ADB = "adb"
    AGENT = "agent"
    A11Y = "a11y"
    SHELL = "shell"

    @property
    def is_device(self) -> bool:
        return self in {
            InputBackendKind.ADB,
            InputBackendKind.AGENT,
            InputBackendKind.A11Y,
            InputBackendKind.SHELL,
        }


class InputBackend(ABC):
    """输入后端抽象基类

    公开接口：
    - click_screen(x, y, poi_name)：点击屏幕/设备坐标
    - place_screen(x, y, poi_name)：直接设置鼠标位置（不产生移动过程）
    - move_screen(x, y, poi_name, duration)：产生鼠标移动并到达屏幕坐标
    - move_relative(dx, dy, poi_name, duration)：产生有符号的相对鼠标位移
    - drag_screen(from_x, from_y, to_x, to_y, ...)：从起点拖拽到终点
    - key_down(key)：按下按键（仅 keydown，不释放）
    - key_up(key)：释放按键
    - paste_text(text)：粘贴字符串（支持的桌面后端通过剪贴板 + Ctrl+V）

    兼容属性（供 run_control 访问）：
    - background_mode: bool（ADB 恒 True）
    - target_hwnd: int | None（ADB 恒 None）

    延迟/抖动参数（由 InputSimConfig 注入，所有子类共享）：
    - before_click_wait / after_click_wait：点击前后延迟范围
    - mouse_move_duration：鼠标/触摸移动时长范围
    - click_random_offset：坐标随机偏移像素
    - region_jitter_ratio：未标定 Region 的默认点击范围半径比例
    """

    kind = InputBackendKind.UNKNOWN

    # ─── 延迟/抖动参数（子类 __init__ 由 InputSimConfig 注入）──────────
    before_click_wait: tuple[float, float]
    after_click_wait: tuple[float, float]
    mouse_move_duration: tuple[float, float]
    click_random_offset: int
    region_jitter_ratio: float

    # ─── 兼容属性 ────────────────────────────────────────────────
    background_mode: bool
    target_hwnd: int | None

    #: 停止请求查询，由 WorkflowEngine 在执行前注入。桌面后端在
    #: ``hold`` 期间据此提前释放鼠标键：``click ... hold 30`` 不能让
    #: 停止按钮等 30 秒，也不能把鼠标键留在按下状态。
    #: None 表示不可中断（非引擎驱动的调用）。
    stop_check: "Callable[[], bool] | None" = None

    def bind_delay_params(
        self,
        delay_params: dict | None = None,
        *,
        pause_check: Callable[[], None] | None = None,
    ) -> None:
        """挂上本次任务冻结的等待参数。手势重试间隔按这里的命名等待取值。"""
        self._delay_params = delay_params or {}
        self._pause_check = pause_check

    @abstractmethod
    def click_screen(self, screen_x: int, screen_y: int, poi_name: str = "",
                     *, pre_delay: tuple[float, float] | None = None,
                        post_delay: tuple[float, float] | None = None,
                        button: str = "left",
                        hold: float | None = None,
                        random_offset: bool = True):
        """点击指定坐标（带随机偏移 + before/after 延迟）

        Args:
            pre_delay: 点击前延迟范围。None=使用默认 before_click_wait，(0,0)=不延迟。
            post_delay: 点击后延迟范围。None=使用默认 after_click_wait，(0,0)=不延迟。
            button: 鼠标键，left/right/middle/x1/x2。触屏类后端（ADB/设备端）
                没有非左键的概念，非 left 时忽略该参数、按普通点击处理并记警告。
            hold: 按下后延迟多少秒再释放；None 表示普通点击。
            random_offset: 是否在坐标上叠加后端像素偏移。显式
                click_rect 已经定义最终安全范围，调用时应关闭。
        """

    def mouse_button(self, button: str, pressed: bool) -> None:
        """在当前指针位置发送一个原始鼠标键 down/up 事件。

        这是桌面宏录制回放能力；不具备鼠标概念的后端应明确报错，不能把
        down/up 偷换成一次完整 tap。
        """
        raise NotImplementedError(
            f"{type(self).__name__} 不支持原始鼠标键事件")

    @abstractmethod
    def place_screen(self, screen_x: int, screen_y: int, poi_name: str = ""):
        """直接设置鼠标位置，不产生移动过程。

        SendInput：SetCursorPos 绝对放置系统光标。
        PostMessage：投递一次目标位置 WM_MOUSEMOVE。
        ADB/设备端：不支持。
        """

    @abstractmethod
    def move_screen(
        self,
        screen_x: int,
        screen_y: int,
        poi_name: str = "",
        duration: float | None = None,
    ):
        """通过鼠标移动输入到达指定坐标（不点击）。

        SendInput：根据当前光标位置计算相对位移并分步注入。
        PostMessage：WM_MOUSEMOVE 向目标窗口投递鼠标移动消息。
        ADB：不支持，空操作并记录警告。
        """

    @abstractmethod
    def move_relative(
        self,
        delta_x: int,
        delta_y: int,
        poi_name: str = "",
        duration: float | None = None,
    ):
        """产生相对鼠标位移，不依赖系统光标绝对位置。

        SendInput：逐步注入 MOUSEEVENTF_MOVE 相对位移。
        其他后端：不支持，空操作并记录警告。
        """

    @abstractmethod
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
        """在指定坐标位置滚动鼠标滚轮

        通常与 move_screen 配套使用：先移动光标到目标区域，再执行滚动。

        Args:
            screen_x: 屏幕 x 坐标
            screen_y: 屏幕 y 坐标
            direction: 滚动方向，"up" 或 "down"
            amount: 滚动格数（默认 1）
            poi_name: 日志标签
            interval: 逐格滚动之间的固定间隔（秒）。None 时用后端默认
                随机间隔（桌面 20~50ms）。仅对逐格发送事件的桌面后端
                （SendInput / PostMessage）生效；ADB / 设备端忽略该参数。

        SendInput：MOUSEEVENTF_WHEEL 发送滚轮事件。
        PostMessage：WM_MOUSEWHEEL 向目标窗口投递滚轮消息。
        ADB：用短距离 input swipe 模拟滚动。
        """

    @abstractmethod
    def drag_screen(
        self,
        from_x: int,
        from_y: int,
        to_x: int,
        to_y: int,
        poi_name: str = "",
        duration: float | tuple[float, float] | None = None,
        hold: float | None = None,
        *, pre_delay: tuple[float, float] | None = None,
           post_delay: tuple[float, float] | None = None,
    ):
        """从起点拖拽到终点

        Args:
            duration: 移动时长（秒）。单值固定，二元组则范围内随机。None 使用默认 mouse_move_duration。
            hold: 到达终点后按住不放的时长（秒）。None 表示不按。
            pre_delay: 拖拽前延迟范围。None=使用默认 before_click_wait，(0,0)=不延迟。
            post_delay: 拖拽后延迟范围。None=使用默认 after_click_wait，(0,0)=不延迟。
        """

    # ─── 输入时间线 ────────────────────────────────────────────
    # 并发输入不是所有通道都做得到：桌面按键与鼠标各有独立状态；设备端只有
    # a11y 手势能多路并发（ADB shell input 单指、keyevent 一次性）。所以这里给
    # 默认拒绝而不是抽象方法——子类按自己真能落地的类型覆写，不支持的保持拒绝，
    # 报错里要写清"换什么通道/怎么改写"，不静默降级。
    #: 本后端能落地的时间线步骤类型
    timeline_kinds: frozenset[str] = frozenset()

    def run_timeline(self, steps: "list[TimelineStep]") -> None:
        """按声明的偏移并发执行一组输入。

        子类覆写前要保证：异常路径也必须释放已按下的键/抬起手指，否则角色会
        一直往一个方向走。
        """
        raise TimelineUnsupported(
            f"当前输入通道（{self.kind.value}）不支持输入时间线"
        )

    def check_timeline_kinds(self, steps: "list[TimelineStep]") -> None:
        """子类覆写 run_timeline 时先调它，把不支持的步骤类型挡在下发之前。"""
        unsupported = {s.kind for s in steps} - set(self.timeline_kinds)
        if unsupported:
            raise TimelineUnsupported(
                f"当前输入通道（{self.kind.value}）不支持时间线里的"
                f" {'、'.join(sorted(unsupported))} 类步骤"
            )

    @abstractmethod
    def key_down(self, key: str) -> None:
        """按下按键（仅 keydown，不释放）

        Backend 不负责状态管理，只负责发送。
        key 参数已经是标准化后的键名（由调用方 normalize_key 处理）。
        """

    @abstractmethod
    def key_up(self, key: str) -> None:
        """释放按键

        Backend 不负责状态管理，只负责发送。
        key 参数已经是标准化后的键名。
        """

    def paste_text(self, text: str) -> None:
        """把字符串粘贴到当前输入目标。

        这是可选能力：桌面后端使用系统剪贴板与 Ctrl+V 实现；不具备
        文本输入能力的后端保持默认实现并明确报错。
        """
        raise NotImplementedError(
            f"{type(self).__name__} 不支持粘贴文本")

    @staticmethod
    def _inject_input_sim(instance, input_sim: InputSimConfig | None):
        """工具方法：将 InputSimConfig 的输入模拟参数注入到子类实例

        子类 __init__ 可调用此方法统一注入，避免重复代码。
        """
        cfg = input_sim or InputSimConfig()
        instance.before_click_wait = cfg.before_click_wait
        instance.after_click_wait = cfg.after_click_wait
        instance.mouse_move_duration = cfg.mouse_move_duration
        instance.click_random_offset = cfg.click_random_offset
        instance.region_jitter_ratio = cfg.region_jitter_ratio
