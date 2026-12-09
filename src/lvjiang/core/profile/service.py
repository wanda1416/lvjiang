"""Profile 共享读写管线

提供 profile_action() 作为所有写入来源的统一入口，
以及 profile_read() / profile_read_all() 作为读取的统一入口：
- UI 增量/覆写（overview._adjust_value）
- DSL profile_set / profile_inc / profile_get / profile_all
- sync_engine 递归写入（_sync_write_adapter）

所有路径共享同一套 clamp → delta → db_upsert → sync_targets 管线，
保证行为一致：历史记录格式、触发器同步、上下限钳位。
"""

from __future__ import annotations

import math
from datetime import datetime

from loguru import logger

from ...errors import ExpectedError
from ...i18n import tr
from .maintenance import profile_operation, profile_write
from .models import (
    MODEL_NOTE,
    MODEL_QUOTA,
    MODEL_REGEN,
    MODEL_STOCK,
    QuotaKeyDef,
    RegenKeyDef,
    note_numeric_value,
)
from .periods import get_period_boundary, quota_current_value
from .regen import (
    compute_realtime_value,
    compute_regen_entry,
    is_realtime_regen,
)
from .repository import (
    db_get_history,
    db_get_history_record,
    db_is_locked,
    db_read_all,
    db_read_entry,
    db_update_if_current,
    db_upsert,
)
from .rows import Entry, HistoryRow
from .schema import get_profile_config

# ─── 内部工具函数 ─────────────────────────────────────────────


class ProfileWriteConflict(RuntimeError, ExpectedError):
    """写入冲突：目标已被其他进程改过，本次写入未生效。

    属于预期结果而不是缺陷——重读后再试即可。归入 `ExpectedError` 后，统一记账
    只记一行 WARNING，不打印堆栈（详见 `lvjiang/errors.py`）。
    """

    log_level = "WARNING"


class ProfileOperationRefused(ValueError, ExpectedError):
    """当前状态不允许这次 Profile 操作（例如目标已被锁定）。

    原因本身就是业务规则，会原样展示给用户；归入 `ExpectedError` 后日志只记
    一行 WARNING，不打印堆栈。保留 `ValueError` 血统以兼容既有捕获点。
    """

    log_level = "WARNING"


def profile_history_undo_unavailable_reason(record: HistoryRow) -> str | None:
    """撤销前的准入判断；可撤销时返回 ``None``。"""
    if not record:
        return tr("历史记录不存在")
    if record.op_type not in ("set", "delta"):
        return tr("仅可撤销写入记录")
    username = str(record.username)
    model_type = str(record.type)
    key = str(record.key)
    latest = db_get_history(username, model_type, key, limit=1)
    if not latest or latest[0].local_id != record.local_id:
        return tr("只能撤销该用户此数据项的最新记录")
    current = db_read_entry(username, model_type, key)
    if not current:
        return tr("当前数据项已不存在")
    if model_type == MODEL_NOTE:
        if (current.value_text or "") != (record.value_text or ""):
            return tr("数据已发生变化，请刷新后重试")
    else:
        expected = record.new_value
        if expected is None or float(current.value or 0) != float(expected):
            return tr("数据已发生变化，请刷新后重试")
    return None


@profile_write
def undo_profile_history(history_id: int) -> None:
    """按历史记录反向写一次：数值给反向增量，文本写回旧值。

    撤销就是一次普通写入——记账按写入方意图（数值是增量、文本是绝对值），来源记成
    「撤销：<原来源>」，所以它进同一份账本，也可以再被撤销。
    """
    record = db_get_history_record(history_id)
    if record is None:
        raise ProfileOperationRefused(tr("历史记录不存在"))
    reason = profile_history_undo_unavailable_reason(record)
    if reason is not None:
        raise ProfileOperationRefused(reason)
    username = str(record.username)
    key = str(record.key)
    source = f"撤销：{record.source or '手动'}"
    if str(record.type) == MODEL_NOTE:
        profile_action(username, key, set_value=record.old_value_text or "",
                       source=source, trigger_sync=False)
        return
    reverse = float(record.old_value or 0) - float(record.new_value or 0)
    profile_action(username, key, delta=reverse, source=source, trigger_sync=False)


