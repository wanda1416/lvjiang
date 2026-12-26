"""yysls 调律扩展钩子测试（评级钩子 + 调律配置菜单钩子）。"""
from __future__ import annotations

import pytest

from lvjiang.apps.yysls.core.graduation.combo_rules import (
    CandidateRuleContext,
    TuningJunkRule,
    judge_tuning_candidate,
)
from lvjiang.apps.yysls.core.graduation.rating_hook import (
    TuningCandidateEval,
    TuningRuleOption,
    get_rating_provider,
    register_rating_provider,
    unregister_rating_provider,
)


class _FakeProvider:
    def list_options(self) -> list[TuningRuleOption]:
        return [TuningRuleOption("r1", "规则一", "双切")]

    def evaluate_candidate(
        self,
        equip: dict,
        rule_key: str,
        playstyle: str,
        *,
        with_legal_transmute: bool = True,
    ) -> TuningCandidateEval:
        if equip.get("junk"):
            return TuningCandidateEval(rating="垃圾")
        return TuningCandidateEval(rating="优秀", reasons=("命中测试规则",))

    def playstyle_affix_pool(self, playstyle: str) -> set[str]:
        return {"会心率", "最小外功攻击"} if playstyle == "双切" else set()


@pytest.fixture
def _clean_rating_hook():
    previous = get_rating_provider()
    unregister_rating_provider()
    try:
        yield
    finally:
        if previous is None:
            unregister_rating_provider()
        else:
            register_rating_provider(previous)


def test_rating_hook_unregistered_graceful_fallback(_clean_rating_hook) -> None:
    assert get_rating_provider() is None
    res = judge_tuning_candidate({"type": "环"}, "r1", "双切")
    assert res.not_applicable is True
    assert res.rating is None

    items = [{"id": 1, "junk": True}, {"id": 2}]
    kept = TuningJunkRule("r1", "双切").apply("ring", items, CandidateRuleContext("裂石·钧"))
    assert kept == items


def test_rating_hook_registered_filters_and_evaluates(_clean_rating_hook) -> None:
    register_rating_provider(_FakeProvider())
    provider = get_rating_provider()
    assert provider is not None
    assert provider.list_options() == [TuningRuleOption("r1", "规则一", "双切")]
    assert provider.playstyle_affix_pool("双切") == {"会心率", "最小外功攻击"}

    res = judge_tuning_candidate({"id": 2}, "r1", "双切")
    assert res.rating == "优秀"
    assert res.reasons == ("命中测试规则",)

    items = [{"id": 1, "junk": True}, {"id": 2}]
    kept = TuningJunkRule("r1", "双切").apply("ring", items, CandidateRuleContext("裂石·钧"))
    assert kept == [{"id": 2}]


def test_tuning_rules_menu_disabled_when_unregistered_and_enabled_on_register(qapp) -> None:
    from PyQt6.QtWidgets import QMainWindow

    from lvjiang.apps.yysls.ui import menus

    prev_opener = menus.get_tuning_rules_opener()
    menus.unregister_tuning_rules_opener()
    win = QMainWindow()
    try:
        menus.build_menu(win, win.menuBar())
        yysls_menu = win.menuBar().actions()[0].menu()
        assert yysls_menu is not None
        assert yysls_menu.toolTipsVisible() is True

        labels = [a.text() for a in yysls_menu.actions()]
        assert labels == ["游戏配置", "调律配置", "属性配置"]

        tuning_action = menus.ACTIONS["tuning_rules"]
        assert tuning_action.isEnabled() is False
        assert tuning_action.toolTip() == "请安装 燕云调律 插件"
        assert any(
            item.item_id == "tuning_rules" and item.default == "F6"
            for item in menus.SHORTCUT_ITEMS
        )

        called: list[object] = []
        menus.register_tuning_rules_opener(lambda host: called.append(host))
        assert tuning_action.isEnabled() is True
        assert tuning_action.toolTip() != "请安装 燕云调律 插件"

        tuning_action.trigger()
        assert called == [win]

        menus.unregister_tuning_rules_opener()
        assert tuning_action.isEnabled() is False
        assert tuning_action.toolTip() == "请安装 燕云调律 插件"
    finally:
        win.close()
        if prev_opener is None:
            menus.unregister_tuning_rules_opener()
        else:
            menus.register_tuning_rules_opener(prev_opener)
