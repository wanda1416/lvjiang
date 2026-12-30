"""插件宿主：清单驱动的三阶段装配器与强类型容器（属于 runtime，不属于任何插件）。

插件代码位于命名空间包 ``lvjiang.apps``（内置子包 + 外置目录挂载），宿主只按
``plugin.toml`` 静态清单发现并校验插件，按三阶段（配置策略 → 核心能力 → 桌面 UI）
将扩展点提交到唯一的强类型宿主 ``PluginHost``，不认识任何具体插件。

插件通过命令行参数 ``-reg <spec>`` 注册，``<spec>`` 是 ``<name>`` 或
``<name>@<path>``。插件分三级，宿主主动发现前两级：

1. 内置插件：``src/lvjiang/apps/<name>/``，随本包分发，public 打包自动携带；
   名册由 ``pkgutil.iter_modules`` 列举本包子包得到，宿主不写死任何插件名
   （frozen 下 PyInstaller 的 pkgutil 运行时钩子可列举 PYZ 内的子包）。
2. 外置默认目录：``<PROJECT_ROOT>/plugins/<name>/``、受管目录 ``installed/`` 或
   ``<name>.zip``，打包按目录是否存在决定是否携带；
3. 外置任意目录：``-reg <name>@<path>`` 显式声明，目录名不必等于插件名。
"""
from __future__ import annotations

import heapq
import importlib
import importlib.util
import pkgutil
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TypeVar

from loguru import logger

from ...constants import PROJECT_ROOT
from ...core.history.transfer import (
    register_channel_factories_provider as _register_channel_factories_provider,
)
from ...core.paths import (
    plugin_cache_dir as _core_plugin_cache_dir,
)
from ...core.paths import (
    plugin_session_dir as _core_plugin_session_dir,
)
from ...core.telemetry.heartbeat import (
    register_app_ids_provider as _register_app_ids_provider,
)
from ...workflows.discovery import (
    register_loaded_plugins_provider as _register_loaded_plugins_provider,
)
from .archive import materialize
from .contracts import (
    DEFAULT_HOST_CAPABILITIES,
    DEFAULT_HOST_CAPABILITY_VERSIONS,
    HOST_CAPABILITY_SPECS,
    PLUGIN_API_VERSION,
    ConfigPolicyDecl,
    ControlActionDecl,
    ControlActionSpec,
    CoreHooksDecl,
    HostCapabilitySpec,
    InstalledPluginInfo,
    LoadedPlugin,
    PluginEntrypoints,
    PluginFailure,
    PluginManifest,
    PluginSkipped,
    ProfilePeriodDecl,
    ProtectedListDecl,
    RegistryListDecl,
    SyncSessionDocumentDecl,
    SyncUserDocumentDecl,
    TabContribution,
    TabDecl,
    TelemetryDisclosure,
    UIHooksDecl,
    VersionedDirDecl,
    WindowBranding,
)
from .host import PluginHost
from .loader import (
    PluginPlan,
    PluginPlanItem,
    apply_manifest_config_policy,
    inspect_installed_plugins,
    load_core_plugins,
    load_ui_plugins,
    plan_plugins,
    preload_plugin_i18n,
)
from .manifest import (
    MANIFEST_FILENAME,
    check_manifest_compatibility,
    discover_manifest,
    parse_manifest_toml,
)
from .registrar import ConfigPolicyRegistrar, PluginContext, PluginUIContext

__all__ = [
    "DEFAULT_HOST_CAPABILITIES",
    "DEFAULT_HOST_CAPABILITY_VERSIONS",
    "HOST_CAPABILITY_SPECS",
    "MANIFEST_FILENAME",
    "PLUGIN_API_VERSION",
    "ConfigPolicyDecl",
    "ConfigPolicyRegistrar",
    "ControlActionDecl",
    "ControlActionSpec",
    "CoreHooksDecl",
    "HostCapabilitySpec",
    "InstalledPluginInfo",
    "LoadedPlugin",
    "PluginContext",
    "PluginEntrypoints",
    "PluginFailure",
    "PluginHost",
    "PluginManifest",
    "PluginPlan",
    "PluginPlanItem",
    "PluginSkipped",
    "PluginUIContext",
    "ProfilePeriodDecl",
    "ProtectedListDecl",
    "RegistryListDecl",
    "SyncSessionDocumentDecl",
    "SyncUserDocumentDecl",
    "TabContribution",
    "TabDecl",
    "TelemetryDisclosure",
    "UIHooksDecl",
    "VersionedDirDecl",
    "WindowBranding",
    "app_name",
    "builtin_app_ids",
    "check_manifest_compatibility",
    "discover_app_ids",
    "discover_manifest",
    "discover_specs_from_file",
    "get_plugin_host",
    "get_registered_app_ids",
    "inspect_installed_plugins",
    "load_config_policies",
    "load_core_plugins",
    "load_ui_plugins",
    "order_plugins_by_dependencies",
    "parse_app_spec",
    "parse_manifest_toml",
    "plan_plugins",
    "plugin_cache_dir",
    "plugin_config_path",
    "plugin_data_dir",
    "preload_plugin_i18n",
    "reset_plugin_host",
    "resolve_app_specs",
    "set_plugin_host",
]