@profile_write
def delete_profile_history(history_id: int, username: str, model_type: str, key: str) -> None:
    from .repository import get_profile_db

    if not get_profile_db().delete_history(history_id, username, model_type, key):
        raise ProfileWriteConflict(tr('该条历史已不存在或归属不匹配，请刷新后重试'))


def _is_continuous_regen(kd) -> bool:
    return isinstance(kd, RegenKeyDef) and is_realtime_regen(kd)


def _normalize_float_noise(value: float) -> float:
    """归整极小浮点误差；真实小数不处理。"""
    nearest = round(value)
    if abs(value - nearest) < 1e-9:
        return float(nearest)
    return value


def _read_current_value(username: str, model_type: str, key: str, kd) -> float | str | None:
    """读取当前值（regen 模型按实时计算，note 返回文本或 None）

    锁定 key 视为物理失效：返回 None，且不参与 regen 实时计算——锁定期间
    值必须停在锁定时的样子，不能每次读取都算出一个"活"的数字。
    """
    if db_is_locked(username, model_type, key):
        return None
    if model_type == MODEL_NOTE:
        entry = db_read_entry(username, model_type, key)
        return (entry.value_text if entry is not None else "") or None
    entry = db_read_entry(username, model_type, key)
    if entry is None:
        return 0.0
    current = entry.value or 0
    if model_type == MODEL_QUOTA and isinstance(kd, QuotaKeyDef):
        current = quota_current_value(entry, kd)
    if model_type == MODEL_REGEN and kd and isinstance(kd, RegenKeyDef):
        if _is_continuous_regen(kd):
            current = compute_realtime_value(
                entry.value or 0,
                entry.event_at,
                kd,
            )
        else:
            current = compute_regen_entry(entry, kd).value
    return current


def normalize_note_text(text: str, kd) -> str:
    """note 写入值：能转成数字就取整（硬上限再截断），否则原样保留

    note 存的是自由文本，但配置里仍然给它保留了「上限 / 展示上限」两个开关。
    既然开关在，填进来的又确实是数字，就按数值语义归一：取整 + 按硬上限截断。
    这样展示上限时 ``X/Y`` 两边才是同一量纲，不会出现 ``12.7/20`` 或
    ``25/20`` 这种自相矛盾的显示。

    填的是「已完成」这类文字则跳过取整与取上限，原样存下——展示层仍会照常
    补 ``/Y``，那是展示开关的职责，与值本身能不能算数无关。

    软上限（``soft=True``）沿用数值模型的语义：只提醒不截断，所以只取整。
    """
    number = note_numeric_value(text)
    if number is None:
        return text
    value = round(number)
    cap = getattr(kd, "cap", None)
    if cap is not None and not getattr(kd, "soft", False):
        value = min(value, cap)
    return str(value)


def _clamp(new_value: float, model_type: str, kd) -> float:
    """按模型类型钳位：下限 0，上限按 cap/soft 规则"""
    new_value = max(0, new_value)

    if kd:
        if model_type == MODEL_QUOTA:
            cap = getattr(kd, "cap", None)
            soft = getattr(kd, "soft", False)
            if cap is not None and not soft:
                new_value = min(new_value, cap)

        elif model_type == MODEL_REGEN:
            cap = getattr(kd, "cap", None)
            if cap is not None:
                new_value = min(new_value, cap)
            if abs(new_value - int(new_value)) < 1e-9:
                new_value = float(int(new_value))

        elif model_type == MODEL_STOCK:
            cap = getattr(kd, "cap", None)
            soft = getattr(kd, "soft", False)
            if cap is not None and not soft:
                new_value = min(new_value, cap)

    return new_value


# ─── 共享读取管线 ─────────────────────────────────────────────


def profile_read(username: str, key: str) -> float | str | None:
    """读取 profile 单个 key 的当前值（regen 自动实时计算，note 返回文本）

    key 未在 profile.yaml 中定义或无数据时返回 None。
    锁定 key 视为物理失效也返回 None：引擎完全忽略该值，调用方要区分
    "有没有锁"请用 ``profile_is_locked``。
    与 UI 读取路径共用 _read_current_value，保证行为一致。
    """
    config = get_profile_config()
    model_type = config.get_model_type(key)
    if model_type is None:
        return None
    entry = db_read_entry(username, model_type, key)
    if not entry:
        return None
    if entry.locked:
        return None
    kd = config.get_key(key)
    return _read_current_value(username, model_type, key, kd)


