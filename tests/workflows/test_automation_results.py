"""业务结果保留既有事实，不将点击、空 OCR 或写入拒绝伪装为成功。"""
from pathlib import Path

import pytest

from lvjiang.workflows.builtins._registry import _FUNCTION_REGISTRY
from lvjiang.workflows.engine.signals import _ReturnSignal
from lvjiang.workflows.grammar import EntityRef, PanelRef, VarRef, parse_text
from tests._wf_paths import wf_path
from tests.workflows.conftest import make_engine
from tests.workflows.test_redeem_code import RedeemGame

WORKFLOWS = Path(__file__).resolve().parents[2] / "config/system/workflows"
HELPERS = parse_text(
    (WORKFLOWS / "subcall/result_records.wf").read_text(encoding="utf-8")).procs


def prepare(name, **variables):
    program = parse_text(wf_path(name).read_text(encoding="utf-8"))
    engine = make_engine()
    engine.variables.update(variables)
    engine._procs = {**program.procs, **HELPERS}
    return engine, program


@pytest.fixture(autouse=True)
def _no_real_profile_declaration(monkeypatch):
    """拦掉真的写盘：profile_declare 会往 config/session/profile.yaml 建新 key。

    正文执行时 import 会重建 ``_procs``，用例里预置的 ``declare_profiles`` 替身
    会被覆盖，所以只能在内置函数这一层拦。声明本身由 test_profile_registry 覆盖。
    """
    models = {
        "niaoniao_of_week": "quota",
        "taohuazhi_of_week": "quota",
        "bugan_of_week": "quota",
        "changmingyu": "stock",
    }

    def declare(model, key, definition):
        return {"ok": True, "created": False, "key": key, "reason": "already_defined"}

    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_declare", declare)
    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_model", models.get)


def initialize(engine):
    engine._exec_body(parse_text('global $record_result\ncall $record_result = new_record_result()\ncollect $record_result as "result"\n').body)


def test_checkin_missing_reward_is_unknown_and_click_is_only_attempt(monkeypatch):
    engine, _ = prepare("daily_checkin")
    initialize(engine)
    rewards = iter(["", "reward"])
    clicks = []

    def find(node):
        engine.variables[node.var_name] = "activity" if node.var_name == "found" else next(rewards)

    monkeypatch.setattr(engine, "_exec_wait", lambda node: None)
    monkeypatch.setattr(engine, "_exec_find", find)
    monkeypatch.setattr(engine, "_exec_click", lambda node: clicks.append(node))
    engine._exec_body(parse_text('call claim_visible_activity("活动甲", "签到")\ncall claim_visible_activity("活动乙", "签到")\n').body)
    records = engine.output["result"]["items"]["activities"]["records"]
    assert [r["status"] for r in records] == ["no_reward_detected", "claim_attempted"]
    assert [r["data"]["activity_name"] for r in records] == ["活动甲", "活动乙"]
    assert len(clicks) == 4


def test_wallet_rejected_value_preserves_old_value_and_records_units(monkeypatch):
    engine, _ = prepare("scan_wallet")
    initialize(engine)
    writes = []
    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_get", lambda key: 10)
    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_set", lambda *args: writes.append(args))
    engine._exec_body(parse_text('call safe_set("tongbao", 30, 2, "通宝(万)", "日常获取")\ncall safe_set("baoqian", 11, 2, "宝钱(万)", "不肝商店")\n').body)
    items = engine.output["result"]["items"]
    assert items["tongbao"]["name"] == "通宝(万)"
    assert items["tongbao"]["records"][0] == {
        "status": "tolerance_rejected", "reason": "识别值超过允许差值，保留旧值",
        "data": {"old_value": 10, "observed_value": 30, "tolerance": 2},
    }
    assert items["baoqian"]["records"][0]["status"] == "write_attempted"
    assert writes == [("baoqian", 11, "不肝商店")]


def test_redeem_records_submit_and_cancel_without_claiming_redemption(monkeypatch):
    game = RedeemGame(monkeypatch, codes="EXAMPLE-A\nEXAMPLE-B", outcomes=("success", "used")).run()
    result = game.engine.output["redeem_code"]
    records = result["items"]["codes"]["records"]
    assert result["status"] == "processed"
    assert [r["status"] for r in records] == [
        "submit_attempted", "cancelled_fallback"]
    assert records[-1]["data"]["code"] == "EXAMPLE-B"


def test_redeem_user_stops_without_claiming_code_was_submitted(monkeypatch):
    game = RedeemGame(monkeypatch, platform="android", continue_redeem=False).run()
    result = game.engine.output["redeem_code"]
    assert result["status"] == "user_finished"
    assert result["items"] == {}


