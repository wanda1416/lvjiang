"""User execution leases: 同一用户不被多实例互相覆盖。

实例级主节点/只读语义已移除：共享配置由 content_version 基线与覆盖确认保护，
任务数据由这里的用户占用锁保护。"""
from __future__ import annotations

import os
import tempfile
import threading
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import Any

from fasteners import InterProcessLock

from .fs_util import lock_file
from .paths import config_directory, session_directory


class AccessDeniedError(RuntimeError):
    pass


_mutex = threading.RLock()
_held: set[str] = set()
_authorized: ContextVar[frozenset[str]] = ContextVar("execution_users", default=frozenset())

LockKeyResolver = Callable[
    [str, Path | None, Mapping[str, Any] | None],
    list[tuple[str, str]],
]
_lock_key_resolver: LockKeyResolver | None = None


class Lease:
    def __init__(self, path: Path):
        self.key = os.path.normcase(str(path.resolve()))
        self.lock = InterProcessLock(self.key)
        self.acquired = False

    def acquire(self) -> bool:
        with _mutex:
            if self.acquired or self.key in _held:
                return False
            Path(self.key).parent.mkdir(parents=True, exist_ok=True)
            if not self.lock.acquire(blocking=False):
                # fasteners 获取失败时不会关闭它刚打开的文件句柄；每次被占用
                # 都会漏一个，长跑或严格告警环境下会累积并报 ResourceWarning。
                self._close_lockfile()
                return False
            _held.add(self.key)
            self.acquired = True
            return True

    def _close_lockfile(self) -> None:
        lockfile = getattr(self.lock, "lockfile", None)
        if lockfile is None:
            return
        try:
            lockfile.close()
        finally:
            self.lock.lockfile = None

    def __del__(self):  # pragma: no cover - 仅兜底漏调 release 的场景
        try:
            self._close_lockfile()
        except Exception:  # noqa: BLE001 - 析构期任何异常都不能外抛
            pass

    def release(self) -> None:
        with _mutex:
            if self.acquired:
                self.lock.release()
                self.acquired = False
                _held.discard(self.key)
            self._close_lockfile()

    @contextmanager
    def authorized(self):
        if not self.acquired:
            raise AccessDeniedError("用户执行锁已释放")
        token = _authorized.set(_authorized.get() | {self.key})
        try:
            yield
        finally:
            _authorized.reset(token)


_instance: Lease | None = None
_readonly = False


def initialize_instance(root: Path, *, readonly: bool = False) -> None:
    """初始化实例身份：抢占式——谁先拿到实例锁谁是主节点。

    抢不到的实例成为只读节点，它只放弃全局热键与 MCP 服务，**不锁任何功能
    入口**（更新安装、离线导入、脚本编辑、出装等照常可用）。

    ``readonly=True``（来自 ``--read-only``）直接声明只读：不参与抢占，
    把锁留给真正要干活的实例。
    """
    global _instance, _readonly
    if _instance is not None:
        raise RuntimeError("实例权限已经初始化")
    lease = Lease(lock_file(
        "instance", os.path.normcase(str(session_directory(config_directory(root)).resolve()))))
    # 抢锁失败或异常时按只读处理（fail closed）
    _readonly = True
    if not readonly:
        _readonly = not lease.acquire()
    _instance = lease


def close_instance() -> None:
    global _instance
    if _instance is not None:
        _instance.release()
        _instance = None


def is_readonly() -> bool:
    """是否只读节点：决定让不让出全局热键与 MCP，不限制任何功能入口。"""
    return _readonly


def control_server_lease(root: Path) -> Lease:
    """无头本地控制面单例锁，与 GUI 主实例锁（instance.lock）完全隔离。"""
    return Lease(lock_file(
        "control", os.path.normcase(str(session_directory(config_directory(root)).resolve()))))


def target_lock_root() -> Path:
    """跨进程执行目标锁目录（OS 临时运行态目录，进程退出或崩溃由内核自动释放）。"""
    override = os.environ.get("LVJIANG_TARGET_LOCK_DIR", "").strip()
    if override:
        return Path(override)
    suffix = f"lvjiang-target-locks-{os.getuid()}" if hasattr(os, "getuid") else "lvjiang-target-locks"
    return Path(tempfile.gettempdir()) / suffix


def target_lease(target_id: str, *, lock_dir: Path | None = None) -> Lease:
    """构造指定逻辑目标（如 ``android:<hash>``）的跨进程执行锁。"""
    key = str(target_id or "").strip()
    if not key:
        raise ValueError("执行目标 ID 不能为空")
    return Lease(lock_file("target", key, root=lock_dir or target_lock_root()))