def profile_is_locked(username: str, key: str) -> bool:
    """该用户的这个 key 是否已锁定（DSL 的 ``profile_locked`` 走这里）"""
    config = get_profile_config()
    model_type = config.get_model_type(key)
    if model_type is None:
        return False
    return db_is_locked(username, model_type, key)


def profile_read_all(username: str) -> dict:
    """读取全部 profile 数据（regen 自动实时计算）

    返回 {model_type: {key: {value, event_at, ...}}} 结构。
    regen 条目的 value 已按当前时间计算。

    锁定条目保留 key 的存在性（带 ``locked: True``），但 value/value_text 一律
    为 None/"" —— 与 ``profile_read`` 返回 None 的口径一致：锁定的 key 对这个
    用户物理失效，`profile_all` 的消费方不该再读到冻结值。
    """
    entries = db_read_all(username)
    config = get_profile_config()
    index = {(entry.type, entry.key): entry for entry in entries}
    display: dict[tuple[str, str], float] = {}
    for kd in config.get_keys_by_model(MODEL_QUOTA):
        if not isinstance(kd, QuotaKeyDef):
            continue
        entry = index.get((MODEL_QUOTA, kd.key))
        if entry is not None and not entry.locked:
            display[(entry.type, entry.key)] = quota_current_value(entry, kd)
    for kd in config.get_keys_by_model(MODEL_REGEN):
        if not isinstance(kd, RegenKeyDef):
            continue
        entry = index.get((MODEL_REGEN, kd.key))
        if entry is not None and not entry.locked:
            display[(entry.type, entry.key)] = compute_regen_entry(entry, kd).value
    # JSON 边界：DSL / workbench 读的是可序列化结构，只在这里转一次。
    # 锁定行的值在输出层置 None/""（值停在锁定时的样子，但对外不可读）。
    payload: dict[str, dict[str, dict]] = {}
    for entry in entries:
        payload.setdefault(entry.type, {})[entry.key] = {
            "value": None if entry.locked else display.get(
                (entry.type, entry.key), entry.value),
            "value_text": "" if entry.locked else entry.value_text,
            "event_at": entry.event_at,
            "created_at": entry.created_at,
            "op_id": entry.op_id,
            "locked": entry.locked,
        }
    return payload


@profile_operation
def profile_observe(
    username: str,
    key: str,
    value: float,
    *,
    source: str = "OCR 观测",
) -> dict:
    """将外部观测值按当前配额周期单调同步到 Profile。

    比较基线是**读时派生值**（:func:`~.periods.quota_current_value`）：同周期内
    拒绝小于当前值的观测，避免 OCR 脏数据回写；条目属于上一个周期时当前值就是
    0，新周期的合法归零与重启都天然通过。跨周期**不先落一条 reset 再写**——
    归零由 ``profile_action`` 在真实写入时随业务行一起固化（``reset`` + ``set``
    两行，见 :func:`_materialize_period_reset`），所以观测到 0 就什么都不写。
    返回值适合直接暴露给 DSL。
    """
    config = get_profile_config()
    model_type = config.get_model_type(key)
    kd = config.get_key(key, model_type=model_type) if model_type else None
    if model_type is not None and db_is_locked(username, model_type, key):
        # 锁定 key 物理失效：写入被拒，不能把"什么都没写"报成 accepted
        logger.error(
            f"profile_observe: {username}.{model_type}.{key} 已锁定，拒绝观测写入")
        return {"accepted": False, "value": -1, "reason": "locked"}
    if model_type != MODEL_QUOTA or not isinstance(kd, QuotaKeyDef):
        current = profile_read(username, key)
        return {
            "accepted": False,
            "value": current if isinstance(current, (int, float)) else -1,
            "reason": "undefined" if model_type is None else "not_quota",
        }

    try:
        candidate = float(value)
    except (TypeError, ValueError):
        return {"accepted": False, "value": -1, "reason": "invalid"}
    if not math.isfinite(candidate) or candidate < 0:
        return {"accepted": False, "value": -1, "reason": "invalid"}

    for _ in range(3):
        entry = db_read_entry(username, MODEL_QUOTA, key)
        current = quota_current_value(entry, kd)
        if candidate < current:
            return {"accepted": False, "value": current, "reason": "regressed"}
        if candidate == current:
            return {"accepted": True, "value": current, "reason": "unchanged"}

        try:
            written = profile_action(
                username,
                key,
                set_value=candidate,
                source=source,
                current_value=current,
                # 期望值必须是库里那一行（未归零的旧周期满值）：CAS 比的是
                # 存储状态，派生值只用于业务计算，混用会让 CAS 永远失败。
                expected_entry=entry if entry is not None else EXPECT_ABSENT,
                trigger_sync=True,
                use_cas=True,
            )
        except ProfileWriteConflict:
            continue
        return {"accepted": True, "value": written, "reason": "updated"}

    latest = profile_read(username, key)
    return {
        "accepted": False,
        "value": latest if isinstance(latest, (int, float)) else -1,
        "reason": "conflict",
    }


