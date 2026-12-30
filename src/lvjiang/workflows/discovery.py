"""脚本发现层

统一从两个来源自动发现「脚本」（对外称谓，内部仍为 workflow/wf）：

1. **.wf 来源**：**递归**扫描 ``workflows/`` 全树的 ``*.wf``（system ∪ local
   合并视图），跳过 ``_`` 前缀的文件与目录（``_editor_run.wf`` /
   ``_recorded.wf``）。**是否注册为脚本由文件自己的 front-matter 决定**——
   见 :func:`~.metadata.script_traits`：未声明 ``runnable`` / ``batchable``
   的一律不注册。被 import 的过程库、批量生命周期钩子、归档文件因此和正式
   脚本可以放在同一棵树里，靠内容而不是路径区分。
2. **class 来源**：``implementations.list_workflows()`` 中已注册的内置类实现，
   name/parameters 取自类属性，id = 注册名，恒为可运行且可批量。

同 id 时按来源优先级仲裁：**local > class > system**
（见 :class:`.policy.WorkflowDiscoveryPolicy.SOURCE_PRIORITY`）——local 恒
最高是因为用户自己的配置不能被官方更新覆盖；在线安装后的官方脚本属于 system。

每项统一 shape：``{id, name, note, wf_file|class, parameters, runnable,
batchable, batch_check, scope, hidden, source_layer}``。
"""
from __future__ import annotations

import copy
import threading
import weakref
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from loguru import logger

from ..core.config.resolver import get_root_resolver
from . import implementations
from .errors import WorkflowUserError
from .file_tree import WORKFLOWS_DIR
from .metadata import SCRIPT_ID_RE, metadata_for_script_config, script_traits
from .policy import WorkflowDiscoveryPolicy as Policy
from .preferences import load_preferences


@dataclass(frozen=True)
class DiscoveryProblem:
    """一个需要用户在脚本编辑器中处理的 ``.wf`` 问题。

    发现层逐文件隔离故障，绝不让一个坏文件拖垮全集；但"被忽略"不能只
    留在日志里——用户在外部编辑器改坏一行 YAML，看到的现象就是脚本从
    列表里消失了。id 冲突时入口会保留其中一份，但所有冲突文件仍必须醒目
    标记。这里把原因和类型带回 UI（编辑器树、主界面提示）。
    """

    wf_file: str   # 相对 workflows 根的 posix 路径
    message: str
    code: str = ""


#: 最近一次 ``discover_scripts()`` 记录的问题；UI 在刷新列表后读取。
_last_problems: list[DiscoveryProblem] = []

#: 进程内脚本元数据缓存：首次扫描后常驻内存，显式刷新（日常刷新、脚本编辑器
#: 保存/增删改、路径失效兜底）或切换配置根时失效重扫。
_cache_lock = threading.Lock()
_cached_resolver_ref: Any = None
_cached_key: tuple[str, str, tuple[str, ...]] | None = None
_cached_scripts: list[dict] | None = None
_cached_problems: list[DiscoveryProblem] = []


def invalidate_script_discovery_cache() -> None:
    """清空脚本发现层内存缓存，下次 ``discover_scripts()`` 将重新扫描磁盘。"""
    global _cached_resolver_ref, _cached_key, _cached_scripts, _cached_problems
    with _cache_lock:
        _cached_resolver_ref = None
        _cached_key = None
        _cached_scripts = None
        _cached_problems = []


def _discovery_cache_key(resolver: Any) -> tuple[str, str, tuple[str, ...]]:
    return (
        str(getattr(resolver, "local_dir", "")),
        str(getattr(resolver, "system_dir", "")),
        tuple(implementations.list_workflows()),
    )


def _resolver_matches(cached_ref: Any, resolver: Any) -> bool:
    if cached_ref is None:
        return False
    if isinstance(cached_ref, weakref.ReferenceType):
        return cached_ref() is resolver
    return cached_ref is resolver

def last_discovery_problems() -> list[DiscoveryProblem]:
    """最近一次脚本发现中存在问题的文件及原因（按路径排序）。"""
    return sorted(_last_problems, key=lambda item: item.wf_file)


