"""用户 Profile 数据模型定义

四种通用数据模型的数据类：
- quota: 配额（周期任务/限额），周期结束自动清零
- regen: 再生（恢复状态），按规则回复，有上限
- stock: 库存（资源计数），纯数字，无颜色告警
- note: 备注（轻量标记），文本存储，不参与数值管线与同步

quota/regen/stock 的 key 可通过 sync_targets 配置触发器同步（跨模型、多目标、倍率、方向限定）。
note 不参与 sync_targets。

定义与存储完全镜像：profile.yaml 按模型归档，profile.db 通过 type 字段区分模型。
"""

from __future__ import annotations

from dataclasses import MISSING, dataclass, field, fields
from typing import Any

from ...i18n import tr

# core 内置周期；插件周期由 periods 注册表管理。
VALID_PERIODS = ("day", "week", "month")

# 模型类型常量
MODEL_QUOTA = "quota"
MODEL_REGEN = "regen"
MODEL_STOCK = "stock"
MODEL_NOTE = "note"

ALL_MODELS = (MODEL_QUOTA, MODEL_REGEN, MODEL_STOCK, MODEL_NOTE)

# Key 定义内分组。持久化使用稳定英文 key，界面负责本地化显示。
DEFAULT_KEY_GROUP = "default"

# 周期边界的通用默认时刻（框架层，不含任何游戏语义）：自然日 00:00。
# 具体游戏的重置时刻（例如燕云每日 05:00）属于游戏事实，必须由定义显式声明
# ``reset_time``——定义文件是跨端（桌面 / 网页 / 安卓）与跨版本共用的唯一载体，
# 把游戏事实留在代码默认值里会让「改了默认值」变成静默的行为漂移。
DEFAULT_RESET_TIME = "00:00"

MODEL_LABELS = {
    MODEL_QUOTA: tr("配额"),
    MODEL_REGEN: tr("再生"),
    MODEL_STOCK: tr("库存"),
    MODEL_NOTE: tr("备注"),
}

# 同步方向限定
DIR_BOTH = "both"  # 全向：任意变动触发
DIR_POS = "pos"    # 正向：仅数值增加触发
DIR_NEG = "neg"    # 负向：仅数值减少触发
VALID_DIRECTIONS = (DIR_BOTH, DIR_POS, DIR_NEG)
DIRECTION_LABELS = {DIR_BOTH: tr("全向"), DIR_POS: tr("正向"), DIR_NEG: tr("负向")}


# ─── 数据类 ────────────────────────────────────────────────


@dataclass
class SyncTargetDef:
    """同步目标定义

    key 采用 `model_type:key` 命名空间（如 `stock:credits`），跨模型无歧义。
    ratio 允许负数 / 小数：-1 表示反向同步，0.5 表示减半，0 表示禁用该目标。
    direction 方向限定：both=全向（任意变动触发），pos=正向（仅增加触发），
    neg=负向（仅减少触发）。
    source 可选：覆盖默认来源描述（未填时沿用触发 action 的 source）。
    lock_on_cap 满值锁定：本目标达到硬上限时是否把源 key 锁成 `—` 并禁止编辑，
        默认 True。同一个目标可能被多个源指向，一条边满了不代表别的源也该停用，
        所以这个开关属于边而不是源 key；派生计数器、真实资源等场景应取消勾选，
        此时目标满只表示增量不再写入它。
    """

    key: str = ""
    ratio: float = 1.0
    direction: str = DIR_BOTH
    source: str = ""
    lock_on_cap: bool = True

    def matches_delta(self, delta: int | float) -> bool:
        """源字段的实际变动是否满足此目标的倍率与方向条件。"""
        if self.ratio == 0 or delta == 0:
            return False
        if self.direction == DIR_POS:
            return delta > 0
        if self.direction == DIR_NEG:
            return delta < 0
        return True

    @classmethod
    def from_raw(cls, raw) -> "SyncTargetDef":
        if isinstance(raw, cls):
            return raw
        if isinstance(raw, dict):
            direction = str(raw.get("direction", DIR_BOTH)).strip()
            if direction not in VALID_DIRECTIONS:
                raise ValueError(f"无效的同步方向: {direction!r}，应为 {VALID_DIRECTIONS}")
            return cls(
                key=str(raw.get("key", "")).strip(),
                ratio=float(raw.get("ratio", 1.0)),
                direction=direction,
                source=str(raw.get("source", "")).strip(),
                lock_on_cap=bool(raw.get("lock_on_cap", True)),
            )
        # 兼容裸字符串（隐式 1:1 倍率）
        return cls(key=str(raw).strip())

    def to_dict(self) -> dict[str, Any]:
        """序列化：仅输出非默认字段"""
        result: dict[str, Any] = {"key": self.key}
        if self.ratio != 1.0:
            result["ratio"] = self.ratio
        if self.direction != DIR_BOTH:
            result["direction"] = self.direction
        if self.source:
            result["source"] = self.source
        if not self.lock_on_cap:
            result["lock_on_cap"] = False
        return result