# ─── 共享写入管线 ─────────────────────────────────────────────


def _prepare_event(
    username: str,
    model_type: str,
    key: str,
    *,
    old_value,
    new_value,
    delta: float | None,
    source: str,
    kd,
    op_type: str = "set",
):
    """构造一次变更事件；返回 ``None`` 表示被变更脚本拒绝，本次写入应放弃。"""
    from .triggers import prepare_trigger_event

    return prepare_trigger_event(
        username=username,
        model=model_type,
        key=key,
        old_value=old_value,
        new_value=new_value,
        delta=delta,
        source=source,
        op_type=op_type,
        script=kd.change_script if kd else "",
        synchronous=kd.change_script_sync if kd else False,
    )


def _submit_synchronous(event) -> None:
    """同步变更脚本必须「跑完再写值」，所以在落库之前就地执行。"""
    if event is not None and event.synchronous:
        from .triggers import submit_profile_trigger

        submit_profile_trigger(event)


def _dispatch_event(
    event,
    *,
    fire_targets: bool,
    username: str,
    model_type: str,
    key: str,
    kd,
    delta: float,
    source: str,
) -> None:
    """落库之后的触发器派发：异步脚本与 ``sync_targets`` 链都在这里发生。

    ``fire_targets`` 只在调用方本身不是同步目标写入器时为真——同步适配器
    再触发一次 sync_targets 会沿链无限递归。
    """
    from functools import partial

    from .events import notify_updated
    from .transactions import after_commit

    if username:
        after_commit(partial(notify_updated, username))
    if event is None:
        return
    from .triggers import submit_profile_trigger, trigger_context

    with trigger_context(event):
        if not event.synchronous:
            submit_profile_trigger(event)
        if fire_targets and kd and kd.sync_targets:
            from .sync import fire_sync_targets

            fire_sync_targets(
                write_fn=sync_write_adapter,
                user_name=username,
                source_kd=kd,
                delta=delta,
                source=source,
            )


def _write_note(
    username: str,
    key: str,
    model_type: str,
    kd,
    *,
    delta: float | None,
    set_value: float | str | None,
    source: str,
    force_write: bool,
    expected_entry: Entry | _ExpectAbsent | None = None,
    use_cas: bool = False,
) -> str:
    """note 模型：文本直接进 ``value_text`` 列，不走数值管线、不触发同步。

    给了 CAS 快照时按**文本**做乐观并发：用户看到的文本已被别人改过就抛
    :class:`ProfileWriteConflict`，而不是静默覆盖。
    """
    if kd is None:
        logger.warning(f"profile_action: note key '{key}' 未在 profile.yaml 中定义")
        return ""
    text = str(set_value) if set_value is not None else (str(delta) if delta is not None else "")
    text = normalize_note_text(text, kd)
    old_entry = db_read_entry(username, model_type, key)
    old_text = old_entry.value_text if old_entry else None
    if old_entry and text == (old_text or "") and not force_write:
        return text
    event = _prepare_event(
        username, model_type, key,
        old_value=old_text, new_value=text, delta=None,
        source=source, kd=kd, op_type="set",
    )
    from functools import partial

    from .events import notify_updated
    from .transactions import after_commit

    if username:
        after_commit(partial(notify_updated, username))
    if event is None:
        return old_text or ""
    _submit_synchronous(event)
    if use_cas and expected_entry is not None:
        snapshot = expected_entry if isinstance(expected_entry, Entry) else None
        updated = db_update_if_current(
            username, model_type, key,
            expected_value=0,
            expected_updated_at=snapshot.event_at if snapshot else "",
            expected_entry_exists=snapshot is not None,
            new_value=0,
            op_type="set",
            delta_value=0,
            source=source,
            # 文本维度：比对用户看到的那段文本，而不是数值列。
            expected_value_text=(snapshot.value_text if snapshot else ""),
            value_text=text,
        )
        if not updated:
            raise ProfileWriteConflict(f"{username} {model_type}.{key} CAS failed")
    else:
        db_upsert(
            username, model_type, key, 0,
            op_type="set",
            value_text=text,
            source=source,
        )
    _dispatch_event(
        event, fire_targets=False, username=username, model_type=model_type,
        key=key, kd=kd, delta=0.0, source=source,
    )
    return text


