"""调律评级钩子默认实现：桥接 evaluator 与 tuning_rules 到 yysls 评级钩子。"""
from __future__ import annotations

from lvjiang.apps.yysls.core.equip_parser import EquipmentData
from lvjiang.apps.yysls.core.graduation.rating_hook import (
    TuningCandidateEval,
    TuningRuleOption,
    register_rating_provider,
)

from ..tuning_rules import get_tuning_rule_manager
from . import get_tuning_judge, get_tuning_rules


class DefaultTuningRatingProvider:
    """基于本地调律规则与评估器的评级提供者。"""

    def list_options(self) -> list[TuningRuleOption]:
        options: list[TuningRuleOption] = []
        for key, rule in get_tuning_rules().items():
            for name in rule.playstyles:
                options.append(TuningRuleOption(key, rule.name, name))
        return options

    def evaluate_candidate(
        self,
        equip: dict,
        rule_key: str,
        playstyle: str,
        *,
        with_legal_transmute: bool = True,
    ) -> TuningCandidateEval:
        config = {"playstyles": [playstyle]} if playstyle else None
        judge = get_tuning_judge(rule_key, config)
        equip_data = EquipmentData.from_dict(equip)
        result = (
            judge.judge_with_legal_transmute(equip_data)
            if with_legal_transmute
            else judge.judge(equip_data)
        )
        return TuningCandidateEval(
            rating=result.rating.value if result.rating is not None else None,
            skipped=bool(result.skipped),
            not_applicable=bool(result.not_applicable),
            reasons=tuple(result.reasons or ()),
        )

    def playstyle_affix_pool(self, playstyle: str) -> set[str]:
        pool: set[str] = set()
        for rule in get_tuning_rule_manager().get_rules().values():
            if playstyle in rule.playstyles:
                pool.update(rule.pool_set)
        return pool


def register_default_rating_provider() -> None:
    """将默认调律评级提供者注册到 yysls 扩展钩子。"""
    register_rating_provider(DefaultTuningRatingProvider())
