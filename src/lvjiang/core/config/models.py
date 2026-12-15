"""配置数据模型

定义配置的结构化类型（dataclass），供 SessionStore / ConfigResolver 读写时使用。
不用 pydantic：它的 v2 核心是 Rust 扩展（pydantic-core），安卓设备端（Chaquopy）
无法安装；本模块只需要默认值 + 少量范围校验 + 嵌套 dict 转换，__post_init__
足以覆盖，桌面端与设备端共用同一份实现。
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any

from .localized import resolve_localized


def _pair(value: Any) -> tuple[float, float]:
    """list/tuple → (float, float)（JSON 反序列化出 list，统一成 tuple）"""
    lo, hi = value
    return (float(lo), float(hi))


@dataclass
class DelayParam:
    """单个命名延迟参数（配置管理「等待参数」页维护，供 wait_delay / DSL wait 按 key 引用）"""
    label: str = ""                                 # 显示名称
    range: tuple[float, float] = (1.0, 1.0)         # 等待范围（秒）

    def __post_init__(self):
        self.range = _pair(self.range)


@dataclass
class InputSimConfig:
    """输入参数（引擎级点击/移动/抖动与越界处理，InputBackend 各子类与引擎坐标钳位使用）"""
    before_click_wait: tuple[float, float] = (0.1, 0.3)   # 点击前延迟范围（模拟反应时间）
    after_click_wait: tuple[float, float] = (0.1, 0.2)    # 点击后延迟范围
    mouse_move_duration: tuple[float, float] = (0.3, 0.6) # 鼠标移动时长范围
    click_random_offset: int = 3                           # 坐标随机偏移像素
    # 未单独标定 click_rect 时，落点框从区域中心向四边延伸的比例。
    # 0.25 → 落点框为区域中间的一半。配置名为兼容存量配置而保留，实际的
    # 默认框统一由 layout_models.effective_click_rect 派生。
    region_jitter_ratio: float = 0.25
    # 引擎算出的屏幕坐标跑到画面外时怎么办。默认报错结束：越界说明脚本的
    # 位移参数与当前面板几何不匹配，静默截断会悄悄缩短位移——脚本以为滚了
    # 两行，实际只滚了一行，而且没有任何地方会提示。
    #
    # 开启后引擎自行截断到画面边界并记一条 warning。设备端（无障碍手势）对
    # 负坐标是硬拒绝（Path bounds must not be negative），而桌面与 adb shell
    # input 会静默接受，所以这个判定必须放在引擎层，不能指望后端。
    clamp_out_of_bounds: bool = False

    def __post_init__(self):
        self.before_click_wait = _pair(self.before_click_wait)
        self.after_click_wait = _pair(self.after_click_wait)
        self.mouse_move_duration = _pair(self.mouse_move_duration)
        self.click_random_offset = int(self.click_random_offset)
        self.region_jitter_ratio = float(self.region_jitter_ratio)
        self.clamp_out_of_bounds = bool(self.clamp_out_of_bounds)
        if not (0 <= self.region_jitter_ratio < 0.5):
            raise ValueError(
                f"region_jitter_ratio 必须在 [0, 0.5) 内: {self.region_jitter_ratio}")


def parse_delay_params(raw: dict | None) -> dict[str, DelayParam]:
    """dict → {key: DelayParam}（YAML/JSON 载入与测试直接传 dict 统一处理）

    ``label`` 允许是纯字符串（用户自建参数）或按语言取值的映射（随包分发的
    系统参数）；这里统一解析成当前界面语言的一个字符串，模型里只留 str。
    """
    if not raw:
        return {}
    result: dict[str, DelayParam] = {}
    for key, value in raw.items():
        if isinstance(value, DelayParam):
            result[key] = value
            continue
        if isinstance(value, dict) and "label" in value:
            value = {**value, "label": resolve_localized(value["label"])}
        result[key] = DelayParam(**value)
    return result


@dataclass
class AndroidAppConfig:
    """可控制的应用定义；类名保留用于兼容既有调用方。"""

    package: str = ""                         # Android applicationId
    activity: str = ""                        # 可选 component/activity；空则走 Launcher
    orientation: str = "any"                  # any / landscape / portrait
    platform: str = "android"                 # android / pc
    executable: str = ""                      # PC 可执行文件路径
    arguments: list[str] = field(default_factory=list)
    window_title: str = ""                    # PC 顶层窗口标题特征

    def __post_init__(self):
        self.package = str(self.package or "").strip()
        self.activity = str(self.activity or "").strip()
        platform = str(self.platform or "android").strip().lower()
        self.platform = platform if platform in {"android", "pc", "both"} else "android"
        self.executable = str(self.executable or "").strip()
        self.arguments = [str(value) for value in (self.arguments or [])]
        self.window_title = str(self.window_title or "").strip()
        orientation = str(self.orientation or "any").strip().lower()
        self.orientation = orientation if orientation in {
            "any", "landscape", "portrait",
        } else "any"


def parse_android_apps(raw: dict | None) -> dict[str, AndroidAppConfig]:
    """dict → {应用别名: AndroidAppConfig}。"""
    if not raw:
        return {}
    result: dict[str, AndroidAppConfig] = {}
    for key, value in raw.items():
        if isinstance(value, AndroidAppConfig):
            result[str(key)] = value
            continue
        if not isinstance(value, dict):
            continue
        raw_android = value.get("android")
        raw_windows = value.get("windows")
        android: dict = raw_android if isinstance(raw_android, dict) else {}
        windows: dict = raw_windows if isinstance(raw_windows, dict) else {}
        if android or windows:
            value = {
                "package": android.get("package", ""),
                "activity": android.get("activity", ""),
                "orientation": android.get("orientation", "any"),
                "executable": windows.get("executable", ""),
                "arguments": windows.get("arguments", []),
                "window_title": windows.get("window_title", ""),
                "platform": "both",
            }
        result[str(key)] = AndroidAppConfig(**value)
    return result


@dataclass
class ReferenceGridConfig:
    """参考图批量切割的默认网格参数。"""
    rows: int = 3      # 默认行数（≥ 1）
    cols: int = 6      # 默认列数（≥ 1）
    gap: int = 0       # 默认间隔(px)（≥ 0）
    height: int = 122  # 默认单cell高度(px)（≥ 1）
    width: int = 122   # 默认单cell宽度(px)（≥ 1）

    def __post_init__(self):
        for name, minimum in (("rows", 1), ("cols", 1), ("gap", 0),
                              ("height", 1), ("width", 1)):
            value = int(getattr(self, name))
            if value < minimum:
                raise ValueError(f"reference_grid.{name} 必须 ≥ {minimum}: {value}")
            setattr(self, name, value)


_VALID_HOTKEYS = {f"F{i}" for i in range(8, 13)}
_HOTKEY_MODIFIERS = {"alt": "Alt", "ctrl": "Ctrl", "control": "Ctrl", "shift": "Shift"}


def normalize_hotkey(value: str, default: str) -> str:
    """把热键文本规范成 ``F9`` / ``Alt+F8`` 形式，非法值回退默认键位。

    修饰键顺序统一为 Alt → Ctrl → Shift，主键必须落在 F8~F12：F1~F4 归菜单、
    F5~F7 归插件、F8~F12 才是系统级全局热键——让菜单键与全局热键各占一段，
    两条注册路径就不会抢同一个裸键。
    """
    text = str(value or "").replace(" ", "").strip()
    if not text:
        return default
    parts = [p for p in text.split("+") if p]
    if len(parts) < 2:
        key = parts[0].upper() if parts else ""
        return key if key in _VALID_HOTKEYS else default
    *raw_mods, key = parts
    key = key.upper()
    if key not in _VALID_HOTKEYS:
        return default
    mods: list[str] = []
    for raw in raw_mods:
        name = _HOTKEY_MODIFIERS.get(raw.lower())
        # 未知修饰键或重复修饰键都视为配置错误，整条回退默认值
        if name is None or name in mods:
            return default
        mods.append(name)
    order = {"Alt": 0, "Ctrl": 1, "Shift": 2}
    mods.sort(key=lambda m: order[m])
    return "+".join([*mods, key])


@dataclass
class HotkeyConfig:
    """全局热键的按键位配置（配置管理「热键设置」页维护）。

    字段名是固定的"动作"语义，值是当前绑定的按键（主键限 F8~F12，可带
    Alt/Ctrl/Shift 修饰）；改动写入 session.json 的 settings.hotkeys 节点，
    保存后由主窗口重建系统热键注册并立即生效。
    """
    start: str = "F9"    # 开始执行工作流
    pause: str = "F11"   # 暂停 / 恢复
    stop: str = "F10"    # 停止 / 结束
    record: str = "F12"  # 脚本录制；仅在脚本编辑工作台打开期间临时全局注册
    # 最小化到状态栏 / 唤回主界面：托盘图标属于系统通知区域，可能根本不显示，
    # 这个热键是窗口隐藏之后唯一不依赖系统界面的恢复通道。默认 Alt+F8——带修饰键
    # 不会与游戏/输入法的裸 F 键抢，仍在 F8~F12 这段全局热键区间内。
    toggle_window: str = "Alt+F8"

    def __post_init__(self):
        defaults = {
            "start": "F9", "pause": "F11", "stop": "F10", "record": "F12",
            "toggle_window": "Alt+F8",
        }
        for name, default in defaults.items():
            setattr(self, name, normalize_hotkey(getattr(self, name), default))
        # session.json 可能被手工编辑；重复键会在构造监听
        # 字典时覆盖其中一个动作，因此整组回退到唯一的默认组合。
        values = [getattr(self, name) for name in defaults]
        if len(set(values)) != len(values):
            for name, default in defaults.items():
                setattr(self, name, default)


@dataclass
class NetworkConfig:
    """四条联网行为的用户开关（session.json settings.network）。

    公告/更新/在线配置是给用户的服务，统计是用户给项目的贡献——分开存放，
    ``offline`` 是总闸，勾上后其余各项在 UI 上置灰但不清空其值，
    再关掉离线模式时恢复各自原有状态。

    ``remote_config`` 默认**开**，与统计的"默认关 + 首启询问"相反：统计是
    把数据传出去，在线配置是把修复拿回来（布局坐标跑偏这类问题在下次启动时
    装上）。但同样必须能一键关掉。
    """
    offline: bool = False
    announcement: bool = True
    update: bool = True
    telemetry: bool = False  # 默认关；首启同意弹窗同意后才置 True
    remote_config: bool = True
    #: 首启弹窗里用户做过的选择与时间（""=从未问过 / granted / denied）。
    #: 必须与布尔开关分开存：只有它能把"从未问过"和"拒绝过"区分开，否则
    #: 每次启动都会再问一遍；它属于「网络与隐私」里的用户选择，因此和开关
    #: 同节点，开关整份回写时也不会把它丢掉。
    consent: str = ""
    consent_at: str = ""

    def __post_init__(self):
        for f in fields(self):
            if f.name in ("consent", "consent_at"):
                setattr(self, f.name, str(getattr(self, f.name) or ""))
                continue
            setattr(self, f.name, bool(getattr(self, f.name)))


@dataclass
class FontSizeConfig:
    """用户页面内容字号（session.json settings.font_sizes）。

    0 表示沿用 Qt/系统默认字号，用户一旦在配置页保存就会落下
    8~24 之间的明确值。这样新增功能不会在未操作时改变现有界面。
    """

    user_overview: int = 0
    user_info: int = 0

    def __post_init__(self):
        for name in ("user_overview", "user_info"):
            try:
                value = int(getattr(self, name))
            except (TypeError, ValueError):
                value = 0
            setattr(self, name, value if value == 0 or 8 <= value <= 24 else 0)


def _from_known(cls, raw: dict):
    """按 dataclass 的字段名过滤后构造，忽略未知键。

    字段名**从 dataclass 自身取**，不另写一份白名单：session.json 里可能
    存着旧版本/其他模块写入的键，直接展开会 TypeError；但白名单一旦手写，
    加了新字段忘记同步就会把用户存下的值静默丢掉、回退成默认值——
    `network.remote_config` 就这么漏过一次（用户关掉在线配置，重启又自己
    打开了），所以这里不再给漂移留机会。
    """
    known = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in raw.items() if k in known})


@dataclass
class AndroidRecoveryConfig:
    """本机 Android 连接恢复策略，执行开始时固定。

    ``auto_start_shizuku`` 与连接恢复同属「连接端侧执行时对设备做的准备」：
    手机重启后 Shizuku 服务进程会死亡，需要重启游戏的任务依赖它，所以连接前
    按该开关检测并启动一次（详见 ``core/android/shizuku.py``）。
    """

    allow_adb_fallback: bool = True
    auto_start_shizuku: bool = False
    agent_attempts: int = 5
    adb_attempts: int = 5
    #: 建立流式传输的尝试次数；首次连接与断连后的自动恢复共用同一个数。
    stream_attempts: int = 5
    retry_interval: float = 2.0
    #: ADB server 监听端口；默认 5037（标准端口）。改为其他端口（如 5038）可隔离第三方手机助手对 5037 的抢杀。
    adb_server_port: int = 5037
    #: 短点击被系统取消后是否原地再点。默认关：真机很少碰上，模拟器卡住时重试也没用。
    gesture_cancel_retry: bool = False
    #: 第一次被取消之后再点的次数。
    gesture_cancel_attempts: int = 3
    #: 等待参数名（如 step_interval）或秒数。取消勾选后界面隐藏，值仍保留。
    gesture_cancel_interval: str = "step_interval"

    def __post_init__(self):
        self.allow_adb_fallback = bool(self.allow_adb_fallback)
        self.auto_start_shizuku = bool(self.auto_start_shizuku)
        self.agent_attempts = max(1, min(10, int(self.agent_attempts)))
        self.adb_attempts = max(1, min(10, int(self.adb_attempts)))
        self.stream_attempts = max(1, min(10, int(self.stream_attempts)))
        self.retry_interval = max(0.0, min(30.0, float(self.retry_interval)))
        self.adb_server_port = max(1024, min(65535, int(self.adb_server_port)))
        self.gesture_cancel_retry = bool(self.gesture_cancel_retry)
        self.gesture_cancel_attempts = max(1, min(10, int(self.gesture_cancel_attempts)))
        text = str(self.gesture_cancel_interval).strip() or "step_interval"
        try:
            seconds = float(text)
        except ValueError:
            self.gesture_cancel_interval = text
        else:
            self.gesture_cancel_interval = f"{max(0.0, min(30.0, seconds)):g}"


@dataclass
class UserConfig:
    """用户配置（代码默认值 + session.json / app.yaml 覆盖，只读）

    settings 来自 config/session/session.json（纯运行态）；
    输入模拟 input_sim + 延迟参数 delay_params 来自 config/**/app.yaml
    （system 系统默认 ← local 用户覆盖，随版本分发，见 core.config）。
    """
    language: str = "zh_CN"                  # 界面语言（zh_CN / en_US / auto）
    theme: str = "light"                     # 界面主题（light / paper / dark）
    android_capture_method: str = "scrcpy"  # scrcpy / scrcpy_eco / screencap
    android_input_method: str = "adb"       # adb / device_gesture（Beta，需 App）
    android_recovery: AndroidRecoveryConfig = field(default_factory=AndroidRecoveryConfig)
    desktop_window_title: str = ""         # 桌面模式投屏窗口标题关键字
    desktop_background_input: bool = True  # 桌面模式是否启用后台输入（PostMessage）
    # 桌面截图默认走后台截图（WGC，窗口被遮挡也能截）。默认关：mss 更快更稳，
    # 且后台截图依赖后台输入——前台输入要求窗口本来就在前台，配它没有意义。
    # 窗口最小化时两者都拿不到画面。
    desktop_background_capture: bool = False
    input_sim: InputSimConfig = field(default_factory=InputSimConfig)     # 输入模拟
    delay_params: dict[str, DelayParam] = field(default_factory=dict)     # 命名延迟参数
    android_apps: dict[str, AndroidAppConfig] = field(default_factory=dict)  # 应用注册表（兼容字段名）
    hotkeys: HotkeyConfig = field(default_factory=HotkeyConfig)           # 全局热键按键位
    #: 菜单快捷键覆盖：{稳定 action id: "F1" / "Alt+M" / ""（不绑定）}。
    #: 只存用户改过的项；缺省项按 :mod:`lvjiang.ui.menu_shortcuts` 的默认值。
    menu_shortcuts: dict[str, str] = field(default_factory=dict)
    network: NetworkConfig = field(default_factory=NetworkConfig)         # 联网行为开关
    font_sizes: FontSizeConfig = field(default_factory=FontSizeConfig)    # 用户页面内容字号

    def __post_init__(self):
        if self.theme not in {"light", "paper", "dark"}:
            self.theme = "light"
        if self.android_capture_method not in {"scrcpy", "scrcpy_eco", "screencap"}:
            self.android_capture_method = "scrcpy"
        if self.android_input_method not in {"adb", "device_gesture"}:
            self.android_input_method = "adb"
        if isinstance(self.input_sim, dict):
            self.input_sim = InputSimConfig(**self.input_sim)
        if isinstance(self.android_recovery, dict):
            self.android_recovery = _from_known(AndroidRecoveryConfig, self.android_recovery)
        if isinstance(self.hotkeys, dict):
            self.hotkeys = _from_known(HotkeyConfig, self.hotkeys)
        if isinstance(self.network, dict):
            self.network = _from_known(NetworkConfig, self.network)
        if isinstance(self.font_sizes, dict):
            self.font_sizes = _from_known(FontSizeConfig, self.font_sizes)
        self.delay_params = parse_delay_params(self.delay_params)
        self.android_apps = parse_android_apps(self.android_apps)
        # 菜单快捷键只做形状裁剪：键位是否合法（区间、保留组合、重复）由
        # core.config.menu_shortcuts 校验，加载期不静默改写用户的配置。
        self.menu_shortcuts = {
            str(key): str(value).strip()
            for key, value in (self.menu_shortcuts or {}).items()
            if isinstance(key, str) and key and isinstance(value, str)
        }