@pytest.mark.parametrize("name", ["purchase_bugan", "purchase_niaoniao", "purchase_xinfa", "scan_wallet"])
def test_profile_declaration_failure_still_collects_result_before_any_game_action(name):
    engine, program = prepare(name)
    engine._procs.update(parse_text('def declare_profiles($keys)\nreturn -1\nend\n').procs)
    with pytest.raises(_ReturnSignal) as returned:
        engine._exec_body(program.body)
    assert returned.value.value == -1
    assert engine.output[name]["status"] == "failed"
    engine._input.click.assert_not_called()


def test_preflight_does_not_require_or_initialize_result():
    engine, _ = prepare("purchase_xinfa")
    engine._exec_body(parse_text('call record_item("xinfa", "心法心得", "unknown", "", {})\ncall record_count("attempts", 1)\n').body)
    assert engine.output == {}


def test_xinfa_normal_finish_preserves_success_return_and_stock_observations(monkeypatch):
    engine, program = prepare("purchase_xinfa")
    engine._procs.update(parse_text('def declare_profiles($keys)\nreturn 1\nend\ndef nav_main_to_menu()\nreturn 0\nend\ndef sync_weekly_remaining($raw, $key, $fallback, $min_total, $max_total, $label, $source)\nreturn 20\nend\n').procs)
    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_get", lambda key: 0)
    monkeypatch.setattr(engine, "_exec_click", lambda node: None)
    monkeypatch.setattr(engine, "_exec_wait", lambda node: None)

    def scan(node):
        key = node.fields[0].value
        value = {"stock_of_week": "580/600"} if key == "stock_of_week" else ""
        if key in {"peiyang", "exchange"}:
            value = key
        engine.variables[node.target.name] = value

    monkeypatch.setattr(engine, "_exec_scan", scan)
    with pytest.raises(_ReturnSignal) as returned:
        engine._exec_body(program.body)
    assert returned.value.value == 0
    result = engine.output["purchase_xinfa"]
    assert result["status"] == "processed"
    assert result["values"]["xinfa_of_week"] == 20
    assert result["items"]["xinfa"]["records"][0]["status"] == "no_choice_detected"


def test_bugan_records_blocked_and_attempted_goods_under_stable_category(monkeypatch):
    engine, _ = prepare("purchase_bugan")
    initialize(engine)
    engine._exec_body(parse_text('global $record_category\n').body)
    monkeypatch.setitem(_FUNCTION_REGISTRY, "panel_rows", lambda *args: 1)
    monkeypatch.setitem(_FUNCTION_REGISTRY, "panel_cols", lambda *args: 2)
    monkeypatch.setattr(engine, "_exec_scan", lambda node: engine.variables.update({
        node.target.name: {"1": {"1": "宝钱 库存不足", "2": "宝钱 可购买"}}}))
    monkeypatch.setattr(engine, "_exec_click", lambda node: None)
    monkeypatch.setattr(engine, "_exec_wait", lambda node: None)
    engine._exec_body(parse_text('call $bought = buy_panel("shangpin_1", {"宝钱": true})\n').body)
    result = engine.output["result"]
    assert set(result["items"]) == {"combat"}
    assert [r["status"] for r in result["items"]["combat"]["records"]] == ["blocked", "purchase_attempted"]
    assert "values" not in result
    assert engine.variables["bought"] == 1


def test_niaoniao_profile_increment_does_not_confirm_purchase_quantity(monkeypatch):
    engine, program = prepare("purchase_niaoniao")
    engine._procs.update(parse_text('def declare_profiles($keys)\nreturn 1\nend\ndef nav_main_to_menu()\nreturn 0\nend\ndef is_in_main_page()\nreturn 1\nend\n').procs)
    increments = []
    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_get", lambda key: 1 if key == "niaoniao_of_week" else 200)
    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_inc", lambda *args: increments.append(args))
    monkeypatch.setattr(engine, "_exec_click", lambda node: None)
    monkeypatch.setattr(engine, "_exec_wait", lambda node: None)
    monkeypatch.setattr(engine, "_exec_find", lambda node: engine.variables.update({node.var_name: "bound_item"}))

    def scan(node):
        # 面板单格（精选礼包网格）：本用例不涉及免费领取，按未命中处理
        if node.fields is None:
            engine.variables[node.target.name] = ""
            return
        key = node.fields[0].value
        engine.variables[node.target.name] = {"item_name": "袅袅之音·绑"} if key == "item_name" else "shop"

    monkeypatch.setattr(engine, "_exec_scan", scan)
    engine._exec_body(program.body)
    result = engine.output["purchase_niaoniao"]
    assert result["status"] == "purchase_attempted"
    record = result["items"]["niaoniao"]["records"][0]
    assert record["data"]["planned_quantity"] == 1
    assert record["data"]["confirmed_quantity"] is None
    assert increments == [("niaoniao_of_week", 1, "百珍商店")]


