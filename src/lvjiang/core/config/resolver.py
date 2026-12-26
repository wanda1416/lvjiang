"""配置解析器 —— local 与 system 两层配置的唯一读写入口。

system 为已经安装的官方内容；local 为用户覆盖；updates 仅负责更新归档。
session 为运行与用户数据，不经过此模块。读取 local > system；
开发模式写 system，用户模式写 local。在线安装器独立负责 system 的事务替换。

模式判定：LVJIANG_DEV_MODE 环境变量（1/0）强制覆盖 > PROJECT_ROOT/.git 探测。

两档合并语义：
- 实体文件（一物一文件：scenes/*.yaml、workflows/*.wf、
  layouts/{name}/{scene}.json、yysls/tuning_rules/*.yaml、
  references/**/*.png）→ 整文件影子（local 有就完全顶掉，不做内容合并）
- 聚合键值文件（yysls/game_config/*.yaml、yysls/tune_config.yaml 等）→ 键级 diff 深合并；
  dict 递归、列表与标量整键替换；
  每层 dict 支持 "__deleted__": [key, ...] 删除键

列表的两种语义：
- 枚举设定（quality_thresholds.武器、mouse_move_duration 等）→ 整键替换，
  用户就是要覆盖系统值
- 注册表（REGISTRY_LIST_PATHS 声明的路径）→
  local 只存 __added__ / __removed__ / __order__ 增量。整键替换会让 local
  冻住整张表，系统后续新增的条目永远进不到合并视图；用户除非删掉自己的
  local 否则再也看不到更新。存量 local 里的普通列表仍按整键替换处理，
  用户下次保存时由 compute_diff 自动转成增量形式。

以上举例中的 yysls/* 路径仅用于说明两档合并语义长什么样——本模块（core）
不认识任何插件领域词汇。这些路径的登记表/受保护列表声明由插件自己经
register_registry_list_paths / register_protected_list_paths 注册，
不写进本文件的常量表，见两个函数的定义处。
"""
from __future__ import annotations

import os
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any, Callable

import yaml
from loguru import logger

import lvjiang.core.config.versioning as versioning

from ... import constants
from ..fs_util import atomic_write_bytes, atomic_write_text
from ..paths import get_config_local_dir, get_config_system_dir
from .localized import preserve_mapping_field, preserve_sequence, resolve_localized
from .merge import (
    DELETABLE_PATHS,
    PROTECTED_LIST_PATHS,
    REGISTRY_LIST_IDENTITY,
    REGISTRY_LIST_PATHS,
    compute_diff,
    merge_doc,
)

# 聚合 diff 中的删除键标记
#: 实体来源层标识（见 ConfigResolver.describe_entity）。展示用的中文标签留给
#: UI 层做 i18n，core 只给稳定的 key。
LAYER_LOCAL = "local"
LAYER_SYSTEM = "system"

_write_batches: ContextVar[dict[int, dict[str, None]] | None] = ContextVar("configuration_write_batches", default=None)


def _config_write_lock(self):
    """同一配置目录的跨进程写锁（见 ``content.config_write_lock``）。"""
    from .content import config_write_lock
    return config_write_lock(self.local_dir)


def _configuration_write(function):
    @wraps(function)
    def wrapped(self, *args, **kwargs):
        from .conflicts import checked_write, file_baseline
        from .content import configuration_lock
        rel_path = args[0] if args else kwargs.get("rel_path")

        def write():
            result = function(self, *args, **kwargs)
            if isinstance(rel_path, str) and rel_path in self._read_baselines:
                self._read_baselines[rel_path] = file_baseline(self, rel_path)
            return result

        # 冲突确认可能弹窗问用户，不能持锁等待输入：checked_write 先把
        # 弹窗做完，再进「进程内 configuration_lock → 跨进程文件锁」。
        if self.track_content and isinstance(rel_path, str) and rel_path in self._read_baselines:
            return checked_write(self, {rel_path: self._read_baselines[rel_path]}, write)
        # 锁顺序在全仓库统一为「线程锁 → 文件锁」。反过来会和 batch_changes、
        # checked_write、出装搭配等既有调用方互相等待而永久死锁。
        with configuration_lock(self.config_dir), _config_write_lock(self):
            return write()
    return wrapped


@dataclass(frozen=True)
class EntityOrigin:
    """某个实体文件实际生效的来源层与内容版本。

    ``layer`` 为空串表示该实体不存在（两层都没有）；``version`` 为 None
    表示这一层的文件没有 content_version（未参与在线下发的类型都是如此）。
    """

    layer: str
    version: int | None


class SystemContentProtected(PermissionError):
    """试图在用户模式下删除 system 层内容

    系统内容属于开发者提供的初始版本，用户模式（拿不到 system 编辑权限）
    只能改值、复制、另存为、新建，或走激活机制停用，不能删除。
    要真正删除必须切到开发模式（``LVJIANG_DEV_MODE=1`` 或仓库带 .git）。
    """


# ─── 解析器 ──────────────────────────────────────────────

