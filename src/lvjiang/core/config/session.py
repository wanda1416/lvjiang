"""SessionStore —— session.json 的唯一读写咽喉

纯运行态配置（config/session/session.json）统一经本模块读写：
- 全量内存缓存：首次访问懒加载，此后所有读操作命中内存
- 线程安全：RLock 保护单进程内的并发
- 写入所有权：任一节点都可落盘，用跨进程文件锁串行化「读盘 → 合并 → 替换」
- 写即落盘：每次变更立即原子落盘（tmp + os.replace），杜绝半截文件

节点语义：session.json 顶层 key 即节点（daily / settings 等），
各调用方只操作自己的节点。

界面、Profile 总览、告警与服务器状态独立存于 interface.json，见 interface 模块。

这里没有任何主节点限制：告警、界面状态、当前选择都是运行时状态，两个实例
同时写由跨进程文件锁串行化，最多丢一次更新（下一轮重试即可）。
"""
from __future__ import annotations

import json
import threading
from collections.abc import Iterable
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from ..fs_util import atomic_write_text, interprocess_lock

_MISSING = object()


def _value_at_path(data: dict, path: tuple[str, ...]) -> Any:
    value: Any = data
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return _MISSING
        value = value[key]
    return value


class SessionStore:
    """session.json 唯一读写入口

    不带参构造时路径动态取自 constants.SESSION_PATH（monkeypatch 友好）；
    测试可显式传入 tmp_path 构造隔离实例。

    任一实例都可落盘；进程内用 RLock、跨进程用文件锁串行化读改写，文件用
    原子替换。
    """

    def __init__(self, path: Path | str | None = None):
        self._path_override = Path(path) if path else None
        self._thread_lock = threading.RLock()  # 单进程内线程安全
        self._data: dict = self._read_disk()  # 构造时立即加载

    # ─── 路径与加载 ──────────────────────────────────────

    @property
    def path(self) -> Path:
        if self._path_override is not None:
            return self._path_override
        from ... import constants
        return constants.SESSION_PATH

    def _read_disk(self, *, strict: bool = False) -> dict:
        path = self.path
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if strict and not isinstance(data, dict):
                raise ValueError(f"{path.name} 顶层必须为对象")
            return data if isinstance(data, dict) else {}
        except Exception as e:  # noqa: BLE001 损坏文件不应阻断启动
            if strict:
                raise
            logger.error(f"{path.name} 解析失败，按空配置处理: {path}: {e}")
            return {}

    def _write_disk_atomic(self, data: dict) -> None:
        """原子写入磁盘（调用方已持有跨进程读改写锁）。

        tmp 文件 + os.replace，确保不会产生半截文件
        """
        text = json.dumps(data, ensure_ascii=False, indent=2)
        atomic_write_text(self.path, text, prefix=f".{self.path.stem}_")

    def _mutate_disk(
        self, mutator: Callable[[dict], Any], *, strict: bool = False,
    ) -> Any:
        """合并最新磁盘状态后原子写回。"""
        with self._thread_lock, interprocess_lock(self.path, suffix="state"):
            disk_data = self._read_disk(strict=strict)
            working = deepcopy(disk_data)
            result = mutator(working)
            persisted = deepcopy(working)
            if persisted != disk_data:
                self._write_disk_atomic(persisted)
            self._data = deepcopy(persisted)
            return result

    # ─── 节点读写 ────────────────────────────────────────

    def get_node(self, key: str, default: Any = None) -> Any:
        """读顶层节点（返回深拷贝，调用方改不坏内部态）"""
        with self._thread_lock:
            value = self._data.get(key)
            return deepcopy(value) if value is not None else default

    def set_node(self, key: str, value: Any):
        """整节点替换并落盘。"""
        def _set(data: dict) -> None:
            data[key] = deepcopy(value)

        self._mutate_disk(_set)

    def update_node(self, key: str, patch: dict):
        """dict 节点一级浅合并并落盘（多组件分写同一节点用）

        节点缺失或不是 dict 时视为空 dict 重建。
        主节点在进程内互斥区读取最新磁盘值后原子写回。
        """
        def _update(data: dict) -> None:
            node = data.get(key)
            node = node if isinstance(node, dict) else {}
            node.update(patch)
            data[key] = node

        self._mutate_disk(_update)

    def mutate_node(self, key: str, fn: Callable[[Any], Any]) -> Any:
        """锁内原子读-改-写：fn(旧值) 的返回值作为新节点并落盘

        返回写入的新值。供需要 get+set 原子性的调用方（如插件节点）。
        主节点在进程内互斥区读取最新磁盘值后原子写回。
        """
        def _mutate(data: dict) -> Any:
            new_value = fn(data.get(key))
            data[key] = new_value
            return new_value

        return self._mutate_disk(_mutate)

    def delete_node(self, key: str):
        """删除顶层节点并落盘（不存在时静默）

        主节点在进程内互斥区读取最新磁盘值后原子写回。
        """
        def _delete(data: dict) -> None:
            data.pop(key, None)

        self._mutate_disk(_delete)

    def reload(self):
        """重新读盘。"""
        with self._thread_lock:
            self._data = self._read_disk()


