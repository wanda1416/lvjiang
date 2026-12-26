"""调律判定与评级 — TuningJudge

装备潜力判定、期望评级提取、行为表评级提供者。
纯逻辑类，不依赖 UI 操作原语，通过 ctx 获取判定配置。
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from loguru import logger

from lvjiang.apps.yysls.core.equip_parser import EquipmentData
from lvjiang.apps.yysls_tuning.core.evaluator import (
    get_rule_names,
    judge_equipment_potential,
    summarize_potential,
)
from lvjiang.apps.yysls_tuning.core.tuning_rules import (
    JUDGE_SCOPE_LABELS,
    RATING_LABELS,
    RATING_RANK,
    RatingProvider,
    ScanBehavior,
    TuneBehavior,
)
from lvjiang.apps.yysls_tuning.workflows.implementations.tuning.decisions import (
    BehaviorDecision,
)

from ......i18n import tr

if TYPE_CHECKING:
    from lvjiang.apps.yysls_tuning.workflows.tuning_context import TuningRunContext

_RATING_UNSET = object()


class TuningJudge:
    """调律判定与评级：潜力判定、期望评级、行为表评级提供者"""

    def __init__(self, ctx: TuningRunContext):
        self._ctx = ctx

    @staticmethod
    def expect_key(results: dict) -> str | None:
        """从潜力判定结果提取装备期望评级 key（适用规则最高档）

        跳过/不适用的规则不参与；无任何适用规则时返回 None
        （狗粮规则的期望条件永不命中）。
        """
        label_to_key = {v: k for k, v in RATING_LABELS.items()}
        best: str | None = None
        for r in (results or {}).values():
            if r.get("skipped") or r.get("not_applicable"):
                continue
            key = label_to_key.get(r.get("rating", ""))
            if key and (best is None or RATING_RANK[key] > RATING_RANK[best]):
                best = key
        return best

    def final_judge(self, equip_data: EquipmentData) -> dict:
        """终局判定：含转律模拟的各规则评级上限，返回结构化结果供 report/hook 消费"""
        results = judge_equipment_potential(
            equip_data, self._ctx.judge_configs, self._ctx.judge_rule_keys)
        for r in results.values():
            tag = (tr("不适用") if r["not_applicable"]
                   else tr("跳过") if r["skipped"] else r["rating"])
            logger.info(
                f"  终局判定 | {r['name']}: {tag}（{'；'.join(r['reasons'])}）")
        return results

    def judge_by_scope(self, equip_data: EquipmentData, scope: str,
                       keys: list[str]) -> dict:
        """按判定语义跑潜力判定（行为点的预期评级识别入口）

        incoming=运行期传入配置；all=全部规则默认配置；custom=
        自选 key 集 + 默认配置（已删除的 key 运行期过滤；全部无效
        时回落全部规则，宁多保留不误收）。
        """
        if scope == "incoming":
            return judge_equipment_potential(
                equip_data, self._ctx.judge_configs, self._ctx.judge_rule_keys)
        use_keys = None
        if scope == "custom" and keys:
            known = set(get_rule_names())
            use_keys = [k for k in keys if k in known]
            unknown = [k for k in keys if k not in known]
            if unknown:
                logger.warning(f"判定声明的规则不存在: {unknown}，已忽略")
            if not use_keys:
                logger.warning("判定声明的规则全部无效，按全部规则判定")
                use_keys = None
        return judge_equipment_potential(equip_data, None, use_keys)

    def rating_provider(self, equip_data: EquipmentData,
                        incoming: dict | None = None, *,
                        incoming_first_affix_only: bool = False,
                        incoming_rating: str | None | object = _RATING_UNSET,
                        ) -> RatingProvider:
        """构造行为表的评级提供者（同一装备当前词条状态内缓存）

        各规则按自身判定语义懒算评级（缓存键 (scope, keys,
        仅首词条)）；incoming 为已有的传入规则判定结果，作种子
        避免重复跑。种子必须落在与其口径一致的缓存键上：门槛按
        "仅首词条"判定得到的结果只能复用给同样声明仅首词条的规则，
        否则全词条规则会拿到偏高的评级。
        first_affix_only 时只注入首词条（其余槽视作空槽由潜力
        判定自由填充），避免回收掉非首词条已成垃圾但可重置
        调律的装备。无任何适用规则（部位/品阶不在任何判定
        范围）= 无调律价值，按业务约定兜底为垃圾档。
        """
        cache: dict[tuple, str] = {}
        if incoming is not None:
            seed_fao = incoming_first_affix_only and len(equip_data.affixes) > 1
            cache[("incoming", (), seed_fao)] = (
                self.expect_key(incoming) or "junk")
        elif incoming_rating is not _RATING_UNSET:
            # 材料处理每轮已有刚刷新的传入规则最高评级，只需把该值
            # 作为 incoming 缓存种子；全部/自选规则仍按需懒算。
            cache[("incoming", (), False)] = (
                str(incoming_rating) if incoming_rating else "junk")
        label = equip_data.name or equip_data.type

        def rating_of(scope: str, keys: list[str],
                      first_affix_only: bool = False) -> str:
            # 单词条装备无需构造副本，归一到全词条缓存键
            fao = first_affix_only and len(equip_data.affixes) > 1
            ck = (scope, tuple(keys), fao)
            if ck not in cache:
                target = equip_data
                if fao:
                    target = replace(
                        equip_data, affixes=equip_data.affixes[:1],
                        extra_data={**equip_data.extra_data,
                                    "affix_count": 1})
                    logger.info(
                        f"  [行为评级] {label} 仅按首词条判定评级"
                        f"（忽略其他 {len(equip_data.affixes) - 1} 条）")
                results = self.judge_by_scope(target, scope, keys)
                rating = self.expect_key(results) or "junk"
                cache[ck] = rating
                winning_names = [
                    str(result.get("name") or key)
                    for key, result in results.items()
                    if not result.get("skipped")
                    and not result.get("not_applicable")
                    and result.get("rating") == RATING_LABELS.get(rating)
                ]
                scope_label = JUDGE_SCOPE_LABELS.get(scope, scope)
                winners = (
                    f"（命中规则：{'、'.join(winning_names)}）"
                    if winning_names else "（无适用规则，兜底）"
                )
                logger.info(
                    f"  [行为评级] {label} 按{scope_label}判定为 "
                    f"{RATING_LABELS.get(rating, rating)}{winners}")
            return cache[ck]

        return rating_of

    def decide_scan(
        self,
        config: ScanBehavior,
        equip_data: EquipmentData,
        incoming: dict,
        *,
        incoming_first_affix_only: bool = False,
    ) -> BehaviorDecision:
        """纯扫描行为决策；不执行回收、导航或 UI 通知。"""
        part, quality, cap_pct = self.recycle_inputs(equip_data)
        action, reason = config.decide(
            part,
            quality,
            cap_pct,
            self.rating_provider(
                equip_data, incoming,
                incoming_first_affix_only=incoming_first_affix_only),
            [affix.name for affix in equip_data.affixes],
        )
        return BehaviorDecision.from_raw(action, reason)

    def decide_end(
        self,
        config: TuneBehavior,
        equip_data: EquipmentData,
        incoming: dict | None,
        *,
        full: bool,
    ) -> BehaviorDecision:
        """纯单轮结束行为决策；不执行重置、回收或继续动作。"""
        part, quality, cap_pct = self.recycle_inputs(equip_data)
        rating_of = self.rating_provider(equip_data, incoming)
        final_rating = (
            rating_of("incoming", [], False)
            if len(equip_data.affixes) >= 5 else None
        )
        action, reason = config.decide(
            part,
            quality,
            cap_pct,
            rating_of,
            full,
            [affix.name for affix in equip_data.affixes],
            final_rating,
        )
        return BehaviorDecision.from_raw(action, reason)

    @staticmethod
    def recycle_inputs(equip_data: EquipmentData,
                       ) -> tuple[str, str | None, float | None]:
        """行为规则匹配输入：(部位, 品阶, 首词条初始数值 cap_pct)

        首词条 cap_pct 不因调律改变，各行为点可用同一输入。
        """
        cap_pct = (equip_data.affixes[0].cap_pct
                   if equip_data.affixes else None)
        return equip_data.part, equip_data.quality, cap_pct

    def refresh_expectation(self, equip_data: EquipmentData,
                            ) -> tuple[dict, str | None]:
        """按传入规则刷新装备预期评级（每轮调律结束后取值）

        行为表评级另经评级提供者按各规则判定语义懒取。

        Returns: (传入规则判定结果, 最大预期评级 key)。
        """
        results = self.judge_by_scope(equip_data, "incoming", [])
        _, logs = summarize_potential(results)
        for line in logs:
            logger.info(f"  潜力判定 | {line}")
        return results, self.expect_key(results)