def acquire_target(
    target_id: str,
    *,
    label: str = "",
    lock_dir: Path | None = None,
) -> Lease:
    """非阻塞获取执行目标锁；已被其他实例/任务占用时抛 AccessDeniedError。"""
    lease = target_lease(target_id, lock_dir=lock_dir)
    if not lease.acquire():
        display = label.strip() or target_id
        raise AccessDeniedError(f"目标「{display}」正在执行其他任务，请等待结束")
    return lease


def is_target_held_in_process(target_id: str, *, lock_dir: Path | None = None) -> bool:
    """目标锁当前是否由本进程持有（含运行中及暂停中的主任务）。"""
    if not str(target_id or "").strip():
        return False
    lease = target_lease(target_id, lock_dir=lock_dir)
    with _mutex:
        return lease.key in _held


def acquire_auxiliary_target_lease(device: object) -> Lease | None:
    """为独立辅助运行（如场景编辑器脚本测试）获取跨进程目标锁。

    同进程已持有时放行借用；设备缺少稳定身份时视为无需隔离。
    """
    identity = getattr(device, "_identity", None)
    identity_val = getattr(identity, "value", "") if identity is not None else ""
    if not identity_val:
        return None
    from .android.target_id import android_target_id

    serial = str(getattr(device, "serial", "") or "")
    target_id = android_target_id(str(identity_val), serial)
    if is_target_held_in_process(target_id):
        return None
    return acquire_target(target_id, label=serial or target_id)


def is_target_locked_externally(target_id: str, *, lock_dir: Path | None = None) -> bool:
    """探测目标锁是否正被本进程以外的其他进程（GUI 主/只读/CLI/其他目录）持有。"""
    if not str(target_id or "").strip():
        return False
    lease = target_lease(target_id, lock_dir=lock_dir)
    with _mutex:
        if lease.key in _held:
            return False
        if lease.acquire():
            lease.release()
            return False
        return True


@contextmanager
def user_write_access(username: str, users_dir: Path | None = None):
    """复用用户占用门禁，不创建数据文件锁。

    同主实例内的 UI/任务共用已有占用；主实例修改未占用用户时短暂取得同一
    门禁，不能撞上其它实例的用户任务。

    界面偏好（``set_user_ui_state``）不属于任务数据，不走这里：它只锁用户
    资料文件本身，否则另一个进程跑任务时点一下筛选就会变成致命错误。
    """
    lease = user_lease(username, users_dir)
    # 检查与写回共用现有占用状态互斥；任务不能在写回中途释放/抢占用户。
    with _mutex:
        if lease.key in _held:
            yield
            return
        lease = acquire_user(username, users_dir)
        try:
            with lease.authorized():
                yield
        finally:
            lease.release()


def user_lease(username: str, users_dir: Path | None = None) -> Lease:
    if not username:
        raise ValueError("执行用户不能为空")
    if users_dir is None:
        from ..constants import USERS_DIR
        users_dir = USERS_DIR
    # User names are immutable storage keys in the current user model.
    identity = os.path.normcase(str((users_dir / f"{username}.json").resolve()))
    return Lease(lock_file("execution", identity))


def acquire_user(username: str, users_dir: Path | None = None) -> Lease:
    lease = user_lease(username, users_dir)
    if not lease.acquire():
        raise AccessDeniedError(f"用户「{username}」正在执行任务，请稍后重试")
    return lease


def resource_lease(
    namespace: str,
    key: str,
    *,
    lock_dir: Path | None = None,
) -> Lease:
    """构造通用资源互斥锁（默认落在 ``SESSION_CONFIG_DIR/.locks``）。"""
    ns = str(namespace or "").strip()
    val = str(key or "").strip()
    if not ns or not val:
        raise ValueError("资源锁的 namespace 与 key 均不能为空")
    return Lease(lock_file("resource", f"{ns}:{val}", root=lock_dir))


class CompositeLease:
    """原子组合租约：按确定顺序申请全部底层锁，任一失败即逆序回滚。"""

    def __init__(
        self,
        entries: Iterable[tuple[str, Lease]],
    ) -> None:
        items = tuple(entries)
        self._labels: tuple[str, ...] = tuple(label for label, _lease in items)
        self._leases: tuple[Lease, ...] = tuple(lease for _label, lease in items)
        self._acquired = False

    @property
    def acquired(self) -> bool:
        return self._acquired and all(lease.acquired for lease in self._leases)

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(lease.key for lease in self._leases)

    @property
    def key(self) -> str:
        return self._leases[0].key if self._leases else ""

    @property
    def labels(self) -> tuple[str, ...]:
        return self._labels

    @property
    def leases(self) -> tuple[Lease, ...]:
        return self._leases

    def acquire(self) -> tuple[bool, str]:
        with _mutex:
            if self._acquired:
                return False, self._labels[0] if self._labels else ""
            acquired_leases: list[Lease] = []
            for label, lease in zip(self._labels, self._leases, strict=True):
                if not lease.acquire():
                    for held in reversed(acquired_leases):
                        try:
                            held.release()
                        except Exception:  # noqa: BLE001
                            pass
                    return False, label
                acquired_leases.append(lease)
            self._acquired = True
            return True, ""

    def release(self) -> None:
        with _mutex:
            for lease in reversed(self._leases):
                try:
                    lease.release()
                except Exception:  # noqa: BLE001
                    pass
            self._acquired = False

    @contextmanager
    def authorized(self):
        if not self.acquired:
            raise AccessDeniedError("用户执行锁已释放")
        token = _authorized.set(_authorized.get() | {lease.key for lease in self._leases})
        try:
            yield
        finally:
            _authorized.reset(token)