class ConfigResolver:
    """system/local 两层配置解析器

    不带参构造时各层根目录动态取自 constants（monkeypatch 友好）；
    测试可显式传入 tmp_path 与 dev_mode 构造隔离实例。
    """

    def __init__(
        self,
        system_dir: Path | str | None = None,
        local_dir: Path | str | None = None,
        dev_mode: bool | None = None,
        track_content: bool = True,
        config_dir: Path | None = None,
    ):
        self._system_dir = Path(system_dir) if system_dir else None
        self._local_dir = Path(local_dir) if local_dir else None
        self._dev_mode = dev_mode if dev_mode is not None else self._compute_dev_mode()
        self.track_content = track_content
        # 逻辑安装上下文与实际配置层位置分离；锁、索引和基底不反推父目录。
        self.config_dir = config_dir if config_dir is not None else constants.CONFIG_DIR
        self._read_baselines: dict = {}
        self._listeners: list[Callable[[str], None]] = []
        self._batch_listeners: list[Callable[[tuple[str, ...]], None]] = []
        # YAML 解析结果按文件缓存；返回时必须深拷贝，因为
        # save_merged 等调用方会就地修改读到的文档。
        self._yaml_cache: dict[
            str, tuple[tuple[int, int], dict]
        ] = {}

    @staticmethod
    def _compute_dev_mode() -> bool:
        """计算开发模式：环境变量强制 > .git 探测"""
        env = os.environ.get("LVJIANG_DEV_MODE", "").strip().lower()
        if env in ("1", "true", "yes"):
            return True
        if env in ("0", "false", "no"):
            return False
        return (constants.PROJECT_ROOT / ".git").exists()

    # ─── 层根目录与模式 ─────────────────────────────────

    @property
    def system_dir(self) -> Path:
        if self._system_dir is not None:
            return self._system_dir
        return get_config_system_dir(self.config_dir)

    @property
    def local_dir(self) -> Path:
        if self._local_dir is not None:
            return self._local_dir
        return get_config_local_dir(self.config_dir)

    def is_dev_mode(self) -> bool:
        """开发模式（写 system）or 用户模式（写 local）

        构造时已计算并缓存，此处直接返回。
        """
        return self._dev_mode


    @staticmethod
    def _safe_path(root: Path, rel_path: str, *, allow_empty: bool = False) -> Path:
        """解析相对配置路径并强制约束在 root 目录内，防止路径穿越绕过层隔离。"""
        if not rel_path:
            if allow_empty:
                return root
            raise ValueError("配置路径不能为空")
        if "\\" in rel_path or rel_path.startswith("/") or ":" in rel_path:
            raise ValueError(f"非法配置路径: {rel_path}")
        rel = Path(rel_path)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"配置路径禁止越界访问: {rel_path}")
        target = root / rel
        root_resolved = root.resolve()
        target_resolved = target.resolve()
        if not target_resolved.is_relative_to(root_resolved):
            raise ValueError(f"配置路径逃逸根目录: {rel_path}")
        return target

    def write_dir(self, rel_dir: str = "") -> Path:
        """当前模式的可写目录（确保存在），编辑器默认目录等场景用"""
        root = self.system_dir if self.is_dev_mode() else self.local_dir
        target = self._safe_path(root, rel_dir, allow_empty=True)
        target.mkdir(parents=True, exist_ok=True)
        return target

    # ─── 失效通知 ────────────────────────────────────────

    def clear_read_cache(self) -> None:
        """外部完整配置快照应用后使读取缓存失效，不改变层优先级或监听器。"""
        self._yaml_cache.clear()

    def reset_edit_baselines(self) -> None:
        """显式刷新编辑上下文时放弃旧读盘基线，不用于后台安装通知。"""
        self._read_baselines.clear()

    def renew_edit_baselines(self, rel_paths: Iterable[str]) -> list[str]:
        """把给定文件的编辑基线重设为当前磁盘内容，返回实际刷新了哪些。

        「基线」的语义是「编辑开始时用户看到的内容」。只在进程首次读取时
        记录会让基线停留在启动那一刻：之后磁盘被在线下发、另一个实例或
        外部编辑器改过，重新打开编辑器虽然读到了新内容（对话框会 reload），
        保存时却仍拿启动时的旧字节比对，把**打开前**就发生的改动误判成
        「编辑期间磁盘被改」。

        与 :meth:`reset_edit_baselines` 的区别：只覆盖调用方点名的文件，
        不清空其它文件——同时打开的场景/布局编辑器仍在用它们做并发检查。
        真正在打开之后发生的写入仍会被 ``checked_write`` 发现。
        """
        from .conflicts import file_baseline
        from .content import configuration_lock

        refreshed: list[str] = []
        if not self.track_content:
            return refreshed
        with configuration_lock(self.config_dir), _config_write_lock(self):
            for rel_path in rel_paths:
                spec = versioning.spec_for(rel_path)
                if spec is None or not spec.has_content_version:
                    continue
                self._read_baselines[rel_path] = file_baseline(self, rel_path)
                refreshed.append(rel_path)
        return refreshed

    def add_change_listener(self, cb: Callable[[str], None]):
        if cb not in self._listeners:
            self._listeners.append(cb)

    def remove_change_listener(self, cb: Callable[[str], None]):
        if cb in self._listeners:
            self._listeners.remove(cb)

    def add_batch_change_listener(self, cb: Callable[[tuple[str, ...]], None]):
        if cb not in self._batch_listeners:
            self._batch_listeners.append(cb)

    @classmethod
    def for_single_directory(cls, directory: Path | str) -> ConfigResolver:
        """独立模型/规则目录：单层直写，自己的锁，不参与客户端修订索引。"""
        root = Path(directory)
        return cls(system_dir=root, local_dir=root, dev_mode=True,
                   config_dir=root, track_content=False)

    def _notify(self, rel_path: str, *, strict: bool = False):
        self.notify_changes((rel_path,), strict=strict)

    def notify_changes(self, paths: tuple[str, ...], *, strict: bool = False, refresh_content: bool = True):
        # 批次内读取仍需立即看到刚写入的文件；索引与监听通知在批次结束时合并。
        batches = _write_batches.get()
        batch = batches.get(id(self)) if batches is not None else None
        if batch is not None:
            batch.update(dict.fromkeys(paths))
            for rel_path in paths:
                for root in (self.system_dir, self.local_dir):
                    self._yaml_cache.pop(str(root / rel_path), None)
            return
        if paths and self.track_content and refresh_content:
            from .content import content_changed
            content_changed(self)
        # 写入路径主动失效，补上“同一 mtime tick 内写入了
        # 同尺寸内容”这个 stat 印记无法区分的极端情况。
        for rel_path in paths:
            for root in (self.system_dir, self.local_dir):
                self._yaml_cache.pop(str(root / rel_path), None)
        callbacks: list[tuple[Callable[..., None], Any]] = [(cb, paths) for cb in self._batch_listeners]
        callbacks.extend((cb, path) for path in paths for cb in self._listeners)
        for cb, argument in callbacks:
            try:
                cb(argument)
            except Exception as e:  # noqa: BLE001 监听器异常不阻断写入方
                if strict:
                    raise
                logger.warning(f"配置变更监听器异常: {e}")

    @contextmanager
    def batch_changes(self):
        """一轮多文件保存只维护一次索引；部分写入后失败也必须通知失效。"""
        from .content import configuration_lock
        batches = _write_batches.get() or {}
        if id(self) in batches:
            yield
            return
        with configuration_lock(self.config_dir):
            changed: dict[str, None] = {}
            token = _write_batches.set({**batches, id(self): changed})
            try:
                yield
            finally:
                _write_batches.reset(token)
                if changed:
                    self.notify_changes(tuple(changed))

    # ─── 实体文件（整文件影子）───────────────────────────

    def resolve_read(self, rel_path: str) -> Path | None:
        """实体读解析：local 影子 → system

        local 恒为最高优先级——用户自己改过的东西，任何在线下发都不该盖掉。
        """
        self._remember_baseline(rel_path)
        local = self._safe_path(self.local_dir, rel_path)
        if local.exists():
            return local
        system = self._safe_path(self.system_dir, rel_path)
        return system if system.exists() else None

    def _remember_baseline(self, rel_path: str) -> None:
        spec = versioning.spec_for(rel_path)
        if self.track_content and spec is not None and spec.has_content_version and rel_path not in self._read_baselines:
            from .conflicts import file_baseline
            self._read_baselines[rel_path] = file_baseline(self, rel_path)

    def describe_entity(self, rel_path: str) -> EntityOrigin:
        """这个实体实际来自哪一层、版本多少——供编辑器把来源显示给人看。

        日志只在文件第一次被顶替时留一条，人不会盯着日志编辑配置；编辑器
        里直接标出「来源 / 版本号」，才是开发者与用户都能随时"意识到"自己
        正在看哪一份的办法。
        """
        path = self.resolve_read(rel_path)
        if path is None:
            return EntityOrigin(layer="", version=None)
        if path == self._safe_path(self.local_dir, rel_path):
            layer = LAYER_LOCAL
        else:
            layer = LAYER_SYSTEM
        return EntityOrigin(layer=layer, version=versioning.read_version(path))

    def list_entity_origins(self, rel_path: str) -> tuple[EntityOrigin, ...]:
        """列出实体在各配置层实际存在的副本，按读取优先级排序。

        与 :meth:`describe_entity` 的区别是：后者只回答当前生效的是谁；本方法
        同时保留被遮蔽的 system 副本，供界面解释完整版本关系。
        """
        candidates = (
            (LAYER_LOCAL, self.local_dir / rel_path),
            (LAYER_SYSTEM, self.system_dir / rel_path),
        )
        return tuple(
            EntityOrigin(layer=layer, version=versioning.read_version(path))
            for layer, path in candidates
            if path.is_file()
        )

    def enumerate_entities(self, rel_dir: str, pattern: str, *,
                           include_internal: bool = False) -> list[str]:
        """枚举实体文件名：system ∪ local 并集，跳过 _ 前缀

        ``include_internal=True`` 时保留 ``_`` 前缀文件。发现层要跳过它们
        （编辑器临时运行、录制产物不该注册成脚本），但文件树是「磁盘上有
        什么就显示什么」，藏起来反而让人找不到自己刚录的东西。

        """
        names: set[str] = set()
        for root in (self.system_dir, self.local_dir):
            base = root / rel_dir
            if not base.is_dir():
                continue
            for p in base.glob(pattern):
                if p.is_file() and (include_internal
                                    or not p.name.startswith("_")):
                    names.add(p.name)
        return sorted(names)

    def enumerate_entity_tree(self, rel_dir: str, pattern: str, *,
                              include_internal: bool = False) -> list[str]:
        """递归枚举实体，返回**相对 rel_dir 的 posix 路径**（含子目录）。

        与 :meth:`enumerate_entities` 的区别只在递归与返回形态：后者只扫一层
        且返回裸文件名，够用于「某个目录下有哪些场景/布局」，但文件树要展示
        ``subcall/`` ``batch/`` 这些子目录，需要带路径的全集。

        合并、遮蔽、``_`` 前缀跳过的规则与单层版本完全一致——刻意复用
        它逐目录调用，避免两套枚举对「哪些文件算数」给出不同答案。
        """
        results: list[str] = []
        seen_dirs: set[str] = set()

        def walk(sub: str) -> None:
            if sub in seen_dirs:
                return
            seen_dirs.add(sub)
            full = f"{rel_dir}/{sub}" if sub else rel_dir
            for name in self.enumerate_entities(
                    full, pattern, include_internal=include_internal):
                results.append(f"{sub}/{name}" if sub else name)
            # 子目录同样取并集：local 可以新建 system 没有的目录
            child_names: set[str] = set()
            for root in (self.system_dir, self.local_dir):
                base = root / full
                if not base.is_dir():
                    continue
                for d in base.iterdir():
                    if not d.is_dir() or d.name.startswith("."):
                        continue
                    if include_internal or not d.name.startswith("_"):
                        child_names.add(d.name)
            for name in sorted(child_names):
                walk(f"{sub}/{name}" if sub else name)

        walk("")
        return sorted(results)

    def _layer_root(self, layer: str | None, default: Path) -> Path:
        """把显式指定的层解析成根目录。

        只有开发模式可以指定层（system 或 local）；用户模式只允许 local
        ——它本来就只能写 local，显式说一遍不是开口子。
        """
        if layer is None:
            return default
        if layer == LAYER_LOCAL:
            return self.local_dir
        if layer == LAYER_SYSTEM and self.is_dev_mode():
            return self.system_dir
        raise PermissionError(f"当前模式不允许写入 {layer} 层")

    def local_only_layer(self, rel_path: str) -> str | None:
        """开发模式下，已有且只存在于 local 的实体继续写回 local。"""
        if (self.is_dev_mode() and (self.local_dir / rel_path).is_file()
                and not (self.system_dir / rel_path).exists()):
            return LAYER_LOCAL
        return None

    @_configuration_write
    def write_entity(self, rel_path: str, data: str | bytes, *,
                     force: bool = False,
                     layer: str | None = None) -> Path:
        """按模式写实体文件（开发→system，用户→local 影子）

        ``layer`` 显式指定目标层：开发者可以把自己的私有规则组之类放进
        local 而不写进随包的 system（见 :meth:`_layer_root`）。

        实体实际修改时自动递增目标文件 content_version；新文件从 1 起步。
        修订号不参与来源仲裁，local 影子恒为最高优先级。
        ``force`` 关掉下面的空操作检测，用于「用户明确要求生成 local 影子」
        （脚本编辑器的「复制到本地以修改」）。这种场景内容本来就与系统一致，
        不强制的话一个字节都不会落盘，用户点完发现还是不能编辑。
        """
        root = self._layer_root(
            layer, self.system_dir if self.is_dev_mode() else self.local_dir)
        target = self._safe_path(root, rel_path)
        spec = versioning.spec_for(rel_path)
        if isinstance(data, str) and spec is not None and spec.has_content_version:
            # 先对齐当前修订号检测空操作，再在真正修改时递增。
            current = self.resolve_read(rel_path)
            previous = target if target.exists() else current
            version = (versioning.read_version(previous) if previous is not None else None) or 0
            data = versioning.with_version(data, Path(rel_path).suffix, version or 1)
        if (not force or target.exists()) and self._write_is_noop(rel_path, target, data):
            # 内容与「不写的话会读到的那一份」完全一致 —— 不落盘。
            #
            # 用户模式下这一步尤其要紧：照写会给一个其实没改过的文件生成
            # local 影子，而实体文件是**整文件影子**（local 有就完全顶掉
            # system，不合并），于是这个文件从此收不到任何系统更新
            # 与在线下发。场景编辑器里"什么都没改、随手点一下保存"就会
            # 把整个布局的场景全冻住，代价与操作的随意程度完全不匹配。
            return target

        if isinstance(data, str) and spec is not None and spec.has_content_version:
            next_version = (versioning.read_version(target) or 0) + 1 if target.exists() else 1
            data = versioning.with_version(data, Path(rel_path).suffix, next_version)

        from .mutation_hooks import (
            ACTION_WRITE,
            MAX_BEFORE_DATA_BYTES,
            PIPELINE_CONFIG,
            AssetMutationEvent,
            emit_mutation,
            has_mutation_listeners,
        )

        observe = has_mutation_listeners()
        before_data: bytes | None = None
        if observe and target.is_file():
            try:
                if target.stat().st_size <= MAX_BEFORE_DATA_BYTES:
                    before_data = target.read_bytes()
            except OSError:
                before_data = None
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            atomic_write_bytes(target, data, prefix=".config_")
        else:
            atomic_write_text(target, data, prefix=".config_")
        self._notify(rel_path)
        if observe:
            actual_layer = LAYER_LOCAL if root == self.local_dir else LAYER_SYSTEM
            raw_bytes = data if isinstance(data, bytes) else data.encode("utf-8")
            emit_mutation(AssetMutationEvent(
                pipeline=PIPELINE_CONFIG,
                rel_path=rel_path,
                layer=actual_layer,
                action=ACTION_WRITE,
                data=raw_bytes,
                before_data=before_data,
                origin="save",
                resolver=self,
            ))
        return target

    def _write_is_noop(self, rel_path: str, target: Path,
                       data: str | bytes) -> bool:
        """写下去会不会改变「读到的内容」——不会就没必要落盘。

        分两种情形，都要求结果与写之后严格一致，宁可多写不可错判：

        1. 目标文件已存在：与它比对，相同即纯粹的空操作。
        2. 目标文件不存在：只有**用户模式**才比较——此时目标是 local 影子，
           跳过写入后 resolve_read 仍会解析到当前那一层（system），
           内容一致则读到的东西不变。开发模式不能这样判：目标是 system，
           而 resolve_read 可能解析到 local 影子，拿它比对会把"作者要新建
           系统文件"这件事误判成空操作。

        文本一律用 ``read_text`` 比对，**不能逐字节比**：仓库里的配置文件是
        LF，但工作区可能被外部工具或历史遗留写成 CRLF；拿入参的 ``\n`` 去和盘上的
        ``\r\n`` 比会一直不相等，空操作检测整个失效——本函数要防的"随手点一下
        保存就把整个布局冻成 local 影子"在 Windows 上照旧发生。``read_text`` 的
        通用换行会把两侧都归一到 ``\n``，与内部统一的 LF 入参恰好对称。
        二进制（参考图等）不涉及换行转换，仍逐字节比。
        """
        def _same(path: Path) -> bool:
            try:
                if isinstance(data, bytes):
                    return path.read_bytes() == data
                previous = path.read_text(encoding="utf-8")
                spec = versioning.spec_for(rel_path)
                if spec is not None and spec.has_content_version:
                    if path.suffix == ".json":
                        import json
                        before, after = json.loads(previous), json.loads(data)
                        if isinstance(before, dict) and isinstance(after, dict):
                            before.pop("content_version", None)
                            after.pop("content_version", None)
                            return before == after
                    def payload(text):
                        return "\n".join(line for line in text.splitlines()
                                         if not line.startswith("content_version:")).strip()
                    return payload(previous) == payload(data)
                return previous == data
            except (OSError, UnicodeDecodeError):
                return False

        if target.exists():
            return _same(target)
        if self.is_dev_mode():
            return False
        current = self.resolve_read(rel_path)
        return _same(current) if current is not None else False

    def is_system_entity(self, rel_path: str) -> bool:
        """该实体是否属于系统内容（供 UI 判断能否删除/重命名）

        远程下发的实体同样算系统内容——它也是作者提供的、用户没写过的东西，
        「系统内容不允许用户删除」这条约定对它一样成立（见本模块「删除：
        默认禁止」相关文档）。否则远程新增的调律规则会变成用户可删，
        删掉之后下次同步又回来，行为莫名其妙。
        """
        return self._safe_path(self.system_dir, rel_path).exists()

    def ensure_entity_deletable(self, rel_path: str) -> None:
        """在删除或重命名实体前校验当前身份是否有权限。

        重命名通常是“先写新文件，再删旧文件”。调用方必须在写入新文件前
        执行本检查，避免删除被拒绝后留下半成品。
        """
        if not self.is_dev_mode() and self.is_system_entity(rel_path):
            raise SystemContentProtected(
                f"{rel_path} 由系统配置提供，用户模式下不可删除或重命名；"
                f"如需停用请使用启用开关/展示勾选")

    @_configuration_write
    def delete_entity(self, rel_path: str, *, layer: str | None = None):
        """按模式删实体：开发→直删 system；用户→只删自己的 local 影子

        用户模式下若 system 存在同名文件，抛 :class:`SystemContentProtected`：
        系统内容不允许用户删除。想让它不出现请走激活机制（调律规则的启用
        开关、脚本的展示勾选），需要真删就切到开发模式。

        ``layer`` 显式指定要删哪一层的文件（规则同 :meth:`write_entity`）。
        """
        from .mutation_hooks import (
            ACTION_DELETE,
            MAX_BEFORE_DATA_BYTES,
            PIPELINE_CONFIG,
            AssetMutationEvent,
            emit_mutation,
            has_mutation_listeners,
        )

        observe = has_mutation_listeners()
        deleted_layer: str | None = None
        before_data: bytes | None = None

        def _capture_before(path: Path) -> bytes | None:
            if not observe:
                return None
            try:
                if path.stat().st_size <= MAX_BEFORE_DATA_BYTES:
                    return path.read_bytes()
            except OSError:
                return None
            return None

        if layer is not None:
            root = self._layer_root(layer, self.system_dir)
            target = self._safe_path(root, rel_path)
            if not self.is_dev_mode():
                self.ensure_entity_deletable(rel_path)
            if target.exists():
                before_data = _capture_before(target)
                target.unlink()
                deleted_layer = LAYER_LOCAL if root == self.local_dir else LAYER_SYSTEM
        elif self.is_dev_mode():
            target = self._safe_path(self.system_dir, rel_path)
            if target.exists():
                before_data = _capture_before(target)
                target.unlink()
                deleted_layer = LAYER_SYSTEM
        else:
            self.ensure_entity_deletable(rel_path)
            local = self._safe_path(self.local_dir, rel_path)
            if local.exists():
                before_data = _capture_before(local)
                local.unlink()
                deleted_layer = LAYER_LOCAL
        self._notify(rel_path)
        if observe and deleted_layer is not None:
            emit_mutation(AssetMutationEvent(
                pipeline=PIPELINE_CONFIG,
                rel_path=rel_path,
                layer=deleted_layer,
                action=ACTION_DELETE,
                data=None,
                before_data=before_data,
                origin="delete",
                resolver=self,
            ))

    @_configuration_write
    def revert_entity_to_system(self, rel_path: str) -> bool:
        """撤掉 local 影子，让实体回到系统那一份；返回是否真删了影子

        与 :meth:`delete_entity` 是两回事：这不是删除实体，是**放弃自己的
        覆盖**。所以只在系统有同名内容时才允许——没有的话删掉 local 就等于
        把实体整个抹掉，那条路归 delete_entity 管（用户模式下会被
        SystemContentProtected 拦下）。

        没有这个操作，「复制到本地以修改」就是一条单行道：用户复制完发现
        改坏了，既删不掉（系统内容受保护）也回不去。
        """
        if not self.is_system_entity(rel_path):
            raise SystemContentProtected(
                f"{rel_path} 没有系统版本，无法还原")
        local = self._safe_path(self.local_dir, rel_path)
        if not local.is_file():
            return False
        from .mutation_hooks import (
            ACTION_REVERT,
            MAX_BEFORE_DATA_BYTES,
            PIPELINE_CONFIG,
            AssetMutationEvent,
            emit_mutation,
            has_mutation_listeners,
        )

        observe = has_mutation_listeners()
        before_data: bytes | None = None
        if observe:
            try:
                if local.stat().st_size <= MAX_BEFORE_DATA_BYTES:
                    before_data = local.read_bytes()
            except OSError:
                before_data = None
        local.unlink()
        self._notify(rel_path)
        if observe:
            emit_mutation(AssetMutationEvent(
                pipeline=PIPELINE_CONFIG,
                rel_path=rel_path,
                layer=LAYER_LOCAL,
                action=ACTION_REVERT,
                data=None,
                before_data=before_data,
                origin="revert",
                resolver=self,
            ))
        return True

    # ─── 聚合键值文件（键级 diff 深合并）──────────────────

    def _load_yaml(self, path: Path) -> dict:
        for root in (self.system_dir, self.local_dir):
            if path.is_relative_to(root):
                self._remember_baseline(path.relative_to(root).as_posix())
                break
        try:
            stat = path.stat()
        except OSError:
            return {}
        stamp = (stat.st_mtime_ns, stat.st_size)
        cache_key = str(path)
        cached = self._yaml_cache.get(cache_key)
        if cached is not None and cached[0] == stamp:
            return deepcopy(cached[1])
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            doc = data if isinstance(data, dict) else {}
        except Exception as e:  # noqa: BLE001
            logger.error(f"配置解析失败 {path}: {e}")
            doc = {}
        self._yaml_cache[cache_key] = (stamp, doc)
        return deepcopy(doc)

    def load_system(self, rel_path: str) -> dict:
        """只读 system 层文档（不合并 local）

        UI 判断某个条目是不是系统内容时用：系统内容用户不允许删除，
        对应的删除按钮应置灰并给出停用替代方案。
        """
        return self._load_yaml(self._safe_path(self.system_dir, rel_path))

    def load_local(self, rel_path: str) -> dict:
        """只读 local 层原始文档，供需要分层 schema 迁移的聚合配置使用。"""
        return self._load_yaml(self._safe_path(self.local_dir, rel_path))

    def load_merged(self, rel_path: str) -> dict:
        """聚合读：system 有效基底 ← local diff 深合并。"""
        base = self._load_yaml(self._safe_path(self.system_dir, rel_path))
        overlay_path = self._safe_path(self.local_dir, rel_path)
        if not overlay_path.exists():
            return base
        registry = REGISTRY_LIST_PATHS.get(rel_path, ())
        identity = REGISTRY_LIST_IDENTITY.get(rel_path, {})
        return merge_doc(base, self._load_yaml(overlay_path), registry,
                         identity=identity)

    @_configuration_write
    def save_merged(self, rel_path: str, full_doc: dict, *,
                    base_doc: dict | None = None,
                    registry: tuple[str, ...] | None = None):
        """聚合写：开发→全量写 system；用户→逆向求 diff 写 local
        （diff 为空则删 local 覆盖文件）

        **入参必须是完整文档**，不是「本次要改的那几个键」。
        compute_diff 把「system 有而入参没有」的键判成用户删除，只传部分键会
        把其余顶层键写进 __deleted__ 永久抹掉；开发模式更直接——全量写 system
        会把没传的键从系统配置里删掉。正确写法是先 load_merged 取回完整文档，
        改需要改的键再整个传回来。

        删除受白名单约束：未在 DELETABLE_PATHS 声明的路径，即使入参里少了某个
        键也不会被删掉，只记 warning。这既挡住「调用方只传部分文档」的误删，
        也贯彻「不允许用户删除系统内容」的产品约定。
        """
        def _dump(doc: dict) -> str:
            return yaml.dump(doc, allow_unicode=True,
                             default_flow_style=False, sort_keys=False)

        if self.is_dev_mode():
            self.write_entity(rel_path, _dump(full_doc))
            return
        else:
            base = (deepcopy(base_doc) if base_doc is not None
                    else self._load_yaml(
                        self._safe_path(self.system_dir, rel_path)))
            diff = compute_diff(
                base, full_doc, (registry if registry is not None
                                 else REGISTRY_LIST_PATHS.get(rel_path, ())),
                deletable=DELETABLE_PATHS.get(rel_path, ()),
                protected=PROTECTED_LIST_PATHS.get(rel_path, {}),
                identity=REGISTRY_LIST_IDENTITY.get(rel_path, {}))
            overlay_path = self.local_dir / rel_path
            if diff:
                text = _dump(diff)
                if versioning.spec_for(rel_path) is not None:
                    self.write_entity(rel_path, text)
                    return
                if (overlay_path.exists()
                        and overlay_path.read_text(encoding="utf-8") == text):
                    return
                from .mutation_hooks import (
                    ACTION_WRITE,
                    MAX_BEFORE_DATA_BYTES,
                    PIPELINE_CONFIG,
                    AssetMutationEvent,
                    emit_mutation,
                    has_mutation_listeners,
                )

                observe = has_mutation_listeners()
                before_data: bytes | None = None
                if observe and overlay_path.is_file():
                    try:
                        if overlay_path.stat().st_size <= MAX_BEFORE_DATA_BYTES:
                            before_data = overlay_path.read_bytes()
                    except OSError:
                        before_data = None
                overlay_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(overlay_path, text, prefix=".config_")
                if observe:
                    emit_mutation(AssetMutationEvent(
                        pipeline=PIPELINE_CONFIG,
                        rel_path=rel_path,
                        layer=LAYER_LOCAL,
                        action=ACTION_WRITE,
                        data=text.encode("utf-8"),
                        before_data=before_data,
                        origin="save",
                        resolver=self,
                    ))
            elif overlay_path.exists():
                from .mutation_hooks import (
                    ACTION_REVERT,
                    MAX_BEFORE_DATA_BYTES,
                    PIPELINE_CONFIG,
                    AssetMutationEvent,
                    emit_mutation,
                    has_mutation_listeners,
                )

                observe = has_mutation_listeners()
                before_data = None
                if observe and overlay_path.is_file():
                    try:
                        if overlay_path.stat().st_size <= MAX_BEFORE_DATA_BYTES:
                            before_data = overlay_path.read_bytes()
                    except OSError:
                        before_data = None
                overlay_path.unlink()
                if observe:
                    emit_mutation(AssetMutationEvent(
                        pipeline=PIPELINE_CONFIG,
                        rel_path=rel_path,
                        layer=LAYER_LOCAL,
                        action=ACTION_REVERT,
                        data=None,
                        before_data=before_data,
                        origin="revert",
                        resolver=self,
                    ))
            else:
                return  # 本来就没有覆盖层，也不需要建
        self._notify(rel_path)

    def resolve_layer_path(self, rel_path: str, *, layer: str) -> Path:
        """按指定层解析并校验安全的物理落盘路径（供插件/恢复投影复用）。"""
        root = self._layer_root(layer, self.local_dir)
        return self._safe_path(root, rel_path)

    @_configuration_write
    def write_raw_layer(
        self,
        rel_path: str,
        content: bytes | str,
        *,
        layer: str,
        emit: bool = False,
        origin: str = "restore",
    ) -> tuple[Path, bytes | None]:
        """在配置写锁保护下将原始内容原子写入指定层，返回 ``(target, previous_bytes)``。

        面向插件（如配置历史恢复）提供的受控写回原语：自动获取进程级与线程级配置锁、
        拦截非开发模式写系统层，并在写盘后触发变更通知。
        """
        if layer == LAYER_SYSTEM and not self.is_dev_mode():
            raise PermissionError("当前非开发模式，不允许写入系统层配置")
        root = self._layer_root(layer, self.local_dir)
        target = self._safe_path(root, rel_path)
        previous: bytes | None = None
        if target.is_file():
            try:
                previous = target.read_bytes()
            except OSError:
                previous = None
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            atomic_write_bytes(target, content, prefix=".config_")
            raw_bytes = content
        else:
            atomic_write_text(target, content, prefix=".config_")
            raw_bytes = content.encode("utf-8")
        self._notify(rel_path)
        if emit:
            from .mutation_hooks import (
                ACTION_WRITE,
                PIPELINE_CONFIG,
                AssetMutationEvent,
                emit_mutation,
                has_mutation_listeners,
            )

            if has_mutation_listeners():
                actual_layer = LAYER_LOCAL if root == self.local_dir else LAYER_SYSTEM
                emit_mutation(AssetMutationEvent(
                    pipeline=PIPELINE_CONFIG,
                    rel_path=rel_path,
                    layer=actual_layer,
                    action=ACTION_WRITE,
                    data=raw_bytes,
                    before_data=previous,
                    origin=origin,
                    resolver=self,
                ))
        return target, previous