def _merge_candidate(
    bucket: dict[str, dict], candidate: dict,
    problems: list[DiscoveryProblem] | None = None,
) -> None:
    """把候选并入 ``{id: config}``；同 id 时按来源优先级仲裁。

    必须有一个稳定的优先级而不是"先扫到先赢"：扫描顺序取决于目录遍历，
    同一个 id 在本地和系统各有一份时，靠遍历顺序决定谁生效意味着行为会
    随着加一个无关文件而翻转。

    **同层**同 id 没有更高优先级可仲裁时稳定保留先注册者。所有冲突均写
    ERROR 日志；涉及的 ``.wf`` 全部记为问题，供编辑器显示红色冲突标记。
    """
    script_id = candidate["id"]
    existing = bucket.get(script_id)
    if existing is None:
        bucket[script_id] = candidate
        return

    new_rank = Policy.rank(candidate["source_layer"])
    old_rank = Policy.rank(existing["source_layer"])
    if new_rank < old_rank:
        selected, ignored = candidate, existing
        bucket[script_id] = candidate
    else:
        # 同层冲突稳定保留先注册者；低优先级候选同样不能覆盖高优先级项。
        selected, ignored = existing, candidate

    selected_name = selected["wf_file"] or selected["class"]
    ignored_name = ignored["wf_file"] or ignored["class"]
    logger.error(
        f"脚本 id 已注册，冲突项已忽略: {script_id!r}；"
        f"生效={selected_name}（{selected['source_layer']}），"
        f"忽略={ignored_name}（{ignored['source_layer']}）")
    if problems is not None:
        message = (
            f"脚本 id {script_id!r} 冲突；日常等入口只保留一份，"
            f"请在 #% id 中声明不同的 id")
        known = {(item.wf_file, item.code) for item in problems}
        for config in (existing, candidate):
            wf_file = config.get("wf_file")
            if wf_file and (wf_file, "duplicate_id") not in known:
                problems.append(DiscoveryProblem(
                    wf_file, message, code="duplicate_id"))
                known.add((wf_file, "duplicate_id"))


def _discover_wf_scripts(
    problems: list[DiscoveryProblem] | None = None,
) -> dict[str, dict]:
    """递归扫描 workflows 全树，返回已注册脚本的 {id: config}。

    被忽略的文件连同原因追加到 ``problems``（传 None 时只写日志）。
    """
    result: dict[str, dict] = {}
    if problems is None:
        problems = []
    resolver = get_root_resolver()
    for rel in resolver.enumerate_entity_tree(WORKFLOWS_DIR, "*.wf"):
        if Policy.is_internal(rel):
            continue
        p = resolver.resolve_read(f"{WORKFLOWS_DIR}/{rel}")
        if p is None:
            continue
        try:
            meta, warning = metadata_for_script_config(p)
        except Exception as exc:  # noqa: BLE001 — 逐文件故障隔离的最后一道防线
            logger.error(
                f"解析工作流元数据失败，已忽略该文件: {rel} "
                f"({type(exc).__name__}: {exc})")
            problems.append(DiscoveryProblem(rel, f"{type(exc).__name__}: {exc}"))
            continue
        if warning:
            # metadata_for_script_config 已把具体错误写进日志；这里只需要
            # 让 UI 知道"这个文件因元数据错误没注册"。
            problems.append(DiscoveryProblem(rel, warning))
            continue
        traits = script_traits(meta)
        if not traits["runnable"]:
            continue
        script_id = meta.get("id") or Policy.default_id_for(rel)
        if SCRIPT_ID_RE.fullmatch(str(script_id)) is None:
            message = (
                f"脚本 id 不合法: {script_id!r}；"
                "只允许 Unicode 字母、数字和下划线，且以字母开头")
            logger.error(f"{message}，已忽略 {rel}")
            problems.append(DiscoveryProblem(rel, message))
            continue
        origin = resolver.describe_entity(f"{WORKFLOWS_DIR}/{rel}")
        source_layer = origin.layer or "system"
        _merge_candidate(result, {
            "id": script_id,
            "name": meta.get("name") or Policy.default_id_for(rel),
            "group": (meta.get("group") or "").strip(),
            "note": warning or meta.get("note") or "",
            "wf_file": rel,
            "class": "",
            "parameters": meta.get("parameters") or [],
            "env": meta.get("env") or [],
            "provides": list(meta.get("provides") or []),
            "plugins": list(meta.get("plugins") or []),
            "runnable": True,
            "batchable": traits["batchable"],
            "batch_check": meta.get("batch_check") or "",
            "batch_unit_profile_keys": list(
                meta.get("batch_unit_profile_keys") or []),
            "scope": traits["scope"],
            "hidden": traits["hidden"],
            "source_layer": source_layer,
        }, problems)
    return result