def note_numeric_value(text: str) -> float | None:
    """note 文本能当数字用就返回它，否则 None

    note 存的是自由文本，但配置里给它保留了「上限 / 展示上限」开关。写入侧
    要据此决定取不取整、截不截断，展示侧要据此决定加不加 ``/上限`` 后缀——
    两边必须用同一套判断，否则会出现存的时候当数字、显示的时候当文本
    （或反过来）这种前后不一致。
    """
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def parse_sync_targets(raw) -> list[SyncTargetDef]:
    """解析 sync_targets 配置（dict / str / SyncTargetDef 混用列表）"""
    if not isinstance(raw, list):
        return []
    return [SyncTargetDef.from_raw(s) for s in raw if s]


def parse_sync_key(raw: str) -> tuple[str, str]:
    """解析命名空间 key

    'stock:credits' → ('stock', 'credits')
    裸 'credits'   → ('', 'credits')（隐式模型，由调用方按上下文推断）
    """
    raw = (raw or "").strip()
    if ":" in raw:
        ns, _, key = raw.partition(":")
        return ns.strip(), key.strip()
    return "", raw


def format_sync_label(sync_key: str) -> str:
    """将命名空间 key 渲染为人话标签（UI 用，中文冒号）

    'stock:credits' → '库存：积分'
    'quota:weekly_task' → '配额：周任务'
    解析失败降级到原始 ID。
    """
    model_type, key = parse_sync_key(sync_key)
    # 延迟导入避免 models 与 schema 循环依赖。
    try:
        from .schema import get_profile_config

        kd = get_profile_config().get_key(key, model_type=model_type or None)
    except Exception:
        kd = None
    if kd is None:
        return sync_key
    model_label = MODEL_LABELS.get(model_type, model_type or "")
    if model_label:
        return f"{model_label}：{kd.label}"
    return kd.label


@dataclass
class StepDef:
    """快捷增减幅度条目，携带来源描述

    旧格式 int 兼容：仅幅度，source 为空。
    dict 可使用 value/source 表示单项，也可使用 values/sources
    表示多项；加载后统一展开为逐条 StepDef。
    """

    value: int = 0
    source: str = ""
    # 只记录配置中显式的组合行边界；不参与业务相等比较，
    # 也不单独持久化。避免仅因数值相同就自动合并用户规则。
    _group_id: str = field(default="", repr=False, compare=False)

    @classmethod
    def from_raw(cls, raw) -> "StepDef":
        if isinstance(raw, dict):
            return cls(
                value=int(raw.get("value", 0)),
                source=str(raw.get("source", "")).strip(),
            )
        return cls(value=int(raw))

    def to_dict(self):
        """序列化：无 source 时退回纯 int，保持 YAML 简洁"""
        if not self.source:
            return self.value
        return {"value": self.value, "source": self.source}


