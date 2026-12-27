"""逐战购买保护礼盒优先、配额与实际成交记录，不操作真机。"""

from pathlib import Path

import pytest
from loguru import logger

from lvjiang.core.profile.repository import db_get_history, get_profile_db
from lvjiang.core.profile.service import profile_read
from lvjiang.workflows.builtins._registry import _FUNCTION_REGISTRY
from lvjiang.workflows.engine.signals import _ReturnSignal
from lvjiang.workflows.grammar import parse_file, parse_text
from lvjiang.workflows.grammar.ast_nodes import VarRef
from tests.workflows.test_automation_results import initialize, prepare
from tests.workflows.test_profile_registry import (
    _declare,
)
from tests.workflows.test_profile_registry import (
    isolated_profile_config as isolated_profile_config,
)


def test_bugan_claims_before_progress_and_rejects_regression(
    monkeypatch, isolated_profile_config,
):
    assert _declare(["bugan_of_week", "huaruizhi_of_week", "huaruizhi"]) == 0
    db = get_profile_db()
    db.upsert("tester", "quota", "bugan_of_week", 10000)
    db.upsert("tester", "quota", "huaruizhi_of_week", 1400)
    db.upsert("tester", "stock", "huaruizhi", 6000)
    engine, _ = prepare("purchase_bugan")
    engine.run_username = "tester"
    initialize(engine)

    helpers = Path(__file__).parents[2] / "config/system/workflows/subcall/game_profile.wf"
    engine._procs.update(parse_file(helpers).procs)
    engine._procs.update(parse_text(
        'def scan_and_cancel($action_name)\nreturn 0\nend\n').procs)
    raw = {
        "bugan_jindu": "13000/23000",
        "huaruizhi_jindu": "1432/4000",
        "huaruizhi_total": "持有6,032",
    }
    events = []
    errors = []
    monkeypatch.setattr(logger, "error", lambda message: errors.append(str(message)))
    monkeypatch.setattr(engine, "_exec_click", lambda node: events.append(node.target.entity))
    monkeypatch.setattr(engine, "_exec_wait", lambda node: None)

    def scan(node):
        field = engine._resolve(node.fields[0])
        events.append("scan:" + field)
        engine.variables[node.target.name] = (
            "purchase" if field == "purchase" else {field: raw[field]}
        )

    monkeypatch.setattr(engine, "_exec_scan", scan)
    code = parse_text('call $progress = claim_and_sync_bugan_progress()\n').body
    engine._exec_body(code)
    assert events == [
        "scan:purchase", "purchase", "blank_area", "bugan_view",
        "scan:bugan_jindu", "huaruizhi_view", "scan:huaruizhi_jindu",
        "scan:huaruizhi_total",
    ]
    assert engine.variables["progress"] == 13000
    assert profile_read("tester", "huaruizhi_of_week") == 1432
    assert profile_read("tester", "huaruizhi") == 6032
    assert db_get_history("tester", "stock", "huaruizhi")[0].source == "日常"
    assert not errors

    engine._exec_body(code)
    assert profile_read("tester", "huaruizhi") == 6032
    raw.update(bugan_jindu="9000/23000", huaruizhi_jindu="1400/4000")
    engine._exec_body(code)
    assert len(errors) == 2
    assert any("本周不肝进度" in message for message in errors)
    assert any("本周花蕊织进度" in message for message in errors)
    assert profile_read("tester", "bugan_of_week") == 13000
    assert profile_read("tester", "huaruizhi_of_week") == 1432
    assert profile_read("tester", "huaruizhi") == 6032
    assert len(db_get_history("tester", "stock", "huaruizhi")) == 1



def test_sync_huaruizhi_reconciles_stock_after_weekly_sync(
    monkeypatch, isolated_profile_config,
):
    """必须先写周进度触发正向同步，再以「日常消耗」校准未对齐的总持有。"""
    assert _declare(["bugan_of_week", "huaruizhi_of_week", "huaruizhi"]) == 0
    db = get_profile_db()
    db.upsert("tester", "quota", "huaruizhi_of_week", 1400)
    db.upsert("tester", "stock", "huaruizhi", 6000)
    engine, _ = prepare("purchase_bugan")
    engine.run_username = "tester"
    initialize(engine)

    helpers = Path(__file__).parents[2] / "config/system/workflows/subcall/game_profile.wf"
    engine._procs.update(parse_file(helpers).procs)
    raw = {
        "huaruizhi_jindu": "1432/4000",
        # 同时验证桌面端 OCR 把千分位逗号误识为小数点的容错清洗
        "huaruizhi_total": "持有5.832",
    }
    monkeypatch.setattr(engine, "_exec_click", lambda node: None)
    monkeypatch.setattr(engine, "_exec_wait", lambda node: None)

    def scan(node):
        field = engine._resolve(node.fields[0])
        engine.variables[node.target.name] = {field: raw[field]}

    monkeypatch.setattr(engine, "_exec_scan", scan)
    code = parse_text('call $week = sync_huaruizhi_from_bugan(-1, false)\n').body
    engine._exec_body(code)

    assert engine.variables["week"] == 1432
    assert profile_read("tester", "huaruizhi_of_week") == 1432
    assert profile_read("tester", "huaruizhi") == 5832
    history = db_get_history("tester", "stock", "huaruizhi")
    # history 按倒序返回：最新一条是「日常消耗」校准（-200），上一条是「日常」周进度同步（+32）
    assert [(h.source, h.delta_value, h.new_value) for h in history[:2]] == [
        ("日常消耗", -200.0, 5832.0),
        ("日常", 32.0, 6032.0),
    ]