def _discover_class_scripts() -> dict[str, dict]:
    """遍历已注册内置类实现，返回 {id: config}。"""
    result: dict[str, dict] = {}
    for name in implementations.list_workflows():
        try:
            cls = implementations.get_workflow_class(name)
        except Exception as e:  # 注册指向的类无法导入时跳过，不影响其他脚本
            logger.warning(f"加载内置脚本类失败: {name} ({e})")
            continue
        result[name] = {
            "id": name,
            "name": getattr(cls, "DISPLAY_NAME", None) or name,
            "group": str(getattr(cls, "GROUP", "") or "").strip(),
            "note": getattr(cls, "NOTE", None) or "",
            "wf_file": "",
            "class": name,
            "parameters": list(getattr(cls, "PARAMETERS", []) or []),
            "env": list(getattr(cls, "ENV", []) or []),
            "provides": list(getattr(cls, "PROVIDES", ()) or ()),
            "plugins": list(getattr(cls, "PLUGINS", ()) or ()),
            # 脚本性质由实现自己声明（如自动调律天然是专用脚本），
            # 由实现声明而非系统配置表达，用户偏好另存 session。
            "runnable": True,
            "batchable": True,
            "batch_check": "",
            "batch_unit_profile_keys": [],
            "scope": getattr(cls, "SCOPE", None) or "daily",
            "hidden": bool(getattr(cls, Policy.HIDDEN_CLASS_ATTR, False)),
            "device_visible": bool(getattr(cls, "DEVICE_VISIBLE", False)),
            "source_layer": "class",
        }
    return result


def script_display_name(config: dict) -> str:
    """返回面向用户的脚本名；在线内容已作为系统配置安装。"""
    return str(config.get("name") or config.get("id") or "")


def discover_scripts(*, refresh: bool = False) -> list[dict]:
    """自动发现全部可独立启动的脚本（.wf + 内置类）。

    首次扫描后结果常驻内存，避免高频 UI 交互反复递归解析全树 ``.wf``；
    外部文件更新可通过 ``refresh=True`` 或 :func:`invalidate_script_discovery_cache`
    触发重扫。

    Returns:
        脚本配置列表，每项 shape 见模块文档。按 id 排序，保证结果稳定
        （展示顺序由 list_exposed_scripts 决定）。
    """
    global _cached_resolver_ref, _cached_key, _cached_scripts, _cached_problems

    resolver = get_root_resolver()
    key = _discovery_cache_key(resolver)
    if not refresh:
        with _cache_lock:
            if (
                _cached_scripts is not None
                and _cached_key == key
                and _resolver_matches(_cached_resolver_ref, resolver)
            ):
                _last_problems[:] = _cached_problems
                return [copy.deepcopy(cfg) for cfg in _cached_scripts]

    problems: list[DiscoveryProblem] = []
    merged = _discover_wf_scripts(problems)
    for cfg in _discover_class_scripts().values():
        # 同 id 时 class 与 .wf 之间同样走优先级仲裁，不再无条件覆盖
        _merge_candidate(merged, cfg, problems)
    ordered = [merged[k] for k in sorted(merged)]

    try:
        resolver_ref: Any = weakref.ref(resolver)
    except TypeError:
        resolver_ref = resolver
    with _cache_lock:
        _cached_resolver_ref = resolver_ref
        _cached_key = key
        _cached_scripts = ordered
        _cached_problems = list(problems)
        _last_problems[:] = problems
    return [copy.deepcopy(cfg) for cfg in ordered]

