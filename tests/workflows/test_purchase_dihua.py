"""地华商店购买袅袅之音·绑的决策、批量跳过与按钮可用色判定。"""


import pytest

from lvjiang.workflows.builtins._registry import _FUNCTION_REGISTRY
from lvjiang.workflows.grammar import parse_file, parse_text
from tests._wf_paths import wf_path
from tests.workflows.conftest import make_engine

_WORKFLOW = wf_path("purchase_dihua")
_VISUAL_STATE = wf_path("visual_state")


@pytest.mark.parametrize(
    ("bought_month", "balance", "unit_price", "stock_left", "expected"),
    [
        # 额度上限 2，单价 12：12 够 1 个，24 才够 2 个
        (0, 11, 12, 2, 0),
        (0, 12, 12, 2, 1),
        (0, 23, 12, 2, 1),
        (0, 24, 12, 2, 2),
        (0, 1000, 12, 2, 2),
        # 本月已买 1 个：只剩 1 个额度
        (1, 1000, 12, 2, 1),
        (2, 1000, 12, 2, 0),
        # 游戏侧月库存不足时以库存为准
        (0, 1000, 12, 1, 1),
        (0, 1000, 12, 0, 0),
        # 余额或单价读不到：不猜数字，按额度上限买，成交交给购买后复查
        (0, -1, 12, 2, 2),
        (0, 100, -1, 2, 2),
    ],
)
def test_purchase_plan_respects_balance_and_quota(
    bought_month: int,
    balance: int,
    unit_price: int,
    stock_left: int,
    expected: int,
) -> None:
    program = parse_file(_WORKFLOW)
    engine = make_engine()
    engine._procs = dict(program.procs)

    result, _output = engine._run_proc(
        program.procs["dihua_purchase_plan"],
        [bought_month, balance, unit_price, stock_left],
    )

    assert result == expected


def test_purchase_targets_first_grid_cell_after_shop_check() -> None:
    """(1,1) 是天精商店和地华商店都有的位置，买之前必须先确认选中的是地华。"""
    source = _WORKFLOW.read_text(encoding="utf-8")

    assert "click [shop_detail].[dihua_items][1][1]" in source
    assert 'profile_inc("dihua_of_month"' in source
    # 切店确认（导航项高亮）必须出现在点击购买之前
    assert source.index("call $nav_ok = dihua_nav_selected()") < source.index(
        "click [shop_detail].[dihua_buy]")
    # 购买后必须走二次确认，再点空白区收掉奖励展示
    buy_at = source.index("click [shop_detail].[dihua_buy]")
    assert buy_at < source.index("click [general_control].[confirm]")
    assert source.index("click [general_control].[confirm]") < source.index(
        "click [general_control].[blank_area]")


@pytest.mark.parametrize(
    ("bought_month", "expected"),
    [
        (2, "skipped"),
        (1, "success"),
        (0, "success"),
        (None, "success"),
    ],
)
def test_batch_check_only_needs_monthly_quota(
    monkeypatch: pytest.MonkeyPatch,
    bought_month: int | None,
    expected: str,
) -> None:
    """批量跳过只看本月额度：余额不足只决定买几个，不构成不必登录的理由。"""
    program = parse_file(_WORKFLOW)
    engine = make_engine()
    engine._procs = dict(program.procs)
    engine._procs.update(
        parse_text("def declare_profiles($keys)\nreturn 0\nend\n").procs)
    values = {"dihua_of_month": bought_month}
    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_get", values.get)

    result, _output = engine._run_proc(
        program.procs["check_dihua_batch"], [{}])

    assert result["status"] == expected


@pytest.mark.parametrize(
    ("gold_ratio", "expected"),
    [
        (0.87, "available"),   # 天精商店标定样本：金色按钮
        (0.30, "available"),
        (0.20, "unknown"),
        (0.10, "disabled"),
        (0.00, "disabled"),    # 地华商店余额不足时整块变灰
    ],
)
def test_purchase_button_state_is_three_valued(
    monkeypatch: pytest.MonkeyPatch,
    gold_ratio: float,
    expected: str,
) -> None:
    """颜色阈值落在中间带时返回 unknown，交给调用方决定，不猜。"""
    program = parse_file(_VISUAL_STATE)
    engine = make_engine()
    engine._procs = dict(program.procs)
    monkeypatch.setitem(
        _FUNCTION_REGISTRY, "pixel_ratios",
        lambda ref, rules, step=1: {"gold": gold_ratio})

    result, _output = engine._run_proc(
        program.procs["detect_purchase_button_state"], ["region"])

    assert result == expected
