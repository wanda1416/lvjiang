"""内置函数 - 用户 Profile 读写

提供 DSL 工作流对 quota/regen/stock/note 四模型的访问能力。
默认通过 _engine.run_username 获取当前用户名；profile_get 可显式读取指定用户。
"""

from loguru import logger

from lvjiang.workflows.builtins._registry import builtin_func

from ...i18n import tr
from ..profile_triggers import install_profile_trigger_executor

install_profile_trigger_executor()

#: 本模块函数的缺省分组；个别函数用 @builtin_func(group=...) 覆盖
GROUP = "玩家档案"


def _get_username(_engine) -> str:
    """从引擎获取当前用户名；未绑定用户时拒绝隐式读写。"""
    username = getattr(_engine, "run_username", "")
    if not isinstance(username, str) or not username.strip():
        raise ValueError("Profile 操作缺少执行用户名；请先绑定用户")
    return username


@builtin_func('profile_reject')
def _profile_reject(_engine, message: str, *args):
    """拒绝当前同步候选写入，包括所有关联数值、历史与异步事件。"""
    from ...core.profile.transactions import current_transaction, reject_write
    from ...core.profile.triggers import current_trigger_event

    event = current_trigger_event()
    if event is None or not event.synchronous or current_transaction() is None:
        raise ValueError('profile_reject 只能在同步变更脚本中调用')
    reject_write(str(message))


@builtin_func(
    'profile_history_aggregate',
    group=GROUP,
    returns='float',
    summary='按周期聚合当前用户的历史变动量',
    params={
        'key': '档案键名，可写 model:key',
        'operation': 'sum / count / min / max / avg；空结果为 0',
        'source': '只统计该来源；省略为全部来源',
        'change_types': '只统计这些变动类型，字符串或列表；省略为全部类型',
        'direction': 'all / pos / neg；按实际变动量正负筛选',
        'period': 'current 取该 key 自己声明的周期；也可直接写周期名；省略为全部历史',
    },
)
def _profile_history_aggregate(
    _engine, key: str, operation: str = 'sum', source: str | None = None,
    change_types=None, direction: str = 'all', period: str | None = None,
) -> float:
    """按周期聚合历史变动量，当前用户隔离。

    period 省略（或 all）时聚合全部历史；current 按该 key 自己声明的周期
    （quota 的 period、boundary 型 regen 的 regen_period）取本周期；也可以直接
    写周期名（day / week / month / season / half_season …）。周期边界时刻与
    reset_day 一律取自 key 定义，脚本不自己算时间。
    quota 与 boundary 型 regen 之外的 key 没有周期概念，只能省略 period。

    周期窗口是 [本周期起点, 下一边界)；窗口内不计 reset 行——它把上一周期余额
    固化成 0、event_at 恰好落在窗口起点上，算进来会让本周期凭空多一笔负变动。
    要把 reset 也统计进去时显式传 change_types。

    .wf 用法:
        # 全部历史：该来源累计获得（正向 set/delta）
        eval $received = profile_history_aggregate($key, "sum", $source, ["set", "delta"], "pos")
        # 本周期（key 声明的周期）内的净变动
        eval $net = profile_history_aggregate("niaoniao_of_week", "sum", null, null, "all", "current")
    """
    port = getattr(_engine, "profile_port", None)
    if port is not None:
        return float(port.history_aggregate(
            _get_username(_engine),
            key,
            operation=operation,
            source=source,
            change_types=change_types,
            direction=direction,
            period=period,
        ))
    from ...core.profile.models import DEFAULT_RESET_TIME, parse_sync_key
    from ...core.profile.periods import current_period_window, key_period
    from ...core.profile.repository import get_profile_db
    from ...core.profile.schema import get_profile_config

    model, name = parse_sync_key(key)
    config = get_profile_config()
    resolved_model = model or config.get_model_type(name)
    if resolved_model is None or resolved_model == 'note':
        raise ValueError('历史数值聚合需要明确的数值模型 key')
    if isinstance(change_types, str):
        change_types = [change_types]

    since = until = None
    exclude_types = None
    wanted = str(period or "").strip()
    if wanted.lower() not in ("", "all", "none"):
        declared = key_period(config.get_key(name, model_type=resolved_model))
        if wanted.lower() == "current":
            if declared is None:
                raise ValueError(
                    f"profile_history_aggregate: {name} 没有声明周期（仅 quota 与"
                    " boundary 型 regen 有），无法按当前周期聚合")
            period_name, reset_time, reset_day = declared
        else:
            period_name = wanted
            reset_time, reset_day = declared[1:] if declared else (DEFAULT_RESET_TIME, 0)
        try:
            start, end = current_period_window(period_name, reset_time, reset_day)
        except ValueError as error:
            # 赛季类周期的边界来自游戏配置：配置没覆盖当前时间就必须报错，
            # 不能悄悄退回「全部历史」把聚合口径变成另一回事。
            raise ValueError(
                f"profile_history_aggregate: 无法解析周期 {period_name} 的边界（{error}）") from error
        since = start.isoformat(timespec="seconds")
        until = end.isoformat(timespec="seconds") if end else None
        if change_types is None:
            exclude_types = ["reset"]

    return get_profile_db().aggregate_history(
        _get_username(_engine), resolved_model, name, operation=operation, source=source,
        change_types=change_types, direction=direction, since=since, until=until,
        exclude_change_types=exclude_types,
    )