def script_supports_env(config: dict, run_env: str | None) -> bool:
    """脚本 ``env`` 声明的静态判定，语义与 ``check_env`` 一致。

    未声明/空列表表示不限制；调用方没有可用环境快照时也不做
    过滤，真正启动前仍应再校验一次。
    """
    allowed = config.get("env") or []
    return not allowed or not run_env or run_env in allowed


def list_exposed_scripts(
    run_env: str | None = None, *, device_entry: bool = False,
) -> list[dict]:
    """通用入口展示的脚本：全集 → 作者声明的默认可见性 → 用户偏好覆盖。

    三层来源各司其职：

    - **全集**由 front-matter 的 ``runnable`` 决定，不可配置；
    - **默认是否展示**由作者声明的 ``hidden`` 和 ``scope`` 决定：隐藏脚本及
      ``dedicated`` 专用脚本不进入通用入口；
    - **顺序、启停、显示名**是用户偏好，存 session 的 ``daily.scripts``。

    因此系统新增的日常脚本会自动出现在列表里，不需要用户做任何事，也不会
    因为用户存过偏好就被冻住；新增专用脚本仍保持隐藏。桌面下拉与设备端
    悬浮面板共用本函数。设备入口可通过 ``device_entry`` 展示类实现明确声明
    ``DEVICE_VISIBLE`` 的专用任务；不改变桌面默认展示，也不展示其他专用任务。
    作者 hidden 和用户显式启停仍然生效。

    Returns:
        脚本配置列表，shape 同 ``discover_scripts()``，``name`` 已套用用户
        自定义显示名。
    """
    discovered = {cfg["id"]: cfg for cfg in discover_scripts()}
    prefs = load_preferences()

    def shown(sid: str) -> bool:
        if sid in prefs.visible:
            return prefs.visible[sid]
        cfg = discovered[sid]
        scope = cfg.get("scope") or "daily"
        if device_entry and cfg.get("device_visible"):
            return not bool(cfg.get("hidden", False))
        return Policy.visible_by_default(
            hidden=bool(cfg.get("hidden", False)), scope=scope)

    ordered = [sid for sid in prefs.order if sid in discovered]
    ordered += [sid for sid in sorted(discovered) if sid not in ordered]

    result: list[dict] = []
    for sid in ordered:
        if not shown(sid):
            continue
        cfg = dict(discovered[sid])
        if not script_supports_env(cfg, run_env):
            continue
        if prefs.names.get(sid):
            cfg["name"] = prefs.names[sid]
        cfg["scope"] = cfg.get("scope") or "daily"
        result.append(cfg)
    return result


def resolve_workflow_path(
    wf_file: str, script_id: str = "",
) -> tuple[Path | None, str]:
    """解析 ``.wf`` 实际路径，返回 ``(路径, 生效的 wf_file)``。

    缓存的 ``wf_file`` 失效时按 ``script_id`` 重新发现一次：升级期间调用方
    可能还攥着迁移前的路径，重新发现能把同一脚本 ID 校正到新目录，同时不
    掩盖文件确实缺失的情况（两次都找不到就返回 ``None``）。
    """
    resolver = get_root_resolver()

    def _resolve(candidate: str) -> Path | None:
        if not candidate:
            return None
        path = Path(candidate)
        if path.is_absolute():
            return path if path.is_file() else None
        found = resolver.resolve_read(f"workflows/{candidate}")
        return (Path(found)
                if found is not None and Path(found).is_file() else None)

    path = _resolve(wf_file)
    if path is not None:
        return path, wf_file
    if not script_id:
        return None, wf_file

    invalidate_script_discovery_cache()
    fresh = next(
        (cfg for cfg in discover_scripts()
         if cfg.get("id") == script_id and cfg.get("wf_file")),
        None,
    )
    if fresh is None:
        return None, wf_file
    fresh_file = str(fresh["wf_file"])
    path = _resolve(fresh_file)
    if path is None:
        return None, wf_file
    if fresh_file != wf_file:
        logger.info(f"工作流路径已刷新: {wf_file or '<空>'} -> {fresh_file}")
    return path, fresh_file