def plugin_data_dir(
    plugin_id: str,
    *,
    config: Path | None = None,
    ensure: bool = False,
) -> Path:
    """获取插件私有运行时数据目录 ``config/session/<plugin_id>/``。

    面向所有内置、外置及第三方插件的统一约定入口；不影响插件通过公共接口读写
    ``users/``、``profile``、``ConfigResolver`` 等宿主共享数据。
    """
    return _core_plugin_session_dir(plugin_id, config, ensure=ensure)


def plugin_cache_dir(
    plugin_id: str,
    *parts: str,
    config: Path | None = None,
    ensure: bool = False,
) -> Path:
    """获取插件可重建缓存目录 ``config/session/_cache/plugins/<plugin_id>/``。"""
    return _core_plugin_cache_dir(plugin_id, config, *parts, ensure=ensure)


def plugin_config_path(
    plugin_id: str,
    filename: str = "config.json",
    *,
    config: Path | None = None,
) -> Path:
    """获取插件私有配置文件路径（默认 ``config/session/<plugin_id>/config.json``）。"""
    return plugin_data_dir(plugin_id, config=config) / filename


#: 插件命名空间包名；内置插件是它的子包，外置插件挂载到它下面。
APPS_PACKAGE = "lvjiang.apps"
# 内置插件根：插件命名空间包目录下的子目录。
_BUILTIN_ROOT = Path(__file__).parents[2] / "apps"
# 外置默认插件根：仓库根 / 安装目录旁的 plugins/。
_DEFAULT_PLUGINS_ROOT = PROJECT_ROOT / "plugins"


def _is_valid_app_name(name: str) -> bool:
    """插件名必须是稳定、可作包名尾段的 ASCII 标识符。"""
    return bool(name) and name.isascii() and name.isidentifier() and not name.startswith("_")


def _entry_name(entry: Path) -> str | None:
    """一个插件条目对应的插件名；不是插件时返回 None。

    两种形态等价：目录要带 ``__init__.py``，压缩包取文件名主干。
    """
    if entry.is_dir():
        return entry.name if (entry / "__init__.py").is_file() else None
    if entry.is_file() and entry.suffix.lower() == ".zip":
        return entry.stem
    return None


def _root_entries(root: Path) -> list[Path]:
    """插件根目录下的条目，按名排序；目录不可读时返回空表。"""
    try:
        return sorted(root.iterdir(), key=lambda entry: entry.name.lower())
    except OSError:
        return []


def _scan_root(root: Path) -> tuple[str, ...]:
    """扫描一个插件根目录，返回按名排序的插件名。"""
    names: dict[str, None] = {}
    for entry in _root_entries(root):
        name = _entry_name(entry)
        if name is None:
            continue
        if not _is_valid_app_name(name):
            logger.warning("[plugin] 忽略非法插件名: {}", entry)
            continue
        names.setdefault(name, None)
    return tuple(names)


def _default_plugin_archive(name: str) -> Path | None:
    """外置默认根里该插件的压缩包；目录形态不走这里。"""
    for entry in _root_entries(_DEFAULT_PLUGINS_ROOT):
        if entry.is_file() and entry.suffix.lower() == ".zip" and entry.stem == name:
            return entry
    return None


def builtin_app_ids() -> tuple[str, ...]:
    """随本包分发的内置插件名册（只列本包子包，不扫外置目录）。"""
    names = {
        info.name for info in pkgutil.iter_modules([str(_BUILTIN_ROOT)])
        if info.ispkg and _is_valid_app_name(info.name)
    }
    return tuple(sorted(names, key=str.lower))


