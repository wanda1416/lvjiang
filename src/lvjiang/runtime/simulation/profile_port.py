"""离线模拟与真实录制的 ProfilePort 实现。

- ReplayProfilePort: 基于启动快照在隔离内存中承接常规 Profile 读写，
  历史聚合按录制调用表原样返回；绝不触碰真实用户文件或 profile_triggers。
- RecordingProfilePort: 包裹真实 core.profile，首次访问时导出启动运行时快照，
  并记录每次 history_aggregate 的参数与返回值供后续离线回放。
"""

from __future__ import annotations

import copy
from typing import Any


def _agg_signature(
    username: str,
    key: str,
    operation: str,
    source: str | None,
    change_types: Any,
    direction: str,
    period: str | None,
) -> dict[str, Any]:
    return {
        "username": username,
        "key": key,
        "operation": operation,
        "source": source,
        "change_types": list(change_types) if isinstance(change_types, (list, tuple, set)) else change_types,
        "direction": direction,
        "period": period,
    }


class ReplayProfilePort:
    """隔离内存 Profile 端口，供离线仿真回放使用。"""

    def __init__(
        self,
        *,
        values: dict[str, dict[str, Any]] | None = None,
        locked: dict[str, list[str]] | None = None,
        caps: dict[str, int | float] | None = None,
        models: dict[str, str] | None = None,
        history_aggregates: list[dict[str, Any]] | None = None,
    ) -> None:
        self._values: dict[str, dict[str, Any]] = copy.deepcopy(values or {})
        self._locked: dict[str, set[str]] = {
            user: set(keys) for user, keys in (locked or {}).items()
        }
        self._caps: dict[str, int | float] = dict(caps or {})
        self._models: dict[str, str] = dict(models or {})
        self._history_aggregates: list[dict[str, Any]] = copy.deepcopy(
            history_aggregates or []
        )
        self._history_cursor = 0

    @classmethod
    def from_snapshot(cls, snapshot: dict[str, Any]) -> ReplayProfilePort:
        return cls(
            values=snapshot.get("values"),
            locked=snapshot.get("locked"),
            caps=snapshot.get("caps"),
            models=snapshot.get("models"),
            history_aggregates=snapshot.get("history_aggregates"),
        )

    def snapshot_values(self) -> dict[str, dict[str, Any]]:
        """返回当前隔离副本的深拷贝，便于回放结束后断言最终记账。"""
        return copy.deepcopy(self._values)

    def get(self, username: str, key: str) -> float | str | None:
        return self._values.get(username, {}).get(key)

    def is_locked(self, username: str, key: str) -> bool:
        return key in self._locked.get(username, set())

    def set_value(
        self, username: str, key: str, value: Any, source: str,
    ) -> float | str:
        bucket = self._values.setdefault(username, {})
        bucket[key] = value
        return value

    def observe(
        self, username: str, key: str, value: Any, source: str,
    ) -> dict[str, Any]:
        old = self.get(username, key)
        self.set_value(username, key, value, source)
        return {"key": key, "old": old, "new": value, "source": source}

    def inc(
        self, username: str, key: str, delta: float, source: str,
    ) -> float:
        current = self.get(username, key)
        base = float(current) if isinstance(current, (int, float)) else 0.0
        updated = base + float(delta)
        self.set_value(username, key, updated, source)
        return updated

    def model_type(self, key: str) -> str:
        return self._models.get(key, "counter")

    def declare(
        self, model_type: str, key: str, definition: dict[str, Any],
    ) -> dict[str, Any]:
        self._models[key] = model_type
        if "cap" in definition and isinstance(definition["cap"], (int, float)):
            self._caps[key] = definition["cap"]
        return {"key": key, "model": model_type, **definition}

    def read_all(self, username: str) -> dict[str, Any]:
        return copy.deepcopy(self._values.get(username, {}))

    def cap(self, key: str) -> int | float:
        return self._caps.get(key, 0)

    def history_aggregate(
        self,
        username: str,
        key: str,
        operation: str = "sum",
        source: str | None = None,
        change_types: Any = None,
        direction: str = "all",
        period: str | None = None,
    ) -> float:
        sig = _agg_signature(
            username, key, operation, source, change_types, direction, period
        )
        # 优先按顺序消费精确匹配条目，其次回退到列表中首个签名匹配条目
        for idx in range(self._history_cursor, len(self._history_aggregates)):
            entry = self._history_aggregates[idx]
            if entry.get("args") == sig:
                self._history_cursor = idx + 1
                return float(entry.get("value", 0.0))
        for entry in self._history_aggregates:
            if entry.get("args") == sig:
                return float(entry.get("value", 0.0))
        raise KeyError(f"未录制的 profile_history_aggregate 调用: {sig}")


