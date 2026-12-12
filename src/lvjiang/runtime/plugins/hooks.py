"""插件钩子数据类定义。

插件通过导出一个 ``AppHooks`` 实例向通用引擎注册自身的扩展点。
引擎在启动时按顺序加载所有注册的插件，并将其声明的 Tab、菜单、
识别器、工作流、内置函数等注入到通用 UI / DSL 引擎中。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from ...core.history.transfer import HistoryChannel


@dataclass(frozen=True)
class TelemetryDisclosure:
    """插件声明的数据用途；通用同意框负责统一呈现和授权。"""

    title: str
    purpose: str
    collected: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()
    schema_names: tuple[str, ...] = ()
    historical_upload_days: int | None = None


@dataclass
class AppHooks:
    """插件向通用引擎注册的钩子集合。"""

    # 稳定机器标识（小写 ASCII，不可翻译），例如 "my_app"
    id: str = ""

    # 必须已按顺序注册的插件 ID；缺失时整个插件拒绝注册。
    requires_app_ids: tuple[str, ...] = ()

    # 插件显示名（例如 "我的插件"）
    name: str = ""

    # 插件注册后、其余扩展装配前执行的轻量启动回调。用于一次性数据迁移等
    # 无 UI 初始化；失败由加载器隔离并记录，不阻断其他插件与主程序启动。
    startup_callbacks: list[Callable[[], None]] = field(default_factory=list)

    # 覆盖主窗口标题（None 表示使用通用默认标题；多插件时后注册者覆盖）
    window_title: str | None = None

    # 左侧 Tab 构建器：[(label, builder), ...]
    # builder 签名：(host: MainWindow) -> QWidget，函数体内延迟 import PyQt6
    left_tab_builders: list[tuple[str, Callable[..., Any]]] = field(default_factory=list)

    # 右侧 Tab 构建器：[(label, builder), ...]，签名同上
    right_tab_builders: list[tuple[str, Callable[..., Any]]] = field(default_factory=list)

    # 批量页动作构建器：builder(host, batch_tab) -> QWidget | None。
    # 返回 None 表示当前不展示；宿主把非空控件放进统一的动作行，无控件时整行隐藏。
    batch_action_builders: list[Callable[..., Any]] = field(default_factory=list)

    # 控制面插件动作：{action_name: handler(payload, *, stop_event, emit) -> dict}。
    # 宿主控制面通过通用 /control/actions/<name> 透传，CLI 不再认识具体领域子命令。
    control_action_handlers: dict[str, Callable[..., dict[str, Any]]] = field(
        default_factory=dict)

    # 菜单栏扩展：[fn(host: MainWindow, menubar: QMenuBar) -> None, ...]
    # 插入位置在「帮助」菜单之前；弹对话框用 host 作 parent
    menu_builders: list[Callable[..., None]] = field(default_factory=list)

    # 主题 QSS 扩展：[fn(theme_tokens) -> str, ...]
    theme_stylesheet_builders: list[Callable[..., str]] = field(default_factory=list)

    # 识别器类列表（实现 lvjiang.core.recognizers 协议的类）
    recognizer_classes: list[type] = field(default_factory=list)

    # 复杂工作流实现注册：{name: "dotted.path.ClassName"}
    workflow_implementations: dict[str, str] = field(default_factory=dict)

    # 内置函数模块路径列表：["lvjiang.apps.<app>.workflows.builtins.equipment", ...]
    builtin_modules: list[str] = field(default_factory=list)

    # Profile 自定义周期模块（导入即调用
    # core.profile.register_profile_period 注册）。Profile 数据全局共享，
    # 这里只扩展周期语义，不创建插件私有的 Profile 实例。
    profile_period_modules: list[str] = field(default_factory=list)

    # 统计事件 schema 模块路径列表（与 builtin_modules 同款「import 即注册」
    # 语义）：["lvjiang.apps.<app>.telemetry.schemas", ...]。core.telemetry
    # 不认识任何插件领域词汇，字段声明由插件自己在这些模块里注册。
    telemetry_modules: list[str] = field(default_factory=list)

    telemetry_disclosures: list[TelemetryDisclosure] = field(default_factory=list)

    # 配置合并策略模块路径列表（同上「import 即注册」语义）：
    # ["lvjiang.apps.<app>.config.merge_policy", ...]。core.config 不认识
    # 任何插件领域词汇，插件私有配置文件（如 <app>/*.yaml）里
    # 哪些列表是登记表、哪些列表的系统条目不可删除，由插件自己在这些模块里
    # 调用 core.config.resolver 的 register_registry_list_paths /
    # register_protected_list_paths 声明。
    config_policy_modules: list[str] = field(default_factory=list)

    # 账号服务文档通道 kind 声明模块路径列表（同上「import 即注册」语义）：
    # ["lvjiang.apps.<app>.sync.documents", ...]。core.sync 不认识任何插件
    # 领域词汇，插件用户级文档的 kind 与文件后缀
    # 由插件自己在这些模块里调用 core.sync.registry 的
    # register_user_document_kind 声明。
    sync_document_modules: list[str] = field(default_factory=list)

    # 插件自带的翻译词表目录（含 <lang>.yaml，结构与 config/i18n 一致）。
    # 外置插件用它声明自己的词表，不往主仓库 config/i18n/apps 写文件；
    # 未声明时宿主回退到内置插件的 config/i18n/apps/<app> 约定。
    i18n_directory: Path | None = None

    # 外部完整配置快照应用后清理插件自己的只读缓存，不重注册 UI 或执行任务。
    configuration_reload_callbacks: list[Callable[[], None]] = field(default_factory=list)

    # PC→手机同步白名单；模式相对 system/local，会话文件相对 session。
    offline_configuration_patterns: tuple[str, ...] = ()
    offline_session_files: Callable[[], tuple[str, ...]] | None = None
    # session 内的 SQLite 文件；公共同步器统一执行 backup 与完整性检查。
    offline_database_files: tuple[str, ...] = ()

    # 手机历史独立回传声明；这些数据库不属于配置下发。
    history_channels: Callable[[], tuple[HistoryChannel, ...]] | None = None