def _click_label(node, engine) -> str:
    """把一次 click 的目标压成可比较的标签（场景.实体 / 面板索引 / 变量）。

    面板索引可能是变量（桃花枝两个候选位次），按当前变量值展开成具体格子。
    """
    target = node.target

    def resolve(value):
        if isinstance(value, VarRef):
            return engine.variables.get(value.name)
        return value

    if isinstance(target, EntityRef):
        return f"{target.scene}.{target.entity}"
    if isinstance(target, PanelRef):
        return f"{target.scene}.{target.panel}[{resolve(target.row)}][{resolve(target.col)}]"
    if isinstance(target, VarRef):
        return f"${target.name}"
    return type(target).__name__


def test_niaoniao_claims_jingxuan_free_gifts_before_switching_to_daoju(monkeypatch):
    """精选礼包网格的免费领取先看文字再点，且按「一袋周元通宝 → 桃花枝礼包」顺序。

    这段跑在切「道具」买袅袅之音之前。盲点这两处会在商店里买到付费礼包，
    所以要守住五件事：格子字样（免费领取角标 / 桃花枝礼包）没命中就一次都不点；
    命中后点击顺序固定为 点格子 → 点领取按钮（周元通宝领完还要点空白处关掉领奖展示）；
    桃花枝两个候选位次（(2,1) 与通宝已领走后左移到的 (1,2)）都要能命中；
    本周不肝进度没到 5000（连音礼包没解锁）时压根不碰桃花枝；
    「免费」字样不能当可领凭据——只有点击后按钮不再显示「免费」才算领到。
    """
    claim_sequence = [
        "shop_detail.gifts[1][1]",
        "shop_detail.lingqu",
        "general_control.blank_area",
        "shop_detail.gifts[2][1]",
        "shop_detail.mianfei",
    ]

    def run(
        cells: dict,
        mianfei_seq: tuple = ("mianfei",),
        bugan_week: int = 8000,
    ) -> tuple[list[str], list[tuple]]:
        """cells 的值可以是文本，也可以是「逐次扫描的文本列表」（模拟领前/领后画面）。

        bugan_week 是本周不肝进度：连音礼包按它解锁，低于 5000 时桃花枝不该被尝试。
        """
        engine, program = prepare("purchase_niaoniao")
        clicks: list[str] = []
        increments: list[tuple] = []
        mianfei_left = list(mianfei_seq)
        profile_values = {
            "niaoniao_of_week": 1,
            "bugan_of_week": bugan_week,
            "changmingyu": 200,
        }
        monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_get", lambda key: profile_values.get(key, 200))
        monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_inc", lambda *args: increments.append(args))
        monkeypatch.setattr(engine, "_exec_click", lambda node: clicks.append(_click_label(node, engine)))
        monkeypatch.setattr(engine, "_exec_wait", lambda node: None)
        monkeypatch.setattr(engine, "_exec_find", lambda node: engine.variables.update({node.var_name: "bound_item"}))

        def cell_text(row, col):
            value = cells.get((row, col), "")
            if isinstance(value, list):
                # 只变化一次：最后一次文本在后续扫描里保持
                return value.pop(0) if len(value) > 1 else (value[0] if value else "")
            return value

        def resolve(value):
            return engine.variables.get(value.name) if isinstance(value, VarRef) else value

        def scan(node):
            # 面板单格：按格子行列给送礼包网格的 OCR 文本（位次可能是变量）
            if node.fields is None:
                ref = node.scene
                engine.variables[node.target.name] = cell_text(
                    resolve(ref.row), resolve(ref.col))
                return
            key = node.fields[0].value
            if key == "item_name":
                engine.variables[node.target.name] = {"item_name": "袅袅之音·绑"}
            elif key == "mianfei":
                engine.variables[node.target.name] = mianfei_left.pop(0) if mianfei_left else ""
            elif node.by is not None:
                # by 扫描命中：返回命中的 region key 即视为命中
                engine.variables[node.target.name] = key
            else:
                engine.variables[node.target.name] = "shop"

        monkeypatch.setattr(engine, "_exec_scan", scan)
        engine._exec_body(program.body)
        return clicks, increments

    # 两只礼包都领到：桃花枝卡片领后变成「已领取」，右侧按钮也不再是「免费」
    claimable, increments = run(
        cells={
            (1, 1): "免费领取 一袋周元通宝 免费",
            (2, 1): ["连音礼包 桃花枝礼包 免费", "连音礼包 桃花枝礼包 已领取"],
        },
        mianfei_seq=("mianfei", ""),
    )
    start = claimable.index(claim_sequence[0])
    assert claimable[start:start + len(claim_sequence)] == claim_sequence
    assert "shop_detail.daoju" in claimable, "领完礼包后仍要切到「道具」买袅袅之音"
    assert ("taohuazhi_of_week", 1, "百珍商店") in increments

    # 通宝上一轮已领走、卡片消失后整排左移：桃花枝落到 (1,2)，(2,1) 是付费的绑版
    shifted, shifted_increments = run(
        cells={
            (1, 1): "销音券超值礼包 ¥6",
            (1, 2): ["连音礼包 桃花枝礼包 免费", "连音礼包 桃花枝礼包 已领取"],
            (2, 1): "连音礼包 袅袅之音·绑 ¥15",
        },
        mianfei_seq=("mianfei", ""),
    )
    assert "shop_detail.gifts[1][2]" in shifted
    assert "shop_detail.mianfei" in shifted
    assert "shop_detail.lingqu" not in shifted, "通宝不在 (1,1) 时不该去点免费领取"
    assert shifted.index("shop_detail.gifts[1][2]") < shifted.index("shop_detail.mianfei")
    assert ("taohuazhi_of_week", 1, "百珍商店") in shifted_increments

    # 点了「免费」但按钮还是「免费」（未解锁时点不动）：点过不算领到
    stuck, stuck_increments = run(
        cells={
            (1, 1): "销音券超值礼包 ¥6",
            (2, 1): "连音礼包 桃花枝礼包 免费",
        },
        mianfei_seq=("mianfei", "mianfei"),
    )
    assert "shop_detail.mianfei" in stuck, "仍然照常点一次「免费」"
    assert all(inc[0] != "taohuazhi_of_week" for inc in stuck_increments), (
        "按钮还写着「免费」就不许记 taohuazhi_of_week")

    # 卡片文字变了但按钮还在「免费」（比如切了别的详情）：同样不算领到
    half, half_increments = run(
        cells={
            (1, 1): "销音券超值礼包 ¥6",
            (2, 1): ["连音礼包 桃花枝礼包 免费", "连音礼包 桃花枝礼包 已领取"],
        },
        mianfei_seq=("mianfei", "mianfei"),
    )
    assert all(inc[0] != "taohuazhi_of_week" for inc in half_increments), (
        "判据只看按钮：按钮没变化就不记账")

    # 本周不肝进度没到 5000：连音礼包没解锁，桃花枝连点都不该点（通宝照领）
    locked, locked_increments = run(
        cells={
            (1, 1): "免费领取 一袋周元通宝 免费",
            (2, 1): "连音礼包 桃花枝礼包 免费",
        },
        bugan_week=4999,
    )
    assert "shop_detail.lingqu" in locked, "不肝进度不影响一袋周元通宝"
    assert "shop_detail.gifts[2][1]" not in locked, "未解锁时不该点桃花枝格子"
    assert "shop_detail.mianfei" not in locked, "未解锁时不该点连音礼包的「免费」"
    assert all(inc[0] != "taohuazhi_of_week" for inc in locked_increments)

    # 不肝进度读不到（未同步）：按未解锁处理，同样不碰桃花枝
    unknown, unknown_increments = run(
        cells={
            (1, 1): "销音券超值礼包 ¥6",
            (2, 1): "连音礼包 桃花枝礼包 免费",
        },
        bugan_week=None,
    )
    assert "shop_detail.gifts[2][1]" not in unknown
    assert "shop_detail.mianfei" not in unknown
    assert all(inc[0] != "taohuazhi_of_week" for inc in unknown_increments)

    skipped, skipped_increments = run({})
    assert "shop_detail.daoju" in skipped
    for label in claim_sequence:
        if label == "general_control.blank_area":
            continue  # 空白处别的流程也可能点，只要求领取链路整条不出现
        assert label not in skipped, f"格子文字没命中时不该点 {label}"
    assert "shop_detail.gifts[1][2]" not in skipped
    assert all(inc[0] != "taohuazhi_of_week" for inc in skipped_increments)