@builtin_func(
    "user_get",
    params={
        "username": "内部用户名",
        "key": "档案键名",
        "*args": "其余参数忽略",
    },
)
def _user_get(_engine, username: str, key: str, *args):
    """按内部用户名读取用户资料属性；不存在时返回 null。"""
    if not username or not key:
        return None
    snapshot = getattr(_engine, "user_attributes_snapshot", None)
    if isinstance(snapshot, dict) and str(username) in snapshot:
        attributes = snapshot[str(username)]
        return attributes.get(str(key)) if isinstance(attributes, dict) else None
    from ...core.users.document import get_user_attribute

    return get_user_attribute(
        str(username), str(key), getattr(_engine, "users_dir", None)
    )


@builtin_func(
    "profile_get",
    params={
        "key": "档案键名",
        "username": "目标用户，省略为当前用户",
        "*args": "其余参数忽略",
    },
)
def _profile_get(_engine, key: str, username: str | None = None, *args) -> float | str | None:
    """读取 profile 属性值（自动识别模型类型）

    走共享读取管线 core.profile.service.profile_read()，与 UI 读取路径一致：
    自动识别模型类型 → 读 entry → regen 实时计算。
    note 模型返回文本字符串，其他模型返回数值。
    key 不存在返回 None。

    可传第二个参数读取同一批量执行单元中其他用户的当前值。

    .wf 用法:
        eval $value = profile_get("weekly_task")
        eval $other = profile_get("weekly_task", $username)
        if $value != null
            log concat("周任务进度: ", $value)
        end
    """
    if not key:
        logger.warning("profile_get: key 为空")
        return None

    target = str(username) if username else _get_username(_engine)
    port = getattr(_engine, "profile_port", None)
    if port is not None:
        return port.get(target, key)
    from ...core.profile.service import profile_read
    return profile_read(target, key)


@builtin_func(
    "profile_locked",
    group="玩家档案",
    params={
        "key": "档案键名",
        "username": "目标用户，省略为当前用户",
        "*args": "其余参数忽略",
    },
    returns="bool",
    summary="该用户是否把这个 key 标记为失效（锁定后引擎忽略其值）",
)
def _profile_locked(_engine, key: str, username: str | None = None, *args) -> bool:
    """查询 profile key 是否被该用户锁定

    锁定表示这个 key 对该用户物理失效：profile_get 返回 null、所有写入被
    拒绝、周期重置不再发生，值会永久停在锁定时的样子。工作流应先用它判断，
    再决定要不要为这个 key 购买/记账，而不是拿 profile_get 的 null 去比较。

    .wf 用法:
        if not profile_locked("baiye_rl_sw_of_month")
            call buy_baiye_goods(...)
        end
    """
    if not key:
        return False
    target = str(username) if username else _get_username(_engine)
    port = getattr(_engine, "profile_port", None)
    if port is not None:
        return bool(port.is_locked(target, key))
    from ...core.profile.service import profile_is_locked
    return profile_is_locked(target, key)


@builtin_func(
    "profile_set",
    params={
        "key": "档案键名",
        "value": "写入值",
        "source": "来源标记",
        "*args": "其余参数忽略",
    },
)
def _profile_set(
    _engine, key: str, value, source: str | None = None, *args,
) -> float | str:
    """写入 profile 属性值（自动识别模型类型）

    走共享写入管线 profile_action()，与 UI 增量写入完全一致：
    数值模型: clamp → delta_value → db_upsert → sync_targets。
    note 模型: 文本直接写入 value_text 列，不走数值管线。
    source 可由工作流显式传入；省略时兼容使用 "DSL 写入"。

    .wf 用法:
        eval profile_set("weekly_task", 10, "日常任务")
        eval profile_set("energy", 100)
        eval profile_set("user_note", "已完成")
    """
    if not key:
        logger.warning("profile_set: key 为空")
        return 0

    username = _get_username(_engine)
    write_source = str(source).strip() if source else tr("DSL 写入")
    port = getattr(_engine, "profile_port", None)
    if port is not None:
        return port.set_value(username, key, value, write_source)
    from ...core.profile.schema import get_profile_config
    from ...core.profile.service import profile_action
    config = get_profile_config()
    model_type = config.get_model_type(key) or ""

    # note 模型允许字符串值，不强制转 float
    if model_type == "note":
        # bool/0/None 视为清空备注，其余转字符串
        if value is None or value is False or value == 0:
            text = ""
        else:
            text = str(value)
        return profile_action(
            username, key, set_value=text,
            source=write_source,
        )

    try:
        value_num = float(value)
    except (TypeError, ValueError):
        logger.warning(f"profile_set: value 无法转为数字: {value!r}")
        return 0

    return profile_action(username, key, set_value=value_num, source=write_source)