def _read_numeric_current(username: str, model_type: str, key: str, kd) -> float:
    """步骤 1：读当前值。regen 按实时计算，锁定 key 已在调用方短路。"""
    raw = _read_current_value(username, model_type, key, kd)
    # note 模型已提前返回，此处必为数值类型；None/str 兜底为 0
    return float(raw or 0) if raw is None or isinstance(raw, str) else raw


def _materialize_regen(
    username: str,
    model_type: str,
    key: str,
    kd,
    *,
    current_entry: Entry | None,
    current_value: float,
    expected_entry: Entry | _ExpectAbsent | None,
) -> tuple[Entry | None, float, Entry | _ExpectAbsent | None]:
    """步骤 1.5：把「上次写入至今的恢复」先单独落成一条 regen 行。

    不固化就直接写，历史行会出现「old 是陈旧存储值、delta 却按恢复后基线算」，
    两处基线不一致：回放（delta 相加）、撤销、按来源聚合都会算错，当天的恢复
    也会从账本里消失。

    这一步不看「本进程是否同步过」：周期自动写已经取消，固化只发生在真实写入
    事务里，而那笔业务写入写的就是现场真值（OCR / DSL / 手动），不依赖远端基线。
    即使他端把这条 regen 行认成最新值，下一次观测写回的绝对真值会覆盖回来。
    """
    if model_type != MODEL_REGEN or not isinstance(kd, RegenKeyDef):
        return current_entry, current_value, expected_entry

    stored_value = float((current_entry.value if current_entry else 0) or 0)
    restored = compute_regen_entry(current_entry, kd)
    restored_value = float(restored.value)
    # 速率型的锚点就是上次写入时刻，把它写进条目会让下一次读重复累加这段恢复，
    # 所以落当前时刻；周期型用跨过的边界时刻，语义才是「该边界之后的值」。
    restored_at = None if is_realtime_regen(kd) else restored.event_at
    # 只要「确实恢复过」就落这一行，不按整数点位判断：不到 1 点的小数恢复
    # 若被合并进业务行，那一行就又不满足 new = old + delta 了。
    if _normalize_float_noise(restored_value - stored_value) == 0:
        return current_entry, current_value, expected_entry

    # 先落一条 regen 行：描述「至今实际恢复了多少」，值是恢复后的绝对值
    # （覆盖语义），source 留空——恢复是机制不是业务。随后业务写入（set/delta）
    # 另行成行。
    db_upsert(
        username, model_type, key, restored_value,
        event_at=restored_at,
        op_type="regen",
        delta_value=_normalize_float_noise(restored_value - stored_value),
        source="",
    )
    current_entry = db_read_entry(username, model_type, key)
    if expected_entry is not None:
        # 固化是本事务自己写的：CAS 期望值必须跟着换，否则会被误判成
        # 「其他进程更新过」，单进程一次消耗也会报冲突。
        expected_entry = current_entry
    return current_entry, float(restored.value), expected_entry