class OverlayConfigResolver:
    """运行期叠加解析器：仅对 ``templates/`` 优先查任务包，其余全部透传基础解析器。

    用于独立任务包运行态：避免污染全局 ConfigResolver，同时让 TemplateStore
    自然按「任务包 templates/ → 全局 templates/」顺序查找模板图。
    """

    def __init__(self, base: ConfigResolver, package_resolver: ConfigResolver):
        self._base = base
        self._package = package_resolver

    def resolve_read(self, rel_path: str) -> Path | None:
        if rel_path.startswith("templates/"):
            hit = self._package.resolve_read(rel_path)
            if hit is not None:
                return hit
        return self._base.resolve_read(rel_path)

    def exists(self, rel_path: str) -> bool:
        return self.resolve_read(rel_path) is not None

    def clear_read_cache(self) -> None:
        self._package.clear_read_cache()
        self._base.clear_read_cache()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


# ─── 模块级单例与线程级作用域 ─────────────────────────────

_resolver: ConfigResolver | None = None
_scoped_resolver: ContextVar[ConfigResolver | OverlayConfigResolver | None] = ContextVar(
    "scoped_config_resolver", default=None,
)


def set_scoped_resolver(resolver: ConfigResolver | OverlayConfigResolver | None):
    """设置当前上下文的配置解析器并返回恢复 token。"""
    return _scoped_resolver.set(resolver)