def register_lock_key_resolver(
    resolver: LockKeyResolver | None,
) -> LockKeyResolver | None:
    """注册进程级执行互斥锁展开映射（传 ``None`` 恢复框架默认，仅锁用户名）。"""
    global _lock_key_resolver
    with _mutex:
        previous = _lock_key_resolver
        _lock_key_resolver = resolver
        return previous


def default_lock_key_resolver(
    username: str,
    users_dir: Path | None,
    frozen_attributes: Mapping[str, Any] | None,
) -> list[tuple[str, str]]:
    """框架默认锁键展开（返回空列表，不预设插件属性；由调用方显式传入互斥属性）。"""
    del username, users_dir, frozen_attributes
    return []


def _normalize_exclusive_attrs(exclusive_attrs: Iterable[str]) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for raw in exclusive_attrs:
        attr = str(raw or "").strip()
        if attr and attr != "user":
            seen[attr] = None
    return tuple(seen)


def _collect_user_lease_entries(
    usernames: Iterable[str],
    *,
    users_dir: Path | None = None,
    frozen_attributes_by_user: Mapping[str, Mapping[str, Any]] | None = None,
    exclusive_attrs: Iterable[str] = (),
    lock_dir: Path | None = None,
) -> list[tuple[str, Lease]]:
    with _mutex:
        resolver = _lock_key_resolver

    attrs = _normalize_exclusive_attrs(exclusive_attrs)
    entries_by_key: dict[str, tuple[str, Lease]] = {}

    def _add(label: str, lease: Lease) -> None:
        if lease.key not in entries_by_key:
            entries_by_key[lease.key] = (label, lease)

    for raw_name in usernames:
        username = str(raw_name or "").strip()
        if not username:
            continue
        _add(f"user:{username}", user_lease(username, users_dir))
        frozen = (
            frozen_attributes_by_user.get(username)
            if frozen_attributes_by_user is not None
            else None
        )
        if attrs:
            if frozen is not None:
                attr_map: Mapping[str, Any] = frozen
            else:
                from .users.document import load_user_metadata

                meta = load_user_metadata(username, users_dir)
                attr_map = meta.attributes if meta is not None else {}
            for attr in attrs:
                val = str(attr_map.get(attr, "") or "").strip()
                if val:
                    _add(
                        f"attr:{attr}:{val}",
                        resource_lease(f"attr:{attr}", val, lock_dir=lock_dir),
                    )
        if resolver is not None:
            for ns, val in resolver(username, users_dir, frozen) or ():
                ns_clean = str(ns or "").strip()
                val_clean = str(val or "").strip()
                if ns_clean and val_clean:
                    _add(
                        f"{ns_clean}:{val_clean}",
                        resource_lease(ns_clean, val_clean, lock_dir=lock_dir),
                    )

    return sorted(entries_by_key.values(), key=lambda item: (item[0], item[1].key))


def user_resource_lock_keys(
    username: str,
    *,
    users_dir: Path | None = None,
    frozen_attributes: Mapping[str, Any] | None = None,
    exclusive_attrs: Iterable[str] = (),
    lock_dir: Path | None = None,
) -> tuple[str, ...]:
    """返回用户展开后的规范化互斥锁标签元组（按字典序排序）。"""
    name = str(username or "").strip()
    if not name:
        return ()
    frozen_map = {name: frozen_attributes} if frozen_attributes is not None else None
    entries = _collect_user_lease_entries(
        [name],
        users_dir=users_dir,
        frozen_attributes_by_user=frozen_map,
        exclusive_attrs=exclusive_attrs,
        lock_dir=lock_dir,
    )
    return tuple(label for label, _lease in entries)


