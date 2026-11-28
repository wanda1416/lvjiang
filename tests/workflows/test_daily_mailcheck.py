"""每日邮件领奖：「只处理带红点的邮件」的行为回归。

守护两条线上会被静默绕过、日志却看不出来的规则：
1. 红点是唯一入口 —— 没有红点的邮件（历史邮件、已领完的、进入收件箱时默认
   选中的首封）一概不点开、不领奖；
2. 点开红点邮件后先核对右侧标题，只有命中输入参数、且确实识别到「领取奖励」
   按钮时才点击领取。

用真实 DSL 控制流 + 假收件箱驱动，不碰设备；`find_icons` / `find` / `scan`
在引擎边界打桩，脚本状态机本身是真跑的。
"""

from unittest.mock import MagicMock

import pytest

from lvjiang.core.config import load_user_config
from lvjiang.core.layout.manager import load_layout_by_key
from lvjiang.workflows.builtins import get_function
from lvjiang.workflows.engine import WorkflowEngine
from lvjiang.workflows.grammar import VarRef
from lvjiang.workflows.metadata import parse_metadata
from tests._wf_paths import wf_path

WORKFLOW_PATH = wf_path("daily_mailcheck")


class _Dot:
    """`find_icons` 产出的红点：测试里只带邮件下标，用来断言点开的是哪一封。"""

    def __init__(self, mail_index: int):
        self.mail_index = mail_index
        self.text = f"dot#{mail_index}"


class _ClaimButton:
    """`find` 产出的「领取奖励」按钮。"""

    text = "领取奖励"


class MailInbox:
    """假收件箱：左侧列表 + 右侧当前选中邮件的详情。

    ``mails`` 每项是 ``(标题, 是否有红点, 是否有领取按钮)``；进入收件箱时默认
    选中首封，与真机一致。
    """

    def __init__(self, monkeypatch, mails, *, inbox=True, selected=0):
        self.mails = [tuple(item) for item in mails]
        self.inbox = inbox
        self.selected = selected
        self.events: list[tuple[str, object]] = []
        config = load_user_config()
        self.engine = WorkflowEngine(
            capture=MagicMock(), ocr=MagicMock(), input_ctrl=MagicMock(),
            layout=load_layout_by_key("android"),
            input_sim=config.input_sim, delay_params=config.delay_params,
            run_env="android",
        )
        facade = self.engine._ensure_workflow()
        original_call_function = facade.call_function

        def call_function(name, args, engine=None):
            if name == "find_icons":
                return [_Dot(i) for i, (_, dot, _) in enumerate(self.mails) if dot]
            return original_call_function(name, args, engine=engine)

        monkeypatch.setattr(facade, "call_function", call_function)
        self.original_call_proc = self.engine._exec_call_proc
        monkeypatch.setattr(self.engine, "_exec_call_proc", self.call_proc)
        monkeypatch.setattr(self.engine, "_exec_click", self.click)
        monkeypatch.setattr(self.engine, "_exec_scan", self.scan)
        monkeypatch.setattr(self.engine, "_exec_find", self.find)
        monkeypatch.setattr(
            self.engine, "_exec_drag",
            lambda _node: self.events.append(("scroll", None)))
        monkeypatch.setattr(self.engine, "_exec_wait", lambda _node: None)
        monkeypatch.setattr(
            self.engine, "_exec_screenshot", lambda *a, **k: None)

    # ─── 引擎边界打桩 ────────────────────────────────────
    def call_proc(self, node):
        if node.name == "nav_main_to_menu":
            self.set_result(node, 0)
            return
        if node.name == "is_in_menu_page":
            self.set_result(node, 1)
            return
        if node.name == "close_item_prompts":
            self.events.append(("close_prompts", None))
            return
        self.original_call_proc(node)

    def set_result(self, node, value):
        if node.result_var is not None:
            self.engine.variables[node.result_var] = value

    def click(self, node):
        target = node.target
        if isinstance(target, VarRef):
            value = self.engine.variables.get(target.name)
            if isinstance(value, _ClaimButton):
                index = self.selected
                title, dot, _ = self.mails[index]
                self.mails[index] = (title, dot, False)
                self.events.append(("claim", index))
                return
            assert isinstance(value, _Dot), f"点到了非红点目标: {value!r}"
            title, _, claimable = self.mails[value.mail_index]
            # 选中即已读：红点在点开后消失
            self.mails[value.mail_index] = (title, False, claimable)
            self.selected = value.mail_index
            self.events.append(("open", value.mail_index))
            return
        self.events.append(("click", f"{target.scene}/{target.entity}"))

    def scan(self, node):
        key = node.fields[0].value
        if key == "inbox_title":
            self.engine.variables[node.target.name] = key if self.inbox else ""
            return
        if key == "mail_list":
            self.engine.variables[node.target.name] = {
                "mail_list": " ".join(title for title, _, _ in self.mails)}
            return
        if key == "mail_title":
            title = "" if self.selected is None else self.mails[self.selected][0]
            self.engine.variables[node.target.name] = {"mail_title": title}
            return
        raise AssertionError(f"未预期的 scan 区域: {key}")

    def find(self, node):
        assert node.by.target.value == "领取奖励"
        claimable = self.selected is not None and self.mails[self.selected][2]
        self.engine.variables[node.var_name] = _ClaimButton() if claimable else ""

    # ─── 运行与断言辅助 ──────────────────────────────────
    def run(self):
        self.engine.execute(str(WORKFLOW_PATH))
        return self

    def opened(self) -> list[int]:
        return [value for kind, value in self.events if kind == "open"]

    def claimed(self) -> list[int]:
        return [value for kind, value in self.events if kind == "claim"]

    @property
    def record(self) -> dict:
        return self.engine.output["daily_mailcheck"]