class RecordingProfilePort:
    """录制期 Profile 透传包装器：导出启动快照 + 记录历史聚合调用。"""

    def __init__(self) -> None:
        self._initial_values: dict[str, dict[str, Any]] = {}
        self._initial_locked: dict[str, list[str]] = {}
        self._models: dict[str, str] = {}
        self._caps: dict[str, int | float] = {}
        self._history_aggregates: list[dict[str, Any]] = []

    def capture_user_snapshot(self, username: str) -> None:
        if not username or username in self._initial_values:
            return
        from ...core.profile.schema import get_profile_config
        from ...core.profile.service import profile_is_locked, profile_read_all

        config = get_profile_config()
        data = profile_read_all(username)
        self._initial_values[username] = copy.deepcopy(data)
        locked_keys: list[str] = []
        for key in data:
            if profile_is_locked(username, key):
                locked_keys.append(key)
            mt = config.get_model_type(key) or ""
            if mt:
                self._models.setdefault(key, mt)
            key_def = config.get_key(key)
            cap_val = getattr(key_def, "cap", None) if key_def is not None else None
            if isinstance(cap_val, (int, float)):
                self._caps.setdefault(key, cap_val)
        self._initial_locked[username] = locked_keys

    def export_snapshot(self) -> dict[str, Any]:
        return {
            "values": copy.deepcopy(self._initial_values),
            "locked": copy.deepcopy(self._initial_locked),
            "caps": dict(self._caps),
            "models": dict(self._models),
            "history_aggregates": copy.deepcopy(self._history_aggregates),
        }

    def get(self, username: str, key: str) -> float | str | None:
        from ...core.profile.service import profile_read

        self.capture_user_snapshot(username)
        return profile_read(username, key)

    def is_locked(self, username: str, key: str) -> bool:
        from ...core.profile.service import profile_is_locked

        self.capture_user_snapshot(username)
        return profile_is_locked(username, key)

    def set_value(
        self, username: str, key: str, value: Any, source: str,
    ) -> float | str:
        from ...core.profile.schema import get_profile_config
        from ...core.profile.service import profile_action

        self.capture_user_snapshot(username)
        model_type = get_profile_config().get_model_type(key) or ""
        if model_type == "note":
            text = "" if value is None or value is False or value == 0 else str(value)
            return profile_action(username, key, set_value=text, source=source)
        return profile_action(username, key, set_value=float(value), source=source)

    def observe(
        self, username: str, key: str, value: Any, source: str,
    ) -> dict[str, Any]:
        from ...core.profile.service import profile_observe

        self.capture_user_snapshot(username)
        return profile_observe(username, key, value, source=source)

    def inc(
        self, username: str, key: str, delta: float, source: str,
    ) -> float:
        from ...core.profile.service import profile_action

        self.capture_user_snapshot(username)
        result = profile_action(username, key, delta=delta, source=source)
        return float(result) if not isinstance(result, str) else 0.0

    def model_type(self, key: str) -> str:
        from ...core.profile.schema import get_profile_config

        mt = get_profile_config().get_model_type(key) or ""
        if mt:
            self._models[key] = mt
        return mt

    def declare(
        self, model_type: str, key: str, definition: dict[str, Any],
    ) -> dict[str, Any]:
        from ...core.profile.models import parse_key_def
        from ...core.profile.schema import edit_profile_config

        key_def = parse_key_def(model_type, {"key": key, **definition})
        with edit_profile_config() as edit:
            existing_model = edit.schema.get_model_type(key)
            if existing_model:
                edit.skip()
                self._models[key] = existing_model
                return {"ok": True, "created": False, "key": key, "reason": "already_defined"}
            edit.schema.keys_by_model.setdefault(model_type, []).append(key_def)
        self._models[key] = model_type
        return {"ok": True, "created": True, "key": key, "reason": "created"}

    def read_all(self, username: str) -> dict[str, Any]:
        from ...core.profile.service import profile_read_all

        self.capture_user_snapshot(username)
        return profile_read_all(username)

    def cap(self, key: str) -> int | float:
        from ...core.profile.schema import get_profile_config

        key_def = get_profile_config().get_key(key)
        c = getattr(key_def, "cap", 0) if key_def is not None else 0
        if isinstance(c, (int, float)):
            self._caps[key] = c
            return c
        return 0

    def history_aggregate(
        self,
        username: str,
        key: str,
        operation: str = "sum",
        source: str | None = None,
        change_types: Any = None,
        direction: str = "all",
        period: str | None = None,
    ) -> float:
        from ...core.profile.models import DEFAULT_RESET_TIME, parse_sync_key
        from ...core.profile.periods import current_period_window, key_period
        from ...core.profile.repository import get_profile_db
        from ...core.profile.schema import get_profile_config

        self.capture_user_snapshot(username)
        model, name = parse_sync_key(key)
        config = get_profile_config()
        resolved_model = model or config.get_model_type(name)
        if resolved_model is None or resolved_model == "note":
            raise ValueError("历史数值聚合需要明确的数值模型 key")
        if isinstance(change_types, str):
            change_types = [change_types]
        since = until = None
        exclude_types = None
        wanted = str(period or "").strip()
        if wanted.lower() not in ("", "all", "none"):
            declared = key_period(config.get_key(name, model_type=resolved_model))
            if wanted.lower() == "current":
                if declared is None:
                    raise ValueError(f"profile_history_aggregate: {name} 没有声明周期")
                period_name, reset_time, reset_day = declared
            else:
                period_name = wanted
                reset_time, reset_day = (
                    declared[1:] if declared else (DEFAULT_RESET_TIME, 0)
                )
            start, end = current_period_window(period_name, reset_time, reset_day)
            since = start.isoformat(timespec="seconds")
            until = end.isoformat(timespec="seconds") if end else None
            if change_types is None:
                exclude_types = ["reset"]
        val = float(
            get_profile_db().aggregate_history(
                username,
                resolved_model,
                name,
                operation=operation,
                source=source,
                change_types=change_types,
                direction=direction,
                since=since,
                until=until,
                exclude_change_types=exclude_types,
            )
        )
        self._history_aggregates.append(
            {
                "args": _agg_signature(
                    username, key, operation, source, change_types, direction, period
                ),
                "value": val,
            }
        )
        return val
