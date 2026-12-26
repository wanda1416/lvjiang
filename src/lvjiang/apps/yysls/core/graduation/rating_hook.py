"""调律评级扩展钩子：由 yysls 提供接口，由调律插件（如 yysls_tuning）注册具体实现。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class TuningRuleOption:
    """单条可供候选筛选的「规则 + 玩法」选项。"""

    rule_key: str
    rule_name: str
    playstyle: str


@dataclass(frozen=True)
class TuningCandidateEval:
    """单条规则对单件装备的静态可达评级结果（解耦 evaluator 内部类型）。"""

    rating: str | None = None
    skipped: bool = False
    not_applicable: bool = False
    reasons: tuple[str, ...] = ()


class TuningRatingProvider(Protocol):
    """调律插件向备战/毕业评估系统注册的评级提供者协议。"""

    def list_options(self) -> list[TuningRuleOption]:
        """返回全部可用的「规则 + 玩法」选项。"""
        ...

    def evaluate_candidate(
        self,
        equip: dict,
        rule_key: str,
        playstyle: str,
        *,
        with_legal_transmute: bool = True,
    ) -> TuningCandidateEval:
        """评估单件装备在指定规则与玩法下的评级。"""
        ...

    def playstyle_affix_pool(self, playstyle: str) -> set[str]:
        """返回与指定玩法关联的调律规则词条池并集（用于配装计算器词条筛选）。"""
        ...


_PROVIDER: TuningRatingProvider | None = None


def register_rating_provider(provider: TuningRatingProvider) -> None:
    """注册调律评级提供者。"""
    global _PROVIDER
    _PROVIDER = provider


def unregister_rating_provider() -> None:
    """注销当前调律评级提供者。"""
    global _PROVIDER
    _PROVIDER = None


def get_rating_provider() -> TuningRatingProvider | None:
    """获取当前已注册的调律评级提供者；未安装/未加载调律插件时返回 None。"""
    return _PROVIDER