def _materialize_period_reset(
    username: str,
    model_type: str,
    key: str,
    kd,
    *,
    current_entry: Entry | None,
    expected_entry: Entry | _ExpectAbsent | None,
) -> tuple[bool, Entry | _ExpectAbsent | None]:
    """步骤 1.5：把「跨周期归零」先落成一条 ``reset`` 行（与 regen 同构）。

    读时归零只影响显示——库里还留着上个周期的满值。真实写入若直接按派生基线
    改值，账本就会出现「old 是旧周期满值、delta 却按 0 起算」的坏行：回放按
    delta 相加、撤销按 ``old - new`` 反推、按来源聚合都会算错。所以先把归零
    固化成一独立行（值 0、``event_at`` 取周期边界），再写业务行——每行都满足
    ``new = old + delta``，与 :func:`_materialize_regen` 的两行模式完全一致。

    判定照抄读取侧的单一入口 :func:`~.periods.quota_current_value`：派生值已经
    是 0、库里却不是 0，说明这一行还停在旧周期。

    **不落 0→0**：库里本来就是 0 时没有任何可固化的东西，写一条「0 变 0」的
    重置只会把账本刷满，也违背「只有真实变化才落行」的账本约束。

    返回 ``(是否落了 reset 行, 新的 CAS 期望值)``。
    """
    if (
        model_type != MODEL_QUOTA
        or not isinstance(kd, QuotaKeyDef)
        or current_entry is None
    ):
        return False, expected_entry
    stored_value = float(current_entry.value or 0)
    if _normalize_float_noise(stored_value) == 0:
        return False, expected_entry
    if _normalize_float_noise(quota_current_value(current_entry, kd)) != 0:
        return False, expected_entry
    try:
        boundary = get_period_boundary(
            kd.period, kd.reset_time, datetime.now(), getattr(kd, "reset_day", 0),
        )
    except (TypeError, ValueError):
        return False, expected_entry

    boundary_stamp = boundary.isoformat(timespec="seconds")
    db_upsert(
        username, model_type, key, 0,
        # 契约：reset 的 event_at 是周期边界时刻，不是执行墙钟。条目与账本行
        # 必须写同一个时刻：两台设备各自固化同一个周期时落的是同一条语义
        # （值 0、同一时刻），覆盖裁决不会因为谁先谁后而分叉；若这里记成当前
        # 时刻，一次晚到的归零就会压住别端本周期内的真实写入。
        event_at=boundary_stamp,
        history_ts=boundary_stamp,
        op_type="reset",
        delta_value=-stored_value,
        source="",
    )
    updated = db_read_entry(username, model_type, key)
    if expected_entry is not None:
        # 固化是本事务自己写的：CAS 期望值必须跟着换成刚落库的行，否则业务写入
        # 会被误判成「其他进程更新过」。
        expected_entry = updated
    return True, expected_entry


def _resolve_new_value(
    current_value: float,
    model_type: str,
    kd,
    *,
    delta: float | None,
    set_value: float | str | None,
) -> float:
    """目标新值 = 绝对值或旧值 ± 增量，再按模型规则 clamp。"""
    if set_value is not None:
        target = float(set_value)
    else:
        target = current_value + float(delta or 0)
    return _normalize_float_noise(_clamp(_normalize_float_noise(target), model_type, kd))


def _persist_numeric(
    username: str,
    model_type: str,
    key: str,
    *,
    value: float,
    delta_value: float,
    source: str,
    expected_entry: Entry | _ExpectAbsent | None,
    use_cas: bool,
    trigger_sync: bool,
) -> None:
    """写入数值并记账：调用方给了 CAS 期望值就走 compare-and-set，否则直接 upsert。"""
    if trigger_sync and use_cas and expected_entry is not None:
        # 三态：None=调用方不做 CAS；EXPECT_ABSENT=期望该行不存在（原空 dict）；
        # Entry=按打开界面时的快照做 CAS。
        snapshot = expected_entry if isinstance(expected_entry, Entry) else None
        absent = snapshot is None
        updated = db_update_if_current(
            username, model_type, key,
            expected_value=(snapshot.value if snapshot else 0) or 0,
            expected_updated_at=snapshot.event_at if snapshot else "",
            expected_entry_exists=not absent,
            new_value=value,
            new_updated_at=None,
            op_type="set",
            delta_value=delta_value,
            source=source,
        )
        if not updated:
            raise ProfileWriteConflict(f"{username} {model_type}.{key} CAS failed")
        return
    db_upsert(
        username, model_type, key, value,
        op_type="set",
        delta_value=delta_value,
        source=source,
    )