def discover_app_ids() -> tuple[str, ...]:
    """内置名册 + 外置默认目录 + 已下载受管插件名册，内置与源码目录优先、去重。"""
    from .store import list_managed_plugin_ids

    ordered: dict[str, None] = {}
    for name in (
        *builtin_app_ids(),
        *_scan_root(_DEFAULT_PLUGINS_ROOT),
        *list_managed_plugin_ids(root=_DEFAULT_PLUGINS_ROOT),
    ):
        ordered.setdefault(name, None)
    return tuple(ordered)


def parse_app_spec(spec: str) -> tuple[str, Path | None]:
    """解析 ``-reg`` 参数值：``<name>`` 或 ``<name>@<path>``。"""
    name, sep, raw_path = spec.partition("@")
    name = name.strip()
    if not _is_valid_app_name(name):
        raise KeyError(f"无效的插件名: {name!r}")
    if not sep:
        return name, None
    path = raw_path.strip()
    if not path:
        raise KeyError(f"插件 {name!r} 的 @ 路径为空")
    return name, Path(path)


def app_name(spec: str) -> str:
    """取 ``-reg`` 参数值里的插件名，供 i18n 等按名索引的消费者使用。"""
    return parse_app_spec(spec)[0]


_T = TypeVar("_T")


def order_plugins_by_dependencies(
    items: Iterable[_T],
    *,
    get_id: Callable[[_T], str],
    get_requires: Callable[[_T], Iterable[str]],
    get_after: Callable[[_T], Iterable[str]] | None = None,
    already_loaded: Iterable[str] = (),
) -> list[_T]:
    """按依赖关系对插件列表做拓扑排序（Kahn 算法，同层保持原输入顺序）。"""
    item_list = list(items)
    if not item_list:
        return []

    loaded_set = {str(x) for x in already_loaded if str(x)}
    id_to_idx: dict[str, int] = {}
    for idx, item in enumerate(item_list):
        pid = get_id(item)
        if pid and pid not in id_to_idx:
            id_to_idx[pid] = idx

    in_degree = [0] * len(item_list)
    dependents: list[list[int]] = [[] for _ in item_list]
    edges_seen: set[tuple[int, int]] = set()

    for idx, item in enumerate(item_list):
        pid = get_id(item) or f"#{idx}"
        missing: list[str] = []
        for req in get_requires(item):
            if req in id_to_idx:
                dep_idx = id_to_idx[req]
                if dep_idx == idx:
                    raise RuntimeError(f"插件 {pid!r} 存在自依赖: {req!r}")
                if (dep_idx, idx) not in edges_seen:
                    edges_seen.add((dep_idx, idx))
                    dependents[dep_idx].append(idx)
                    in_degree[idx] += 1
            elif req not in loaded_set:
                missing.append(req)
        if missing:
            raise RuntimeError(
                f"插件 {pid!r} 依赖尚未加载的插件: {', '.join(missing)}；请先加载依赖插件"
            )
        if get_after is not None:
            for aft in get_after(item):
                if aft in id_to_idx:
                    dep_idx = id_to_idx[aft]
                    if dep_idx != idx and (dep_idx, idx) not in edges_seen:
                        edges_seen.add((dep_idx, idx))
                        dependents[dep_idx].append(idx)
                        in_degree[idx] += 1

    heap: list[int] = [idx for idx, deg in enumerate(in_degree) if deg == 0]
    heapq.heapify(heap)
    ordered_indices: list[int] = []
    while heap:
        cur = heapq.heappop(heap)
        ordered_indices.append(cur)
        for nxt in dependents[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                heapq.heappush(heap, nxt)

    if len(ordered_indices) != len(item_list):
        cycled = [
            get_id(item_list[i]) or f"#{i}"
            for i in range(len(item_list))
            if i not in set(ordered_indices)
        ]
        raise RuntimeError(f"插件存在循环依赖，无法确定加载顺序: {', '.join(cycled)}")

    return [item_list[i] for i in ordered_indices]


def _manifest_plugin_id(entry: Path) -> str | None:
    """从插件目录的 plugin.toml 读取插件 id；缺少有效清单或 __init__.py 时返回 None。"""
    if not entry.is_dir():
        return None
    if not (entry / "__init__.py").is_file():
        return None
    manifest_file = entry / MANIFEST_FILENAME
    if not manifest_file.is_file():
        return None
    try:
        manifest = parse_manifest_toml(
            manifest_file.read_text(encoding="utf-8"),
            root_path=entry,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[plugin] 解析插件清单失败，跳过 {}: {}", manifest_file, exc)
        return None
    pid = str(manifest.id or "").strip()
    if not _is_valid_app_name(pid):
        logger.warning("[plugin] 插件清单 id 非法，跳过 {}: {!r}", manifest_file, pid)
        return None
    return pid


def discover_specs_from_file(plugins_file: Path | str) -> tuple[str, ...]:
    """从本地开发插件清单文件（如 ``.plugins``）解析插件 ``NAME@PATH`` 列表。

    文件格式：每行一个路径，忽略空行与 ``#`` 开头注释，支持相对清单文件所在目录
    的相对路径、绝对路径与 ``~`` 展开。每条路径自动识别两种形态：
    - 单个插件目录（同时含 ``__init__.py`` 与 ``plugin.toml``）或 ``.zip`` 归档；
    - 插件父目录（扫描其直接子目录中同时含 ``__init__.py`` 与 ``plugin.toml`` 的插件，
      以及直接子 ``.zip`` 归档，自动忽略 ``tests/``、``docs/`` 等非插件目录）。
    """
    list_path = Path(plugins_file).expanduser()
    if not list_path.is_file():
        return ()
    base_dir = list_path.resolve().parent
    ordered: dict[str, str] = {}
    try:
        raw_lines = list_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        logger.warning("[plugin] 读取插件路径文件失败 {}: {}", list_path, exc)
        return ()
    for raw in raw_lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if len(line) >= 2 and line[0] == line[-1] and line[0] in ("'", '"'):
            line = line[1:-1].strip()
        if not line:
            continue
        target = Path(line).expanduser()
        if not target.is_absolute():
            target = (base_dir / target).resolve()
        else:
            target = target.resolve()
        if not target.exists():
            logger.warning("[plugin] .plugins 中的路径不存在，已跳过: {}", target)
            continue
        if target.is_file():
            if target.suffix.lower() == ".zip" and _is_valid_app_name(target.stem):
                ordered.setdefault(target.stem, f"{target.stem}@{target}")
            continue
        single_id = _manifest_plugin_id(target)
        if single_id is not None:
            ordered.setdefault(single_id, f"{single_id}@{target}")
            continue
        for child in _root_entries(target):
            if child.is_file():
                if child.suffix.lower() == ".zip" and _is_valid_app_name(child.stem):
                    ordered.setdefault(child.stem, f"{child.stem}@{child}")
                continue
            child_id = _manifest_plugin_id(child)
            if child_id is not None:
                ordered.setdefault(child_id, f"{child_id}@{child}")
    return tuple(ordered.values())


def resolve_app_specs(
    specs: Iterable[str],
    *,
    all_plugins: bool = False,
    plugins_file: Path | str | None = None,
) -> tuple[str, ...]:
    """把 ``-reg``、``--plugins-file`` 与 ``--all-plugins`` 展开成最终按序加载的参数名册。

    优先级：显式 ``-reg`` > ``--plugins-file`` 源码清单 > ``--all-plugins`` 默认扫描。
    """
    ordered: dict[str, str] = {}
    for spec in specs:
        name, _ = parse_app_spec(spec)
        ordered.setdefault(name, spec)
    if plugins_file is not None:
        for spec in discover_specs_from_file(plugins_file):
            name, _ = parse_app_spec(spec)
            ordered.setdefault(name, spec)
    if all_plugins:
        for name in discover_app_ids():
            ordered.setdefault(name, name)
    return tuple(ordered.values())


def _mount_app(name: str, directory: Path) -> None:
    """把任意目录挂载成 ``lvjiang.apps.<name>`` 包。"""
    module_path = f"{APPS_PACKAGE}.{name}"
    if module_path in sys.modules:
        return
    importlib.import_module(APPS_PACKAGE)
    target = directory if directory.is_absolute() else Path.cwd() / directory
    init_file = target / "__init__.py"
    if not init_file.is_file():
        raise KeyError(f"插件 {name!r} 的目录缺少 __init__.py: {target}")
    module_spec = importlib.util.spec_from_file_location(
        module_path,
        init_file,
        submodule_search_locations=[str(target)],
    )
    if module_spec is None or module_spec.loader is None:
        raise RuntimeError(f"无法为插件 {name!r} 构造导入规格: {target}")
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_path] = module
    parent = sys.modules.get(APPS_PACKAGE)
    if parent is not None and not hasattr(parent, name):
        setattr(parent, name, module)
    try:
        module_spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_path, None)
        if parent is not None and getattr(parent, name, None) is module:
            delattr(parent, name)
        raise