def resolve_workflow_reference(reference: str | Path) -> Path | None:
    """按「相对路径 → 脚本 id → 文件名」解析 ``.wf`` 的实际路径。

    脚本以 ``#% id`` 被引用，**目录只是组织方式**，所以调用方手里可能是
    rel 路径、脚本 id 或裸文件名（含 ``.wf`` 与不含都行）。三种写法都落到
    同一份文件上，搬动目录才不需要改调用点；否则每次调整结构都要在
    Python 里跟着改一遍字符串路径，漏一处就是运行期 FileNotFoundError。

    绝对路径只按文件本身判断，不参与 id 回退：调用方明确给了绝对路径时，
    找不到就是找不到，不能悄悄换成另一份文件。

    Returns:
        解析到的路径；找不到返回 ``None``。同名候选多于一个时抛
        :class:`WorkflowUserError` 并列出候选，让调用方补全路径，而不是
        让"先找到谁用谁"决定行为。
    """
    ref = str(reference or "").strip().replace("\\", "/")
    if not ref:
        return None
    as_path = Path(ref)
    if as_path.is_absolute():
        return as_path if as_path.is_file() else None

    resolver = get_root_resolver()

    def _read(rel: str) -> Path | None:
        found = resolver.resolve_read(f"{WORKFLOWS_DIR}/{rel}")
        if found is None:
            return None
        path = Path(found)
        return path if path.is_file() else None

    # 1) 当作 workflows 根相对路径（含子目录或根层的旧路径）
    direct = _read(ref)
    if direct is not None:
        return direct

    stem = PurePosixPath(ref).stem
    if not stem:
        return None

    # 2) 当作脚本 id：走发现层，天然带 local > class > system 的仲裁
    fresh = next(
        (cfg for cfg in discover_scripts()
         if cfg.get("id") == stem and cfg.get("wf_file")),
        None,
    )
    if fresh is not None:
        from_id = _read(str(fresh["wf_file"]))
        if from_id is not None:
            return from_id

    # 3) 全树同名兜底：过程库与生命周期钩子没有 id，只能按文件名找
    matches = sorted(
        rel for rel in resolver.enumerate_entity_tree(WORKFLOWS_DIR, "*.wf")
        if PurePosixPath(rel).stem == stem
    )
    if not matches:
        return None
    if len(matches) > 1:
        raise WorkflowUserError(
            f"工作流名 {stem!r} 有多个候选，请改用相对路径："
            + "、".join(matches))
    return _read(matches[0])
_loaded_plugins_provider: Callable[[], Iterable[str]] | None = None


def register_loaded_plugins_provider(
    provider: Callable[[], Iterable[str]] | None,
) -> None:
    """由 runtime/plugins 注册「已装配插件 ID 列表」查询回调，避免 workflows 反向依赖 runtime。"""
    global _loaded_plugins_provider
    _loaded_plugins_provider = provider


def get_loaded_plugin_ids() -> tuple[str, ...]:
    """返回当前宿主已加载的插件 ID 元组（去重保序）。"""
    if _loaded_plugins_provider is None:
        return ()
    seen: list[str] = []
    for raw in _loaded_plugins_provider():
        pid = str(raw or "").strip()
        if pid and pid not in seen:
            seen.append(pid)
    return tuple(seen)


def missing_plugins(required_plugins: Sequence[str] | None) -> list[str]:
    """返回声明了但当前宿主尚未加载的插件 ID 列表（按声明顺序去重）。"""
    if not required_plugins:
        return []
    loaded = set(get_loaded_plugin_ids())
    missing: list[str] = []
    for raw in required_plugins:
        pid = str(raw or "").strip()
        if pid and pid not in loaded and pid not in missing:
            missing.append(pid)
    return missing


def missing_plugins_for_script(config: dict | None) -> list[str]:
    """返回脚本配置声明了但当前未加载的插件 ID 列表。"""
    if not isinstance(config, dict):
        return []
    return missing_plugins(config.get("plugins") or ())


def format_missing_plugins_reason(missing: Sequence[str]) -> str:
    """格式化缺插件提示文案（用于 UI 反馈区与 CLI/引擎报错）。"""
    from ..i18n import tr

    return tr("该任务依赖插件：{plugins}").format(
        plugins="、".join(str(p) for p in missing if p)
    )