@profile_write
def profile_action(
    username: str,
    key: str,
    *,
    model_type: str | None = None,
    delta: float | None = None,
    set_value: float | str | None = None,
    source: str = tr("DSL 写入"),
    current_value: float | None = None,
    expected_entry: Entry | _ExpectAbsent | None = None,
    trigger_sync: bool = True,
    use_cas: bool = False,
    regen_progress_source: str = "target",
    force_write: bool = False,
) -> float | str:
    """统一 profile 写入入口

    数值模型（quota/regen/stock）：
    读当前值 → 计算新值 → clamp → 算 actual_delta → db_upsert → sync_targets

    note 模型：
    直接写入 value_text 列，不走数值管线，不触发同步。

    Parameters
    ----------
    username:
        用户名。
    key:
        profile key（自动识别模型类型）。
    delta:
        增量（与 set_value 二选一）。
    set_value:
        绝对设定值（与 delta 二选一）。数值模型内部转化为 delta；note 模型直接存储文本。
        内部转化为 delta = set_value - current，后续管线完全一致。
    source:
        变更来源，写入 history。

    Returns
    -------
    float | str
        数值模型返回写入后的新值；note 模型返回写入的文本；key 未定义时返回 0。
    """
    config = get_profile_config()
    model_type = model_type or config.get_model_type(key)
    if model_type is None:
        logger.warning(f"profile_action: key '{key}' 未在 profile.yaml 中定义")
        return 0
    kd = config.get_key(key, model_type=model_type)

    # 锁定短路：锁定 key 物理失效，任何写入一律拒绝。
    # 记 error 而不是 warning：走到这里说明调用方没先查 profile_locked，
    # 属于漏判，需要在日志里暴露出来（正常流程应当先判锁再决定是否写）。
    current_entry = db_read_entry(username, model_type, key)
    if current_entry is not None and current_entry.locked:
        logger.error(
            f"profile 写入被拒绝：{username}.{model_type}.{key} 已锁定"
            f"（来源 {source}）")
        if model_type == MODEL_NOTE:
            return current_entry.value_text or ""
        return current_entry.value or 0

    if model_type == MODEL_NOTE:
        return _write_note(
            username, key, model_type, kd,
            delta=delta, set_value=set_value, source=source,
            force_write=force_write,
            expected_entry=expected_entry, use_cas=use_cas,
        )

    if current_value is None or set_value is not None:
        current_value = _read_numeric_current(username, model_type, key, kd)
    current_entry, current_value, expected_entry = _materialize_regen(
        username, model_type, key, kd,
        current_entry=current_entry, current_value=current_value,
        expected_entry=expected_entry,
    )
    new_value = _resolve_new_value(
        current_value, model_type, kd, delta=delta, set_value=set_value)
    if new_value == current_value and not force_write:
        return current_value

    actual_delta = _normalize_float_noise(new_value - current_value)
    event = None
    if actual_delta != 0:
        event = _prepare_event(
            username, model_type, key,
            old_value=current_value, new_value=new_value, delta=actual_delta,
            source=source, kd=kd,
        )
        if event is None:
            return current_value
        _submit_synchronous(event)

    # 这笔写入确实要落库了：先把跨周期归零固化成 reset 行，再写业务行。
    # 放在「值没变」与变更脚本拒绝之后——纯读取、0→0、被脚本拦下的写入
    # 都不该在库里留下任何东西。
    _materialized, expected_entry = _materialize_period_reset(
        username, model_type, key, kd,
        current_entry=current_entry, expected_entry=expected_entry,
    )

    _persist_numeric(
        username, model_type, key, value=new_value,
        delta_value=actual_delta, source=source,
        expected_entry=expected_entry, use_cas=use_cas, trigger_sync=trigger_sync,
    )
    logger.debug(
        f"profile_action: {username}.{model_type}.{key} = "
        f"{new_value} (delta={actual_delta:+g})"
    )
    _dispatch_event(
        event, fire_targets=trigger_sync, username=username,
        model_type=model_type, key=key, kd=kd, delta=actual_delta, source=source,
    )
    return new_value


# ─── sync_engine 独立写入适配器 ──────────────────────────────