def reset_scoped_resolver(token) -> None:
    """按 token 恢复上下文配置解析器。"""
    _scoped_resolver.reset(token)


@contextmanager
def use_resolver(resolver: ConfigResolver | OverlayConfigResolver | None):
    """在上下文内临时切换 get_resolver() 返回值，退出时必定还原。"""
    token = _scoped_resolver.set(resolver)
    try:
        yield
    finally:
        _scoped_resolver.reset(token)


def get_resolver() -> ConfigResolver:
    """配置读取入口：未进入作用域时直接返回进程级单例。"""
    scoped = _scoped_resolver.get()
    if scoped is not None:
        return scoped  # type: ignore[return-value]
    return get_root_resolver()


def get_root_resolver() -> ConfigResolver:
    """进程级配置解析器单例；任务与界面读盘共用同一实例。"""
    global _resolver
    if _resolver is None:
        _resolver = ConfigResolver()
    return _resolver


# ─── 便捷函数：app.yaml ────────────────────────────────

_APP_CONFIG_REL = "app.yaml"


def load_app_config() -> dict:
    """读取 app.yaml 的 system←local 合并视图（解析失败返回空 dict）

    一律走根解析器：环境列表、方案、Agent 等是**全局配置事实**，不能被某个
    编辑器/任务包的临时作用域切走（否则任务包打开期间脚本的 env 校验会全部失效）。
    """
    try:
        return get_root_resolver().load_merged(_APP_CONFIG_REL)
    except Exception as e:  # noqa: BLE001 配置缺失/损坏不应阻断启动
        logger.error(f"加载 app.yaml 失败: {e}")
        return {}