@builtin_func(
    "profile_observe",
    params={
        "key": "档案键名",
        "value": "观测值",
        "source": "来源标记",
        "*args": "其余参数忽略",
    },
)
def _profile_observe(
    _engine, key: str, value, source: str | None = None, *args,
) -> dict:
    """按当前配额周期同步外部观测值，同周期内拒绝较小值。

    返回 ``{accepted, value, reason}``；仅支持 quota，未定义或其他模型不会
    被写入。周期边界由 Profile key 自身的 period/reset 配置决定。
    """
    if not key:
        return {"accepted": False, "value": -1, "reason": "undefined"}

    username = _get_username(_engine)
    write_source = str(source).strip() if source else tr("DSL OCR 观测")
    port = getattr(_engine, "profile_port", None)
    if port is not None:
        return port.observe(username, key, value, write_source)
    from ...core.profile.service import profile_observe
    return profile_observe(username, key, value, source=write_source)


@builtin_func(
    "profile_inc",
    params={
        "key": "档案键名",
        "delta": "增量",
        "source": "来源标记",
        "*args": "其余参数忽略",
    },
)
def _profile_inc(
    _engine, key: str, delta=1, source: str | None = None, *args,
) -> float:
    """按增量修改 profile 属性值（自动识别模型类型）

    走共享写入管线 profile_action()，与 UI 增量写入完全一致：
    clamp → delta_value → db_upsert → sync_targets。
    source 可由工作流显式传入；省略时兼容使用 "DSL 写入"。

    .wf 用法:
        # 完成任务，配额 -1
        eval $remaining = profile_inc("weekly_task", 1, "日常任务")
        log concat("周任务进度: ", $remaining)

        # 消耗通用资源
        eval $energy = profile_inc("energy", -30)
    """
    if not key:
        logger.warning("profile_inc: key 为空")
        return 0

    try:
        delta_num = float(delta)
    except (TypeError, ValueError):
        logger.warning(f"profile_inc: delta 无法转为数字: {delta!r}")
        return 0

    username = _get_username(_engine)
    write_source = str(source).strip() if source else tr("DSL 写入")
    port = getattr(_engine, "profile_port", None)
    if port is not None:
        result = port.inc(username, key, delta_num, write_source)
        return float(result) if not isinstance(result, str) else 0.0

    from ...core.profile.schema import get_profile_config
    config = get_profile_config()
    model_type = config.get_model_type(key) or ""
    if model_type == "note":
        logger.warning(f"profile_inc: note 模型 key '{key}' 不支持增量操作")
        return 0

    from ...core.profile.service import profile_action
    result = profile_action(username, key, delta=delta_num, source=write_source)
    return float(result) if not isinstance(result, str) else 0.0


@builtin_func(
    "profile_model",
    params={
        "key": "档案键名",
        "*args": "其余参数忽略",
    },
)
def _profile_model(_engine, key: str, *args) -> str:
    """查询 profile key 所属的模型类型

    返回 "quota"、"regen"、"stock"、"note" 之一；key 未定义返回空字符串。

    .wf 用法:
        eval $model = profile_model("weekly_task")
        if $model == "quota"
            log "这是配额类型"
        end
    """
    if not key:
        return ""

    port = getattr(_engine, "profile_port", None)
    if port is not None:
        return str(port.model_type(key) or "")
    from ...core.profile.schema import get_profile_config
    config = get_profile_config()
    return config.get_model_type(key) or ""