# ─── 模块级单例 ──────────────────────────────────────────

_store: SessionStore | None = None


def get_session_store() -> SessionStore:
    global _store
    if _store is None:
        _store = SessionStore()
    return _store


_reset_hooks: list[Any] = []


def register_session_reset_hook(cb: Any) -> None:
    """注册随 session 单例重置的清理回调（避免反向依赖 interface）。"""
    if cb not in _reset_hooks:
        _reset_hooks.append(cb)


def reset_session_store() -> None:
    """丢弃模块级单例（测试用：monkeypatch SESSION_PATH 后避免内存态跨用例残留）"""
    global _store
    _store = None
    for cb in list(_reset_hooks):
        cb()


# ─── 便捷函数：settings ───────────────────

def load_settings() -> dict[str, Any]:
    """读取 session.json 的 settings 节点"""
    value = get_session_store().get_node("settings")
    return value if isinstance(value, dict) else {}


def save_settings(settings: dict[str, Any]) -> None:
    """保存配置到 session.json 的 settings 节点（保留子节点，原子操作）

    ⚠️ 使用 mutate_node 确保并发安全，禁止直接 load+save 模式
    """
    def _merge(existing):
        existing = existing if isinstance(existing, dict) else {}
        # 合并新设置
        merged = {**existing, **settings}
        return merged

    get_session_store().mutate_node("settings", _merge)


def load_disabled_plugins() -> tuple[str, ...]:
    """读取 session.json 中 ``plugins.disabled`` 停用插件 ID 列表。"""
    node = get_session_store().get_node("plugins")
    if not isinstance(node, dict):
        return ()
    raw = node.get("disabled")
    if not isinstance(raw, list):
        return ()
    ordered: dict[str, None] = {}
    for item in raw:
        text = str(item or "").strip()
        if text:
            ordered.setdefault(text, None)
    return tuple(ordered)


def save_disabled_plugins(plugin_ids: Iterable[str]) -> tuple[str, ...]:
    """保存停用插件 ID 列表到 ``session.json`` 的 ``plugins.disabled``。"""
    cleaned = tuple(
        sorted({str(item or "").strip() for item in plugin_ids if str(item or "").strip()})
    )

    def _merge(existing: Any) -> dict[str, Any]:
        node = dict(existing) if isinstance(existing, dict) else {}
        node["disabled"] = list(cleaned)
        return node

    get_session_store().mutate_node("plugins", _merge)
    return cleaned


def is_third_party_plugin_risk_accepted() -> bool:
    """读取用户是否已确认第三方 Git 插件风险提示。"""
    node = get_session_store().get_node("plugins")
    if not isinstance(node, dict):
        return False
    return bool(node.get("third_party_risk_accepted", False))


def set_third_party_plugin_risk_accepted(accepted: bool = True) -> bool:
    """持久化用户对第三方 Git 插件风险提示的确认状态。"""
    flag = bool(accepted)

    def _merge(existing: Any) -> dict[str, Any]:
        node = dict(existing) if isinstance(existing, dict) else {}
        node["third_party_risk_accepted"] = flag
        return node

    get_session_store().mutate_node("plugins", _merge)
    return flag


def load_preferred_plugin_sources() -> dict[str, str]:
    """读取 ``session.json`` 中 ``plugins.preferred_sources``（同名多来源插件的首选来源映射）。"""
    node = get_session_store().get_node("plugins")
    if not isinstance(node, dict):
        return {}
    raw = node.get("preferred_sources")
    if not isinstance(raw, dict):
        return {}
    result: dict[str, str] = {}
    for key, value in raw.items():
        pid = str(key or "").strip()
        src = str(value or "").strip()
        if pid and src:
            result[pid] = src
    return result


def save_preferred_plugin_sources(sources: dict[str, str]) -> dict[str, str]:
    """保存同名多来源插件的首选来源映射到 ``session.json`` 的 ``plugins.preferred_sources``。"""
    cleaned = {
        str(k).strip(): str(v).strip()
        for k, v in sources.items()
        if str(k or "").strip() and str(v or "").strip()
    }

    def _merge(existing: Any) -> dict[str, Any]:
        node = dict(existing) if isinstance(existing, dict) else {}
        if cleaned:
            node["preferred_sources"] = cleaned
        else:
            node.pop("preferred_sources", None)
        return node

    get_session_store().mutate_node("plugins", _merge)
    return cleaned