def parse_steps(raw) -> list[StepDef]:
    """解析 steps 配置，将多来源紧凑写法展开为运行时逐条规则。"""
    if not isinstance(raw, list):
        return []
    result: list[StepDef] = []
    for index, item in enumerate(raw):
        if isinstance(item, dict) and (
            isinstance(item.get("values"), list)
            or isinstance(item.get("sources"), list)
        ):
            raw_values = (
                item["values"]
                if isinstance(item.get("values"), list)
                else [item.get("value", 0)]
            )
            values = list(dict.fromkeys(int(value) for value in raw_values))
            raw_sources = (
                item["sources"]
                if isinstance(item.get("sources"), list)
                else [item.get("source", "")]
            )
            sources = list(dict.fromkeys(
                str(source).strip() for source in raw_sources
                if str(source).strip()
            )) or [""]
            result.extend(
                StepDef(
                    value=value,
                    source=source,
                    _group_id=f"loaded:{index}",
                )
                for source in sources
                for value in values
            )
            continue
        result.append(StepDef.from_raw(item))
    return result


def serialize_steps(steps: list[StepDef]) -> list[int | dict[str, Any]]:
    """仅保留用户显式编辑的多值组合，不根据内容自动合并。"""
    grouped: dict[str, list[StepDef]] = {}
    for step in steps:
        if step._group_id:
            grouped.setdefault(step._group_id, []).append(step)

    compact: list[int | dict[str, Any]] = []
    emitted: set[str] = set()
    for step in steps:
        group_id = step._group_id
        if not group_id:
            compact.append(step.to_dict())
            continue
        if group_id in emitted:
            continue
        emitted.add(group_id)
        members = grouped[group_id]
        values = list(dict.fromkeys(member.value for member in members))
        sources = list(dict.fromkeys(member.source for member in members))
        pairs = {(member.source, member.value) for member in members}
        expected_pairs = {
            (source, value) for source in sources for value in values
        }
        if pairs != expected_pairs:
            compact.extend(member.to_dict() for member in members)
            continue
        payload: dict[str, Any] = {
            ("value" if len(values) == 1 else "values"):
                values[0] if len(values) == 1 else values,
            ("source" if len(sources) == 1 else "sources"):
                sources[0] if len(sources) == 1 else sources,
        }
        compact.append(payload)
    return compact