def load_config_policies(app_specs: Iterable[str]) -> None:
    """只加载各已登记插件的配置策略声明，不注入 Tab / 工作流 / 识别器。

    读取 ``plugin.toml`` 中的 ``[config_policy]`` 声明，并在声明了
    ``entrypoints.config_policy`` 逃生舱时再调用其注册函数。
    """
    seen: set[str] = set()
    for spec in app_specs:
        try:
            name, path = parse_app_spec(spec)
        except KeyError:
            logger.exception("[plugin] 解析插件参数失败: {}", spec)
            continue
        if name in seen:
            continue
        seen.add(name)
        try:
            manifest = discover_manifest(spec)
        except Exception:  # noqa: BLE001
            logger.exception("[plugin] 读取插件清单失败: {}", name)
            continue
        if manifest is None:
            logger.warning("[plugin] 跳过无 plugin.toml 的插件配置策略: {}", name)
            continue
        has_decl = not manifest.config_policy.is_empty
        has_ep = bool(manifest.entrypoints.config_policy)
        if not has_decl and not has_ep:
            continue
        registrar = ConfigPolicyRegistrar(manifest.id)
        try:
            if has_decl:
                apply_manifest_config_policy(manifest, registrar)
            if has_ep:
                from .deps import DEFAULT_VENDOR_DIR
                from .loader import _mount_vendor_dir
                from .store import active_managed_plugin_dir

                mount_dir: Path | None = None
                if path is not None:
                    resolved = path if path.is_absolute() else Path.cwd() / path
                    if resolved.is_file() and resolved.suffix.lower() == ".zip":
                        mount_dir = materialize(name, resolved, root=resolved.parent)
                    else:
                        mount_dir = resolved
                elif name not in builtin_app_ids():
                    managed_dir = active_managed_plugin_dir(name, root=_DEFAULT_PLUGINS_ROOT)
                    if managed_dir is not None:
                        mount_dir = managed_dir
                    else:
                        archive = _default_plugin_archive(name)
                        if archive is not None:
                            mount_dir = materialize(name, archive, root=_DEFAULT_PLUGINS_ROOT)

                if mount_dir is not None:
                    vendor_rel = manifest.vendor_dir or DEFAULT_VENDOR_DIR
                    vendor_path = mount_dir / vendor_rel
                    if vendor_path.is_dir():
                        _mount_vendor_dir(vendor_path, plugin_id=manifest.id)
                    _mount_app(name, mount_dir)
                ep = manifest.entrypoints.config_policy
                mod_path, _, attr = ep.partition(":")
                module = importlib.import_module(mod_path)
                fn = getattr(module, attr or "register")
                fn(registrar)
        except Exception:  # noqa: BLE001
            logger.exception("[plugin] 加载配置策略入口失败: {}", name)


# ── 全局强类型插件宿主（进程级唯一真相） ───────────────────────────────
_DEFAULT_HOST = PluginHost()


def get_plugin_host() -> PluginHost:
    """返回当前进程级插件宿主单例。"""
    return _DEFAULT_HOST


def set_plugin_host(host: PluginHost) -> PluginHost:
    """替换当前进程级插件宿主（测试用），返回被替换的旧宿主。"""
    global _DEFAULT_HOST
    previous = _DEFAULT_HOST
    _DEFAULT_HOST = host
    return previous


def reset_plugin_host() -> None:
    """重置进程级插件宿主（测试用）。"""
    from ...core.history.daily import unregister_task_history_backend

    _DEFAULT_HOST.reset()
    unregister_task_history_backend()

def get_registered_app_ids() -> tuple[str, ...]:
    """返回已装配插件的稳定 ID，保持注册顺序。"""
    return _DEFAULT_HOST.app_ids()


_register_channel_factories_provider(
    lambda: get_plugin_host().history_channel_factories()
)
_register_app_ids_provider(lambda: get_registered_app_ids())
_register_loaded_plugins_provider(lambda: get_registered_app_ids())