def save_app_config(
    input_sim: dict,
    delay_params: dict,
    envs: list | None = None,
    android_apps: dict | None = None,
) -> None:
    """保存输入模拟 + 延迟参数 + 环境列表到 app.yaml

    读-改-写全量：先取合并视图再改这几个键。save_merged 的入参语义是**完整
    文档**，只传自己关心的键会让 compute_diff 把其余键判成「用户删除」写进
    __deleted__，系统新增的顶层键一保存就永久消失。

    显示文本（``envs[].name`` / ``delay_params.*.label``）按 ``localized`` 的
    约定与磁盘上的原值对齐后再写：界面只把当前语言解析成字符串交给这里，
    若直接整体落盘，随包分发的中英双语就会被抹成单语言。
    """
    data = load_app_config()
    data["input_simulation"] = input_sim
    data["delay_params"] = preserve_mapping_field(
        data.get("delay_params"), delay_params, text_field="label")
    if envs is not None:
        data["envs"] = preserve_sequence(
            data.get("envs"), envs, key_field="key", text_field="name")
    if android_apps is not None:
        data["apps"] = android_apps
        # 保存一次即完成旧键迁移。
        data.pop("android_apps", None)
    get_root_resolver().save_merged(_APP_CONFIG_REL, data)


def save_app_config_node(key: str, value: object) -> None:
    """只改 app.yaml 的一个顶层键，其余键原样保留。

    同样是读-改-写全量：save_merged 的入参语义是**完整文档**，直接传
    ``{key: value}`` 会把其余顶层键判成用户删除。
    """
    data = load_app_config()
    data[key] = value
    get_root_resolver().save_merged(_APP_CONFIG_REL, data)


def load_available_envs() -> list[tuple[str, str]]:
    """从 app.yaml 读取可用环境列表，返回 [(key, display_name), ...]

    ``name`` 允许是纯字符串（用户自建）或按语言取值的映射（随包分发的系统
    内容）；这里统一解析成当前界面语言的一个字符串，调用方只处理 str。
    """
    app = load_app_config()
    envs = app.get("envs", [])
    if not isinstance(envs, list):
        return [("desktop", "桌面")]
    result: list[tuple[str, str]] = []
    for item in envs:
        if isinstance(item, dict) and "key" in item:
            key = str(item["key"])
            name = resolve_localized(item.get("name"), fallback=key)
            result.append((key, name))
    return result or [("desktop", "桌面")]