@dataclass
class KeyDef:
    """所有模型共有的基础字段

    不含 model 字段 — 模型类型由 profile.yaml 的父节点决定。
    cap: 上限值，None 表示无上限。
    soft: True 表示软上限（仅提醒），False 表示硬上限（强制截断）。
    show_cap: 是否在总览中展示上限（value/cap），默认否。
    decimal: 是否支持小数输入，默认否。UI 层据此选择 IntValidator 或 DoubleValidator。
    sources: 来源词表，增加操作时供下拉选择。
    uses: 用途词表，减少操作时供下拉选择。
    sync_targets: 触发器同步目标列表，任意模型类型的 action 动作都会触发；
        每个目标独立倍率（允许负数 / 小数），key 采用 `model_type:key` 命名空间。
    """

    key: str = ""
    group: str = DEFAULT_KEY_GROUP
    label: str = ""
    description: str = ""
    cap: int | None = None
    soft: bool = False
    show_cap: bool = False
    decimal: bool = False
    sources: list[str] = field(default_factory=list)
    uses: list[str] = field(default_factory=list)
    sync_targets: list[SyncTargetDef] = field(default_factory=list)
    change_script: str = ""
    change_script_sync: bool = False
    #: 加载时的原始 dict。只用于写回时补齐**我们不认识的字段**——插件可能给
    #: 定义加了自己的字段，而 from_dict 只认已知字段，直接重写就等于替用户
    #: 删数据。不参与相等比较，也不出现在 repr 里。
    raw: dict[str, Any] = field(
        default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> KeyDef:
        return cls(
            key=data.get("key", ""),
            group=normalize_key_group(data.get("group")),
            label=data.get("label", ""),
            description=data.get("description", ""),
            cap=data.get("cap"),
            soft=data.get("soft", False),
            show_cap=data.get("show_cap", False),
            decimal=data.get("decimal", False),
            sources=[str(s).strip() for s in data.get("sources", []) if str(s).strip()],
            uses=[str(s).strip() for s in data.get("uses", []) if str(s).strip()],
            sync_targets=parse_sync_targets(data.get("sync_targets", [])),
            change_script=str(data.get("change_script", "")).strip(),
            change_script_sync=bool(data.get("change_script_sync", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        """序列化为 dict（仅输出非默认值）

        已知字段一律以当前值为准——用户把某项清回默认值就该从 YAML 里消失，
        不能被原始快照顶回来。只有**不认识的字段**才从 raw 里补回去。
        """
        result: dict[str, Any] = {}
        for f in fields(self):
            if f.name == "raw":
                continue
            if f.name == "group":
                # 默认分组也显式写出，并保持在 key 之后，便于直接阅读 YAML。
                result["group"] = normalize_key_group(self.group)
                continue
            val = getattr(self, f.name)
            # 处理 default 和 default_factory
            if f.default is not MISSING:
                if val == f.default:
                    continue
            elif f.default_factory is not MISSING:
                if val == f.default_factory():
                    continue
            if f.name == "steps" and isinstance(val, list):
                result[f.name] = serialize_steps(val)
            # 其他子 dataclass 列表统一序列化
            elif isinstance(val, list) and val and hasattr(val[0], "to_dict"):
                result[f.name] = [v.to_dict() for v in val]
            else:
                result[f.name] = val
        known = {f.name for f in fields(self)}
        preserved = {
            name: value for name, value in (self.raw or {}).items()
            if name not in known
        }
        result.update(preserved)
        return result


def normalize_key_group(raw: Any) -> str:
    """规范化定义分组；旧配置缺失或空白时归入默认分组。"""
    value = str(raw or "").strip()
    return value or DEFAULT_KEY_GROUP


def group_key_definitions(key_defs: list[KeyDef]) -> dict[str, list[KeyDef]]:
    """按定义出现顺序分组，并保持组内 key 的相对顺序。"""
    grouped: dict[str, list[KeyDef]] = {}
    for key_def in key_defs:
        grouped.setdefault(normalize_key_group(key_def.group), []).append(key_def)
    return grouped


@dataclass
class QuotaKeyDef(KeyDef):
    """配额数据模型 — 周期任务/限额

    周期结束自动清零，无累积概念。
    通过 sync_targets（继承自 KeyDef）配置触发器同步，任意 action 动作都会触发。

    reset_day:
        week 周期: 1=周一 ... 7=周日（0 或未设置 → 默认周一）
        month 周期: 1-31 表示每月第几天（0 或未设置 → 默认 1 号）
    reset_time:
        周期边界的钟面时刻，默认取框架常量 ``DEFAULT_RESET_TIME``（00:00）。
        游戏内的实际重置时刻（燕云：每日 05:00）由定义显式声明。
    steps:
        自定义增减幅度，正值=增加，负值=减少，每条可携带来源描述。
        例如 [{value: 100, source: 商店}] 右键菜单显示「商店(+100)」。
        纯 int 条目兼容旧格式，菜单标签退回 ±N。
    increment_only:
        单向增加模式。勾选后右键菜单只显示「增加...」，不提供减少功能。
    """

    period: str = "week"
    steps: list[StepDef] = field(default_factory=list)
    reset_time: str = DEFAULT_RESET_TIME
    reset_day: int = 0
    increment_only: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QuotaKeyDef:
        base = KeyDef.from_dict(data)
        return cls(
            key=base.key,
            group=base.group,
            label=base.label,
            description=base.description,
            cap=base.cap,
            soft=base.soft,
            show_cap=base.show_cap,
            decimal=base.decimal,
            sources=base.sources,
            uses=base.uses,
            sync_targets=base.sync_targets,
            change_script=base.change_script,
            change_script_sync=base.change_script_sync,
            period=data.get("period", "week"),
            steps=parse_steps(data.get("steps", [])),
            reset_time=data.get("reset_time", DEFAULT_RESET_TIME),
            reset_day=data.get("reset_day", 0),
            increment_only=data.get("increment_only", False),
        )


@dataclass
class RegenKeyDef(KeyDef):
    """再生数据模型 — 恢复状态

    regen_type:
        realtime = 按速率连续恢复，period 只是速率单位；
        boundary = 经过准点边界才恢复。
    regen_rate_value / regen_rate_unit: realtime 使用，每个单位时间恢复多少点。
    regen_amount / regen_period: boundary 使用，每个边界恢复多少点。
    reset_time: boundary 的 day/week 周期使用，指定重置时刻；默认取框架常量
        ``DEFAULT_RESET_TIME``（00:00），游戏内的实际时刻由定义显式声明。
    reset_day: boundary 的 week 周期使用，1=周一 ... 7=周日（0=默认周一）。
    steps: 自定义增减幅度，正值=增加，负值=减少，可携带来源描述。
    """

    regen_type: str = "realtime"
    regen_rate_value: float = 0.0
    regen_rate_unit: str = "minute"
    regen_amount: float = 0.0
    regen_period: str = "day"
    reset_time: str = DEFAULT_RESET_TIME
    reset_day: int = 0
    alert_orange: int | None = None  # 橙色告警阈值（低）
    alert_red: int | None = None     # 红色告警阈值（高）
    steps: list[StepDef] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RegenKeyDef:
        base = KeyDef.from_dict(data)
        return cls(
            key=base.key,
            group=base.group,
            label=base.label,
            description=base.description,
            cap=base.cap,
            soft=base.soft,
            show_cap=base.show_cap,
            decimal=base.decimal,
            sources=base.sources,
            uses=base.uses,
            sync_targets=base.sync_targets,
            change_script=base.change_script,
            change_script_sync=base.change_script_sync,
            regen_type=data.get("regen_type", "realtime"),
            regen_rate_value=data.get("regen_rate_value", 0.0),
            regen_rate_unit=data.get("regen_rate_unit", "minute"),
            regen_amount=data.get("regen_amount", 0.0),
            regen_period=data.get("regen_period", "day"),
            reset_time=data.get("reset_time", DEFAULT_RESET_TIME),
            reset_day=data.get("reset_day", 0),
            alert_orange=data.get("alert_orange"),
            alert_red=data.get("alert_red"),
            steps=parse_steps(data.get("steps", [])),
        )


@dataclass
class StockKeyDef(KeyDef):
    """库存数据模型 — 资源计数

    纯计数器，可设上限（软/硬）。
    soft=True 时上限为软上限（仅提醒），soft=False 时为硬上限。
    steps: 自定义增减幅度，正值=增加，负值=减少，可携带来源描述。
    """

    steps: list[StepDef] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StockKeyDef:
        base = KeyDef.from_dict(data)
        return cls(
            key=base.key,
            group=base.group,
            label=base.label,
            description=base.description,
            cap=base.cap,
            soft=base.soft,
            show_cap=base.show_cap,
            decimal=base.decimal,
            sources=base.sources,
            uses=base.uses,
            sync_targets=base.sync_targets,
            change_script=base.change_script,
            change_script_sync=base.change_script_sync,
            steps=parse_steps(data.get("steps", [])),
        )


@dataclass
class NoteKeyDef(KeyDef):
    """备注数据模型 — 轻量标记

    无模型专属字段，仅继承 KeyDef 基类。
    存储走 value_text 列（文本），不参与数值管线。
    不参与 ProfileEngine tick，不参与 sync_targets。
    """

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NoteKeyDef:
        base = KeyDef.from_dict(data)
        return cls(
            key=base.key,
            group=base.group,
            label=base.label,
            description=base.description,
            cap=base.cap,
            soft=base.soft,
            show_cap=base.show_cap,
            decimal=base.decimal,
            sources=base.sources,
            uses=base.uses,
            sync_targets=base.sync_targets,
            change_script=base.change_script,
            change_script_sync=base.change_script_sync,
        )


# ─── 模型类型 -> 数据类映射 ─────────────────────────────────

MODEL_CLASSES: dict[str, type[KeyDef]] = {
    MODEL_QUOTA: QuotaKeyDef,
    MODEL_REGEN: RegenKeyDef,
    MODEL_STOCK: StockKeyDef,
    MODEL_NOTE: NoteKeyDef,
}


def parse_key_def(model_type: str, data: dict[str, Any]) -> KeyDef:
    """根据模型类型分发到对应数据类。

    顺带把原始 dict 留底：各子类的 from_dict 只读已知字段，不留底的话，插件
    自带的字段会在下一次保存时被静默抹掉。
    """
    cls = MODEL_CLASSES.get(model_type)
    if cls is None:
        raise ValueError(f"未知模型类型: {model_type}")
    key_def = cls.from_dict(data)
    key_def.raw = dict(data)
    return key_def