@builtin_func(
    "profile_declare",
    params={
        "model_type": "模型类型",
        "key": "档案键名",
        "definition": "未定义时使用的初始值",
        "*args": "其余参数忽略",
    },
)
def _profile_declare(
    _engine, model_type: str, key: str, definition, *args,
) -> dict:
    """声明工作流依赖的 profile key，未定义时按 definition 创建

    幂等导入：key 已存在（任意模型）不修改，仅返回 created=False；
    创建后立即刷新配置单例，同一工作流后续 profile_get / profile_set /
    profile_model 可直接使用。definition 校验失败不抛异常，返回 ok=False，
    工作流功能退化为「key 未定义」现状，不阻断执行。

    系统业务工作流通过 subcall/profile_registry.wf 的 declare_profiles
    集中声明依赖；自定义工作流也可直接调用本函数：
        eval profile_declare("quota", "nn_bugan_of_week",
            {"label": "不肝", "cap": 1, "increment_only": true})
        eval profile_declare("stock", "changmingyu", {"label": "长鸣玉"})
    """
    model_type = str(model_type or "").strip()
    key = str(key or "").strip()
    if not model_type or not key:
        return {"ok": False, "created": False, "key": key,
                "reason": "model/key 参数为空"}
    if not isinstance(definition, dict):
        return {"ok": False, "created": False, "key": key,
                "reason": "definition 必须是字典"}

    port = getattr(_engine, "profile_port", None)
    if port is not None:
        return port.declare(model_type, key, definition)
    from ...core.profile.models import parse_key_def
    from ...core.profile.schema import edit_profile_config
    from ...core.profile.transactions import current_transaction, reject_write
    if current_transaction() is not None:
        reject_write('Profile 事务内不能创建文件中的模型定义；请在任务开始前声明依赖')

    try:
        key_def = parse_key_def(model_type, {"key": key, **definition})
    except Exception as exc:  # noqa: BLE001 - 声明失败不阻断工作流
        logger.warning(
            f"profile_declare: '{key}' 定义无效（{model_type}）: {exc}")
        return {"ok": False, "created": False, "key": key,
                "reason": f"invalid_definition: {exc}"}

    try:
        with edit_profile_config() as edit:
            existing_model = edit.schema.get_model_type(key)
            if existing_model:
                edit.skip()
                if existing_model != model_type:
                    logger.warning(
                        f"profile_declare: '{key}' 已定义为 {existing_model} 模型，"
                        f"与声明的 {model_type} 不一致，保留现有定义不修改")
                return {"ok": True, "created": False, "key": key,
                        "reason": "already_defined"}
            edit.schema.keys_by_model.setdefault(model_type, []).append(key_def)
    except Exception as exc:  # noqa: BLE001
        logger.error(f"profile_declare: 保存 profile.yaml 失败（{key}）: {exc}")
        return {"ok": False, "created": False, "key": key,
                "reason": f"save_failed: {exc}"}

    label = getattr(key_def, "label", "") or key
    logger.info(
        f"profile_declare: 已创建 {model_type}:{key}（{label}），"
        "来源工作流依赖声明")
    return {"ok": True, "created": True, "key": key, "reason": ""}


@builtin_func(
    "profile_all",
    params={
        "*args": "其余参数忽略",
    },
)
def _profile_all(_engine, *args) -> dict:
    """获取当前用户的全部 profile 数据

    走共享读取管线 core.profile.service.profile_read_all()，与 UI 读取路径一致：
    读全部 entry → regen 条目按当前时间计算。

    返回 {model_type: {key: {value, event_at}}} 结构的字典。

    .wf 用法:
        eval $all = profile_all()
        eval $quota = $all.quota
        collect $all as "profile"
    """
    username = _get_username(_engine)
    port = getattr(_engine, "profile_port", None)
    if port is not None:
        return port.read_all(username)
    from ...core.profile.service import profile_read_all
    return profile_read_all(username)


@builtin_func(
    "profile_cap",
    params={
        "key": "档案键名",
        "*args": "其余参数忽略",
    },
)
def _profile_cap(_engine, key: str, *args) -> int | float:
    """读取 profile key「定义里的上限 cap」（只读定义，不读当前值）

    key 未定义、或定义里没写 cap（无上限）时返回 0 —— 两者语义相同：
    调用方无法据此判定额度，按「不能判定 = 保守放行」处理。

    与 profile_get 的区别：profile_get 是当前值，本函数是那条定义的上限。
    有了它，登录前（批量可执行性检查）就能判断额度是否已满，不必先进游戏读屏；
    上限本身只在 Profile 总览/定义里手工维护，工作流不写入。

    .wf 用法:
        eval $cap = profile_cap("point_of_slhbh")      # 600
        if $cap > 0 and profile_get("point_of_slhbh") >= $cap
            log "已满，跳过"
        end
    """
    if not key:
        return 0

    port = getattr(_engine, "profile_port", None)
    if port is not None:
        cap = port.cap(str(key))
        return cap if isinstance(cap, (int, float)) else 0
    from ...core.profile.schema import get_profile_config
    definition = get_profile_config().get_key(str(key))
    cap = getattr(definition, "cap", None) if definition is not None else None
    return cap if isinstance(cap, (int, float)) else 0