def _resource_conflict_error(username: str, failed_label: str) -> AccessDeniedError:
    if failed_label.startswith("user:"):
        return AccessDeniedError(f"用户「{username}」正在执行任务，请稍后重试")
    if failed_label.startswith("attr:"):
        parts = failed_label.split(":", 2)
        attr_name = parts[1] if len(parts) >= 2 and parts[1] else "resource"
    else:
        attr_name = failed_label.split(":", 1)[0] or "resource"
    return AccessDeniedError(
        f"用户「{username}」关联的互斥资源（{attr_name}）正在被其他任务占用，请稍后重试"
    )


def acquire_user_resources(
    username: str,
    *,
    users_dir: Path | None = None,
    frozen_attributes: Mapping[str, Any] | None = None,
    exclusive_attrs: Iterable[str] = (),
    lock_dir: Path | None = None,
) -> CompositeLease:
    """获取用户及其展开资源域的原子组合执行锁。"""
    name = str(username or "").strip()
    if not name:
        raise ValueError("执行用户不能为空")
    frozen_map = {name: frozen_attributes} if frozen_attributes is not None else None
    entries = _collect_user_lease_entries(
        [name],
        users_dir=users_dir,
        frozen_attributes_by_user=frozen_map,
        exclusive_attrs=exclusive_attrs,
        lock_dir=lock_dir,
    )
    composite = CompositeLease(entries)
    ok, failed_label = composite.acquire()
    if not ok:
        raise _resource_conflict_error(name, failed_label)
    return composite


def is_any_resource_held(
    lock_keys: Iterable[tuple[str, str] | Lease],
    *,
    users_dir: Path | None = None,
    lock_dir: Path | None = None,
) -> tuple[bool, str]:
    """非阻塞探测给定锁键集合中是否存在任一被进程内或跨进程持有的锁（不保留任何键）。"""
    probes: list[tuple[str, Lease]] = []
    for item in lock_keys:
        if isinstance(item, Lease):
            probes.append((item.key, item))
            continue
        ns, val = item
        ns_clean = str(ns or "").strip()
        val_clean = str(val or "").strip()
        if not ns_clean or not val_clean:
            continue
        if ns_clean == "user":
            probes.append((f"user:{val_clean}", user_lease(val_clean, users_dir)))
        else:
            probes.append((
                f"{ns_clean}:{val_clean}",
                resource_lease(ns_clean, val_clean, lock_dir=lock_dir),
            ))
    with _mutex:
        for label, lease in probes:
            if lease.key in _held:
                return True, label
            if lease.acquire():
                lease.release()
            else:
                return True, label
    return False, ""


def is_user_resources_held(
    username: str,
    *,
    users_dir: Path | None = None,
    frozen_attributes: Mapping[str, Any] | None = None,
    exclusive_attrs: Iterable[str] = (),
    lock_dir: Path | None = None,
) -> tuple[bool, str]:
    """非阻塞探测用户及其展开资源域是否正被进程内或跨进程持有（不保留任何键）。"""
    name = str(username or "").strip()
    if not name:
        return False, ""
    frozen_map = {name: frozen_attributes} if frozen_attributes is not None else None
    entries = _collect_user_lease_entries(
        [name],
        users_dir=users_dir,
        frozen_attributes_by_user=frozen_map,
        exclusive_attrs=exclusive_attrs,
        lock_dir=lock_dir,
    )
    with _mutex:
        for label, lease in entries:
            if lease.key in _held:
                return True, label
            if lease.acquire():
                lease.release()
            else:
                return True, label
    return False, ""


@contextmanager
def authorize_held_user(username: str, users_dir: Path | None = None):
    """允许同进程调试入口借用当前进程已持有的暂停任务用户占用。"""
    if not username:
        yield
        return
    lease = user_lease(username, users_dir)
    with _mutex:
        already_held = lease.key in _held
    if not already_held:
        yield
        return
    token = _authorized.set(_authorized.get() | {lease.key})
    try:
        yield
    finally:
        _authorized.reset(token)


def user_execution(method):
    """Engine fallback for user-bound tools; outer launch leases remain authoritative."""
    @wraps(method)
    def guarded(self, *args, **kwargs):
        if not self.run_username:
            return method(self, *args, **kwargs)
        directory = getattr(self.session, "users_dir", None)
        lease = user_lease(self.run_username, directory)
        if lease.key in _authorized.get() and lease.key in _held:
            return method(self, *args, **kwargs)
        snapshot = (
            self.user_attributes_snapshot
            if hasattr(self, "user_attributes_snapshot")
            else None
        )
        frozen_attrs = (
            snapshot.get(self.run_username)
            if isinstance(snapshot, Mapping)
            else None
        )
        composite = acquire_user_resources(
            self.run_username,
            users_dir=directory,
            frozen_attributes=frozen_attrs,
        )
        try:
            with composite.authorized():
                return method(self, *args, **kwargs)
        finally:
            composite.release()
    return guarded