class ZhuzhanShop:
    def __init__(self, monkeypatch, *, balance=4000, boxes=0, nn=0,
                 has_nn=True, confirms=True, unread_stock=False):
        self.engine, _ = prepare("purchase_bugan")
        initialize(self.engine)
        self.engine._procs.update(parse_text(
            "def close_item_prompts()\nreturn 0\nend\n").procs)
        self.profile = {
            "huaruizhi": balance,
            "zhuzhanbox_of_halfseason": boxes,
            "nn_of_halfseason": nn,
        }
        self.stock = {"惊喜礼盒": 5 - boxes, "袅袅之音": 2 - nn}
        self.limits = {"惊喜礼盒": 5, "袅袅之音": 2}
        self.prices = {"惊喜礼盒": 200, "袅袅之音": 3000}
        self.has_nn = has_nn
        self.confirms = confirms
        self.unread_stock = unread_stock
        self.selected = ""
        self.quantity = 1
        self.purchases = []
        self.writes = []
        self.buttons = []
        self.game_balance = balance
        monkeypatch.setattr(self.engine, "_exec_find", self.find)
        monkeypatch.setattr(self.engine, "_exec_click", self.click)
        monkeypatch.setattr(self.engine, "_exec_scan", self.scan)
        monkeypatch.setattr(self.engine, "_exec_wait", lambda node: None)
        monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_get", self.profile.get)
        monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_inc", self.increment)

    def find(self, node):
        query = self.engine._resolve(node.by.target)
        self.engine.variables[node.var_name] = (
            "" if query == "袅袅之音" and not self.has_nn else query
        )

    def click(self, node):
        if isinstance(node.target, VarRef):
            self.selected = self.engine._resolve(node.target)
            self.quantity = 1
            return
        key = node.target.entity
        self.buttons.append(key)
        if key == "supply_max":
            self.quantity = min(self.stock[self.selected],
                                self.game_balance // self.prices[self.selected])
        elif key == "supply_buy":
            self.purchases.append((self.selected, self.quantity))
            if self.confirms:
                self.stock[self.selected] -= self.quantity
                self.game_balance -= self.quantity * self.prices[self.selected]

    def scan(self, node):
        fields = [self.engine._resolve(field) for field in node.fields]
        values = {
            "supply_item_name": self.selected,
            "supply_stock": ("" if self.unread_stock and not self.purchases
                             else f"{self.stock[self.selected]}/{self.limits[self.selected]}"),
        }
        self.engine.variables[node.target.name] = {field: values[field] for field in fields}

    def increment(self, key, quantity, source):
        self.writes.append((key, quantity))
        self.profile[key] += quantity
        unit_price = 200 if key == "zhuzhanbox_of_halfseason" else 3000
        self.profile["huaruizhi"] -= quantity * unit_price
        return self.profile[key]

    def run(self):
        self.engine._exec_body(parse_text("call buy_zhuzhan()\n").body)
        return self


@pytest.mark.parametrize(
    ("balance", "boxes", "nn", "expected"),
    [(4000, 0, 0, [("惊喜礼盒", 5), ("袅袅之音", 1)]),
     (10000, 2, 1, [("惊喜礼盒", 3), ("袅袅之音", 1)])],
)
def test_boxes_first_then_affordable_remaining_nn(monkeypatch, balance, boxes, nn, expected):
    shop = ZhuzhanShop(monkeypatch, balance=balance, boxes=boxes, nn=nn).run()
    assert shop.purchases == expected
    assert shop.buttons == ["cat_4", "supply_max", "supply_buy", "supply_max", "supply_buy"]
    assert shop.profile["zhuzhanbox_of_halfseason"] == 5
    assert shop.profile["nn_of_halfseason"] == nn + expected[-1][1]
    assert shop.profile["huaruizhi"] == balance - sum(
        quantity * shop.prices[name] for name, quantity in expected
    )


def test_missing_nn_on_homepage_does_not_buy_other_sound(monkeypatch):
    shop = ZhuzhanShop(monkeypatch, balance=7000, has_nn=False).run()
    assert shop.purchases == [("惊喜礼盒", 5)]
    assert shop.writes == [("zhuzhanbox_of_halfseason", 5)]
    records = shop.engine.output["result"]["items"]["zhuzhan_nn"]["records"]
    assert records[-1]["status"] == "not_found"


def test_unconfirmed_purchase_does_not_write_or_spend_stale_balance(monkeypatch):
    shop = ZhuzhanShop(monkeypatch, balance=7000, confirms=False).run()
    assert shop.purchases == [("惊喜礼盒", 5)]
    assert shop.writes == []
    assert shop.profile["huaruizhi"] == 7000
    assert shop.profile["zhuzhanbox_of_halfseason"] == 0


def test_stock_ocr_before_purchase_does_not_block_max_purchase(monkeypatch):
    shop = ZhuzhanShop(monkeypatch, balance=1000, unread_stock=True).run()
    assert shop.purchases == [("惊喜礼盒", 5)]
    assert shop.writes == [("zhuzhanbox_of_halfseason", 5)]


def test_zhuzhan_soft_exit_after_boxes_skips_nn(monkeypatch):
    """逐战买完礼盒一批后收到软退出，跳过袅袅之音。"""
    soft_exit = False
    shop = ZhuzhanShop(monkeypatch, balance=4000, boxes=0, nn=0)
    monkeypatch.setattr(shop.engine, "_soft_stop_check", lambda: soft_exit)
    orig_increment = shop.increment

    def increment_and_exit(key, quantity, source):
        nonlocal soft_exit
        res = orig_increment(key, quantity, source)
        if key == "zhuzhanbox_of_halfseason":
            soft_exit = True
        return res

    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_inc", increment_and_exit)
    shop.run()

    assert shop.purchases == [("惊喜礼盒", 5)]
    assert shop.writes == [("zhuzhanbox_of_halfseason", 5)]


def test_purchase_bugan_soft_exit_after_first_batch_skips_remaining_and_returns_home(monkeypatch):
    engine, program = prepare("purchase_bugan", run_env="android")
    monkeypatch.setitem(_FUNCTION_REGISTRY, "env", lambda target: target == "android")
    engine.variables["buy_shengsheng"] = True
    soft_exit = False
    monkeypatch.setattr(engine, "_soft_stop_check", lambda: soft_exit)

    engine._procs.update(parse_text(
        "def declare_profiles($keys)\nreturn 1\nend\n"
        "def nav_main_to_menu()\nreturn 0\nend\n"
        "def claim_and_sync_bugan_progress()\nreturn 20000\nend\n"
        "def sync_current_tili($source)\nreturn 0\nend\n"
        "def close_item_prompts()\nreturn 0\nend\n"
        "def waiguan_profile_skip()\nreturn 0\nend\n"
    ).procs)

    calls = []
    clicks = []
    original_run = engine._run_proc

    def run_proc(proc, args):
        nonlocal soft_exit
        name = proc.name
        if name == "buy_panel":
            calls.append(("buy_panel", args[0]))
            soft_exit = True
            return 0, {}
        if name in {"buy_zhuzhan", "close_item_prompts", "waiguan_profile_skip"}:
            calls.append((name,))
            return 0, {}
        return original_run(proc, args)

    def scan(node):
        field = engine._resolve(node.fields[0]) if node.fields else ""
        if field in {"bugan", "liebiao", "purchase"}:
            engine.variables[node.target.name] = field
        else:
            calls.append(("scan", field))
            engine.variables[node.target.name] = ""

    monkeypatch.setattr(engine, "_run_proc", run_proc)
    monkeypatch.setattr(engine, "_exec_scan", scan)
    monkeypatch.setattr(engine, "_exec_click", lambda node: clicks.append(f"{node.target.scene}.{node.target.entity}"))
    monkeypatch.setattr(engine, "_exec_drag", lambda node: calls.append(("drag", str(node.scene))))
    monkeypatch.setattr(engine, "_exec_wait", lambda node: None)

    with pytest.raises(_ReturnSignal) as caught:
        engine._exec_body(program.body)
    assert caught.value.value == 0

    # 只执行了战斗养成第一批面板，跳过第二批、逐战、营生、赛季、外观
    assert ("buy_panel", "shangpin_1") in calls
    assert ("buy_panel", "shangpin_2") not in calls
    assert ("buy_zhuzhan",) not in calls
    assert ("waiguan_profile_skip",) not in calls
    assert not any(c[0] == "drag" for c in calls)
    # 仍关闭了弹窗并两次点击返回回到主页
    assert ("close_item_prompts",) in calls
    assert clicks[-2:] == ["bugan_detail.back", "game_menu_page.back"]
    assert engine.output["purchase_bugan"]["status"] == "skipped"