#: CAS 期望「该条目还不存在」的哨兵（对应旧协议里传空 dict 的语义）。
class _ExpectAbsent:
    """CAS 期望「该条目不存在」的哨兵（对应旧协议传空 dict 的语义）。"""


EXPECT_ABSENT = _ExpectAbsent()


@profile_write
def sync_write_adapter(
    user_name: str,
    model_type: str,
    key: str,
    *,
    delta: int | float,
    op_type: str = "delta",
    sync_from: str | None = None,
    source: str = "",
) -> tuple[int | float, int | float] | None:
    """同步引擎的写入适配器：读当前值 → 加 delta → clamp → 写入

    返回 (new_value, applied_delta)；写入失败返回 None，
    引擎据此中止该目标的下游递归。供 fire_sync_targets 注入使用。
    """
    config = get_profile_config()
    kd = config.get_key(key, model_type=model_type)
    if db_is_locked(user_name, model_type, key):
        # 目标被用户锁定：不是"写成功"，必须返回 None 让引擎中止下游递归，
        # 否则源 key 已扣、目标没动，还会继续往更下游传。
        logger.error(
            f"sync 目标已锁定，跳过同步写入：{user_name}.{model_type}.{key}")
        return None

    current_value = _read_current_value(user_name, model_type, key, kd)
    # sync 适配器仅用于数值模型
    if current_value is None or isinstance(current_value, str):
        current_value = 0.0
    new_value = _resolve_new_value(
        current_value, model_type, kd, delta=delta, set_value=None)
    actual_delta = _normalize_float_noise(new_value - current_value)

    # clamp 后值未变 → 不产生写入
    if new_value == current_value:
        return current_value, 0

    # 变更脚本看到的 old/new/delta 是**派生基线**上的值（`_read_current_value` 已经
    # 把 quota 归零、regen 恢复都算进去了），与下面物化出来的账本行是同一套基线：
    # 物化只把「这条派生值」正式落成一行，基线本身不变。两条前提要一起看——
    # 1. 速率型 regen 在两次计算之间仍会长一点点，漂移是毫秒级的点（±1e-6 量级），
    #    不足以让阈值判断翻转；2. 唯一会放大差异的是「这次写入恰好跨过周期边界的
    #    毫秒窗口」，那是决定文档主动排除的边界（见 profile 同步文档「设计限制」）。
    # 若哪天把 `_read_current_value` 改成返回存储值，这里构建的 event 就会与账本分叉，
    # 必须先把它挪到两次物化之后（`profile_action` 的顺序）。
    event = _prepare_event(
        user_name, model_type, key,
        old_value=current_value, new_value=new_value, delta=actual_delta,
        source=source, kd=kd,
    )
    if event is None:
        return current_value, 0
    _submit_synchronous(event)

    # 候选确实要写入后才固化恢复；目标写入与直接写入使用同一份恢复账本。
    # 速率型恢复仍在增长，业务增量必须按实际固化的基线重算，不能混用前一次读值。
    _, current_value, _ = _materialize_regen(
        user_name, model_type, key, kd,
        current_entry=db_read_entry(user_name, model_type, key),
        current_value=current_value, expected_entry=None,
    )
    new_value = _resolve_new_value(
        current_value, model_type, kd, delta=delta, set_value=None)
    actual_delta = _normalize_float_noise(new_value - current_value)

    # quota 目标跨周期时同样先固化归零，否则这一行会拿旧周期满值当 old、
    # 按 0 起算的 delta 记账（sync_targets 写 quota 是「逐战商店买配额」这类路径）。
    _materialize_period_reset(
        user_name, model_type, key, kd,
        current_entry=db_read_entry(user_name, model_type, key),
        expected_entry=None,
    )

    try:
        db_upsert(
            user_name, model_type, key, new_value,
            op_type="set",
            delta_value=actual_delta,
            sync_from=sync_from,
            source=source,
        )
    except Exception as e:
        logger.error(f"sync_write_adapter failed: {user_name}.{model_type}.{key}: {e}")
        raise

    # 本函数就是同步目标的写入器，再派发 sync_targets 会沿链无限递归。
    _dispatch_event(
        event, fire_targets=False, username=user_name, model_type=model_type,
        key=key, kd=kd, delta=actual_delta, source=source,
    )
    return new_value, actual_delta