def test_only_red_dot_mails_are_opened_and_only_matched_titles_are_claimed(monkeypatch):
    game = MailInbox(monkeypatch, [
        ("开枝散叶·礼包", True, True),      # 红点 + 命中 + 有按钮 → 点开并领取
        ("系统问候", False, True),          # 无红点（默认选中）→ 既不点开也不领取
        ("百业联赛·奖励", True, True),      # 红点 + 命中 + 有按钮 → 点开并领取
        ("帮派闲聊", True, True),           # 红点 + 未命中 → 只点开核对，不领取
        ("版本维护补偿", True, False),      # 红点 + 命中但没按钮 → 点开，不领取
    ]).run()

    assert game.opened() == [0, 2, 3, 4], "只允许点开带红点的邮件"
    assert 1 not in game.opened(), "没有红点的邮件不得点开"
    assert game.claimed() == [0, 2], "只有红点 + 命中标题 + 识别到按钮才领取"
    assert game.record["counts"]["checked"] == 4
    assert game.record["counts"]["claimed"] == 2
    assert game.record["status"] == "processed"


def test_auto_selected_mail_without_red_dot_is_never_claimed(monkeypatch):
    """进入收件箱默认选中的首封可能还挂着「领取奖励」，没红点就不许领。"""
    game = MailInbox(monkeypatch, [
        ("开枝散叶·礼包", False, True),
    ]).run()

    assert game.opened() == []
    assert game.claimed() == []
    assert "checked" not in game.record.get("counts", {})
    assert game.record["status"] == "processed"


def test_skipped_mail_records_its_title(monkeypatch):
    """结果记录要留下邮件标题：白名单漏了字段，排查时只剩一条空记录。"""
    game = MailInbox(monkeypatch, [
        ("帮派闲聊", True, True),
    ]).run()

    records = game.record["items"]["mails"]["records"]
    assert [item["status"] for item in records] == ["skipped"]
    assert records[0]["data"] == {"mail_title": "帮派闲聊"}


def test_claim_records_matched_keyword(monkeypatch):
    game = MailInbox(monkeypatch, [
        ("百业联赛·奖励", True, True),
    ]).run()

    records = game.record["items"]["mails"]["records"]
    assert records[0]["status"] == "claim_attempted"
    assert records[0]["data"] == {
        "mail_title": "百业联赛·奖励", "matched_keyword": "百业联赛"}


def test_missing_inbox_title_stops_before_touching_mails(monkeypatch):
    game = MailInbox(monkeypatch, [("开枝散叶·礼包", True, True)], inbox=False).run()

    assert game.opened() == []
    assert game.claimed() == []
    assert game.record["status"] == "failed"


@pytest.mark.parametrize("titles", ["", "  \n\t\n "])
def test_blank_title_config_aborts_before_navigation(monkeypatch, titles):
    game = MailInbox(monkeypatch, [("开枝散叶·礼包", True, True)])
    game.engine.variables = {"target_titles": titles}
    game.run()

    assert game.events == []


def test_script_default_titles_match_parameter_default():
    """两个默认值必须等价：元数据那份是真实换行，脚本那份只能写 `\\n`。

    两者不一致时，UI/CLI/批量（注入参数）照常工作，而直接执行脚本文件、
    模拟器或引擎级调用会拿一个带反斜杠的整行关键字去匹配，永远领不到奖。
    """
    source = WORKFLOW_PATH.read_text(encoding="utf-8")
    parameter = next(
        item for item in parse_metadata(source)["parameters"]
        if item["name"] == "target_titles")
    script_line = next(
        line for line in source.splitlines()
        if line.startswith("default $target_titles"))
    literal = script_line.split("=", 1)[1].strip().strip('"')

    split_lines = get_function("split_lines")
    assert split_lines(parameter["default"]) == ["开枝散叶", "百业联赛", "版本维护"]
    assert split_lines(literal) == split_lines(parameter["default"])
    assert all("\\" not in keyword for keyword in split_lines(literal))
