"""DSL 解析器验证测试"""


import pytest
from lark.exceptions import LarkError, UnexpectedInput, VisitError

from lvjiang.workflows.grammar import (
    Click,
    CoordPoint,
    Drag,
    EntityRef,
    Eval,
    Find,
    FuncCall,
    If,
    Literal,
    Move,
    PanelRef,
    Place,
    Press,
    Recognize,
    ReplayInputTrace,
    Scan,
    Scroll,
    TupleLiteral,
    VarRef,
    Wait,
    WaitStable,
    parse_file,
    parse_text,
)
from lvjiang.workflows.grammar.ast_nodes import PressMode
from tests.case_matrix import case_matrix


def test_parse_file_tolerates_utf8_bom(tmp_path):
    """Windows 编辑器常带 BOM；不能在第 1 行第 1 列报 No terminal matches。"""
    path = tmp_path / "bom.wf"
    path.write_bytes("\ufeff#% runnable: true\nwait 1\n".encode("utf-8"))

    program = parse_file(path)

    assert len(program.body) == 1


# ─── click 指令测试 ─────────────────────────────────────────


def test_click_const_or_var():
    """测试 click 支持 const_or_var 统一语法"""
    print("\n=== 测试 click const_or_var ===")

    # click [scene].[region]
    program = parse_text("click [scene].[region]")
    n = program.body[0]
    assert isinstance(n, Click)
    assert isinstance(n.target, EntityRef)
    assert n.target.scene == "scene"
    assert n.target.entity == "region"
    print("  click [scene].[region]: OK")

    # click "scene"."region" — 字符串形式不再支持用于场景引用
    # 使用 [scene].[region] 形式
    program = parse_text("click [scene].[region]")
    n = program.body[0]
    assert isinstance(n, Click)
    assert isinstance(n.target, EntityRef)
    assert n.target.scene == "scene"
    assert n.target.entity == "region"
    print('  click [scene].[region] (原 "scene"."region" 测试): OK')

    # click $scene.$region
    program = parse_text("click $scene.$region")
    n = program.body[0]
    assert isinstance(n, Click)
    assert isinstance(n.target, EntityRef)
    assert isinstance(n.target.scene, VarRef)
    assert n.target.scene.name == "scene"
    assert isinstance(n.target.entity, VarRef)
    assert n.target.entity.name == "region"
    print("  click $scene.$region: OK")

    # click [scene].$var
    program = parse_text("click [scene].$var")
    n = program.body[0]
    assert isinstance(n, Click)
    assert isinstance(n.target, EntityRef)
    assert n.target.scene == "scene"
    assert isinstance(n.target.entity, VarRef)
    assert n.target.entity.name == "var"
    print("  click [scene].$var: OK")


# ─── click 鼠标键测试 ───────────────────────────────────────


def test_click_button_aliases_normalize_to_x1_x2():
    """back/forward 是 x1/x2 的别名，解析后规范化为 x1/x2（与轨迹格式的键名统一）"""
    assert parse_text("click [scene].[region] back").body[0].button == "x1"
    assert parse_text("click [scene].[region] forward").body[0].button == "x2"


def test_click_button_combined_with_wait_clause():
    """鼠标键 + wait_clause 同时出现时都要生效"""
    program = parse_text("click [scene].[region] right after wait @step_interval")
    assert len(program.body) == 2
    click_node = program.body[0]
    assert isinstance(click_node, Click)
    assert click_node.button == "right"
    assert click_node.suppress_defaults is True
    assert isinstance(program.body[1], Wait)


# ─── drag 指令测试 ──────────────────────────────────────────


# ─── wait 指令测试 ──────────────────────────────────────────

def test_wait():
    """测试 wait 支持多种延迟形式"""
    print("\n=== 测试 wait ===")

    # wait 固定秒数
    program = parse_text("wait 1.5")
    n = program.body[0]
    assert isinstance(n, Wait)
    assert isinstance(n.delay, Literal)
    assert n.delay.value == 1.5
    print("  wait 1.5: OK")

    # wait 命名延迟
    program = parse_text("wait @page_refresh")
    n = program.body[0]
    assert isinstance(n, Wait)
    assert isinstance(n.delay, Literal)
    assert n.delay.value == "page_refresh"
    print("  wait @page_refresh: OK")

    # wait $var
    program = parse_text("wait $interval")
    n = program.body[0]
    assert isinstance(n, Wait)
    assert isinstance(n.delay, VarRef)
    assert n.delay.name == "interval"
    print("  wait $interval: OK")

    # wait (min, max) → TupleLiteral
    program = parse_text("wait (1, 2)")
    n = program.body[0]
    assert isinstance(n, Wait)
    assert isinstance(n.delay, TupleLiteral)
    assert len(n.delay.elements) == 2
    assert n.delay.elements[0].value == 1.0
    assert n.delay.elements[1].value == 2.0
    print("  wait (1, 2): OK")


def test_bare_named_delay_is_syntax_error():
    """裸标识符（无 @ 前缀）应为语法错误"""
    with pytest.raises(UnexpectedInput) as error:
        parse_text("wait step_interval")
    assert (error.value.line, error.value.column) == (1, 6)


def test_bare_delay_in_clause_is_syntax_error():
    """click ... after wait step_interval（无 @）也应为语法错误"""
    with pytest.raises(UnexpectedInput) as error:
        parse_text("click [s].[r] after wait step_interval")
    assert (error.value.line, error.value.column) == (1, 26)


# ─── 泛化元组混合引用测试 ─────────────────────────────────


# ─── wait stable 指令测试（参数化） ────────────────────────────


# ─── click/drag wait 语法糖测试 ─────────────────────────────


def test_click_around_wait():
    """click ... around wait -> [Wait, Click, Wait]"""
    program = parse_text("click [scene].[region] around wait (0.3, 0.8)")
    assert len(program.body) == 3
    assert isinstance(program.body[0], Wait)
    assert isinstance(program.body[1], Click)
    assert isinstance(program.body[2], Wait)
    # 同一参数：前后 Wait 的 delay 相同
    assert program.body[0].delay == program.body[2].delay
    assert isinstance(program.body[0].delay, TupleLiteral)
    assert program.body[0].delay.elements[0].value == 0.3
    assert program.body[0].delay.elements[1].value == 0.8
    # 显式 wait_clause 应抑制默认延迟
    assert program.body[1].suppress_defaults is True


def test_click_around_wait_stable():
    """click ... around wait stable -> [WaitStable, Click, WaitStable]"""
    program = parse_text("click [scene].[region] around wait stable 5 threshold 0.03")
    assert len(program.body) == 3
    assert isinstance(program.body[0], WaitStable)
    assert isinstance(program.body[1], Click)
    assert isinstance(program.body[2], WaitStable)
    # 同一参数：前后 WaitStable 相同
    assert program.body[0] == program.body[2]
    assert program.body[0].threshold == 0.03


# ─── move 指令 ──────────────────────────────────────────────


def test_move_explicit_start_expands_to_place():
    program = parse_text(
        "move (0.1, 0.2) to (0.8, 0.7) duration 0.4")
    assert len(program.body) == 2
    place, move = program.body
    assert isinstance(place, Place)
    assert place.target == CoordPoint(0.1, 0.2)
    assert isinstance(move, Move)
    assert move.mode == "to"
    assert move.target == CoordPoint(0.8, 0.7)
    assert move.duration == Literal(0.4)


def test_move_by_canvas_ratio():
    program = parse_text("move by (-0.25, 0.1) duration $turn_time")
    node = program.body[0]
    assert isinstance(node, Move)
    assert node.mode == "by"
    assert node.target == CoordPoint(-0.25, 0.1)
    assert node.duration == VarRef("turn_time")


def test_move_by_explicit_start_and_around_wait():
    program = parse_text(
        "move (0.5, 0.5) by (0.2, -0.1) duration 0.3 around wait 0.2")
    assert [type(node) for node in program.body] == [Wait, Place, Move, Wait]
    assert program.body[1].target == CoordPoint(0.5, 0.5)
    assert program.body[2].target == CoordPoint(0.2, -0.1)


def test_legacy_move_syntax_is_rejected():
    with pytest.raises(LarkError):
        parse_text("move (0.5, 0.3)")


@case_matrix(
    "source",
    [
        "click (-0.1, 0.5)",
        "place (0.5, 1.1)",
        "move to (1.01, 0.5)",
        "move (0.5, -0.1) by (0.2, 0)",
        "drag (0.1, 0.1) to (1.2, 0.2) duration 0.1",
    ],
)
def test_absolute_coordinates_must_stay_in_unit_range(source):
    with pytest.raises(VisitError, match="超出"):
        parse_text(source)


@case_matrix(
    "source",
    [
        "move by (-1.01, 0)",
        "move by (0, 1.01)",
    ],
)
def test_relative_move_components_must_stay_in_signed_unit_range(source):
    with pytest.raises(VisitError, match=r"\[-1,1\]"):
        parse_text(source)


# ─── scroll 解析测试 ─────────────────────────────────────────────


def test_direction_words_keep_instruction_specific_meaning():
    """共享方向词不能让滚动、拖拽与按键状态互相抢 token。"""
    program = parse_text(
        'scroll [s].[r] up 2\n'
        'drag [s].[panel] left 0.5\n'
        'press "W" down\n'
    )
    scroll, drag, press = program.body
    assert isinstance(scroll, Scroll)
    assert (scroll.direction, scroll.amount, scroll.line_no) == ("up", 2, 1)
    assert isinstance(drag, Drag)
    assert (drag.direction, drag.distance, drag.line_no) == ("left", 0.5, 2)
    assert isinstance(press, Press)
    assert (press.mode, press.line_no) == (PressMode.DOWN, 3)
    with pytest.raises(UnexpectedInput) as error:
        parse_text("scroll [s].[r] left")
    assert (error.value.line, error.value.column) == (1, 16)


# ─── scroll interval 测试 ─────────────────────────────


def test_scroll_interval_with_wait_clause():
    """interval 与后缀 wait 子句共存，互不干扰"""
    program = parse_text(
        "scroll [scene].[region] down 2 interval 0.05 after wait 0.5")
    assert len(program.body) == 2
    assert isinstance(program.body[0], Scroll)
    assert program.body[0].amount == 2
    assert program.body[0].interval == 0.05
    assert isinstance(program.body[1], Wait)
    assert program.body[1].delay.value == 0.5


# ─── scroll wait_clause 测试 ────────────────────────────────────


# ─── before/after 组合语法测试 ────────────────────────────────


def test_if_guard_desugars_to_block_if():
    """`if <条件> -> <语句>` 与块式 if 是同一个 If 节点，只是行内写法。"""
    guard = parse_text('if not $ready -> return 0\n').body[0]

    assert isinstance(guard, If)
    assert len(guard.then_body) == 1
    assert type(guard.then_body[0]).__name__ == "Return"
    assert guard.else_body == []
    assert guard.line_no == 1


def test_if_guard_and_block_if_yield_the_same_condition():
    """两种写法必须共用条件表达式与 AST 形态，静态剪枝才能只走一条路径。"""
    inline = parse_text('if env("desktop") -> press "F" after wait 0.3\n').body[0]
    block = parse_text('if env("desktop")\n    press "F" after wait 0.3\nend\n').body[0]

    for expected_line, node in ((1, inline), (1, block)):
        assert isinstance(node, If)
        assert isinstance(node.condition, FuncCall)
        assert node.condition.func_name == "env"
        assert node.condition.func_args == [Literal("desktop")]
        assert [type(n).__name__ for n in node.then_body] == ["Press", "Wait"]
        assert node.else_body == []
        assert node.line_no == expected_line


@case_matrix("code", [
    'if $ready -> for $i in range(1, 3)\nend\n',
    'if $ready -> if $other\n',
    'if $ready ->\n',
])
def test_if_guard_rejects_block_or_empty_forms(code):
    """`->` 只跟一条非块语句：块语句或空动作一律在解析期拒绝。"""
    with pytest.raises(LarkError):
        parse_text(code)


# ─── press wait_clause 测试 ────────────────────────────────────


def test_press_hold_direct_range():
    program = parse_text('press "E" hold (0.058, 0.063)')

    node = program.body[0]
    assert isinstance(node, Press)
    assert node.mode == PressMode.HOLD
    assert isinstance(node.duration, TupleLiteral)
    assert [item.value for item in node.duration.elements] == [0.058, 0.063]


def test_click_hold_fixed_range_and_variable():
    fixed = parse_text("click [general_combat].[xuli] hold 1.4").body[0]
    ranged = parse_text(
        "click [general_combat].[xuli] hold (1.35, 1.45)").body[0]
    variable = parse_text(
        "click [general_combat].[xuli] right hold $hold_time").body[0]

    assert isinstance(fixed, Click)
    assert fixed.hold == 1.4
    assert isinstance(ranged.hold, TupleLiteral)
    assert [item.value for item in ranged.hold.elements] == [1.35, 1.45]
    assert variable.button == "right"
    assert isinstance(variable.hold, VarRef)
    assert variable.hold.name == "hold_time"


def test_press_hold_tuple_variable():
    program = parse_text(
        '$hold_range = (0.058, 0.063)\n'
        'press "E" hold $hold_range\n'
    )

    node = program.body[1]
    assert isinstance(node, Press)
    assert node.mode == PressMode.HOLD
    assert isinstance(node.duration, VarRef)
    assert node.duration.name == "hold_range"


def test_press_inline_combo():
    program = parse_text('press "SHIFT" + "`"\n')
    assert program.body[0].key == "SHIFT"
    assert program.body[0].keys == ("SHIFT", "`")


# ─── scan/recognize 测试 ────────────────────────────────────


def test_recognize_rich():
    """测试 recognize as rich 语法"""
    print("\n=== 测试 recognize as rich ===")

    # region 模式 + rich
    program = parse_text("recognize [material_grid].[f1, f2] as rich $mats")
    n = program.body[0]
    assert isinstance(n, Recognize)
    assert n.rich is True
    assert isinstance(n.target, VarRef)
    assert n.target.name == "mats"
    print("  recognize [s].[f1,f2] as rich $var: OK")

    # 普通模式：rich=False
    program = parse_text("recognize [material_grid] as $mats")
    n = program.body[0]
    assert isinstance(n, Recognize)
    assert n.rich is False
    print("  recognize [s] as $var (plain): OK")

    # panel cell 模式 + rich
    program = parse_text("recognize [s].[panel][1][2] as rich $cell")
    n = program.body[0]
    assert isinstance(n, Recognize)
    assert n.rich is True
    assert isinstance(n.scene, PanelRef)
    assert n.target.name == "cell"
    print("  recognize [s].[panel][1][2] as rich $var: OK")

    # panel cell 模式无 rich
    program = parse_text("recognize [s].[panel][1][2] as $cell")
    n = program.body[0]
    assert isinstance(n, Recognize)
    assert n.rich is False
    print("  recognize [s].[panel][1][2] as $var (plain): OK")

    # rich + on group + where 子句
    program = parse_text('recognize [s] as rich $m on group "grp" where confidence >= 0.8')
    n = program.body[0]
    assert isinstance(n, Recognize)
    assert n.rich is True
    assert n.group is not None
    assert n.where is not None
    print("  recognize [s] as rich $var on group ... where ...: OK")


@pytest.mark.parametrize("source", [
    'recognize [s].[f1] as rich $m by equals "text"',
    'recognize [s].[p][1][2] as rich $m by equals "text"',
    'recognize [parent].[card].[icon] as rich $m by equals "text"',
])
def test_recognize_rich_and_by_are_mutually_exclusive(source):
    """Region、Panel 和子场景均应在解析阶段拒绝 rich + by。"""
    with pytest.raises(VisitError) as exc_info:
        parse_text(source)

    message = str(exc_info.value.orig_exc)
    assert "不能同时使用 'as rich' 和 'by'" in message
    assert "完整识别信息" in message
    assert "命中位置" in message
    assert "第 1 行" in message


def test_scan_and_find_with_cleaning_group():
    scan = parse_text(
        'scan [s].[f1, f2] as $raw where confidence >= 0.5 using "equip"'
    ).body[0]
    assert isinstance(scan, Scan)
    assert scan.cleaning_group == "equip"

    found = parse_text(
        'find [s].[f1] as $hit by contains "会心率" using "equip"'
    ).body[0]
    assert isinstance(found, Find)
    assert found.cleaning_group == "equip"

    # 无 with 时 with_func 为 None
    program = parse_text("recognize [s].[f1] as rich $mats")
    n = program.body[0]
    assert n.with_func is None

    # panel cell + rich + with
    program = parse_text("recognize [s].[p][1][2] as rich $cell with demo_rich_parse")
    n = program.body[0]
    assert isinstance(n, Recognize)
    assert n.rich is True
    assert isinstance(n.scene, PanelRef)
    assert n.with_func is not None
    assert isinstance(n.with_func, Literal)
    assert n.with_func.value == "demo_rich_parse"

    # rich + with + group + where 全组合（with 在末尾）
    program = parse_text(
        'recognize [s].[f1] as rich $m on group "g" where confidence >= 0.5 with my_func'
    )
    n = program.body[0]
    assert n.rich is True
    assert n.with_func is not None
    assert n.with_func.value == "my_func"
    assert n.group is not None
    assert n.where is not None

    # panel + rich + with — 改用 [sc].[pn] 形式
    program = parse_text('recognize [sc].[pn][1][2] as rich $cell with demo_rich_parse')
    n = program.body[0]
    assert isinstance(n, Recognize)
    assert isinstance(n.scene, PanelRef)
    assert n.scene.scene == "sc"
    assert n.scene.panel == "pn"
    assert n.rich is True
    assert n.with_func is not None
    assert n.with_func.value == "demo_rich_parse"


# ─── collect 测试 ───────────────────────────────────────────


# ─── log 测试 ───────────────────────────────────────────────


# ─── eval 测试 ──────────────────────────────────────────────


# ─── for 循环测试 ───────────────────────────────────────────


# ─── 条件表达式测试 ─────────────────────────────────────────


# ─── import / def / call proc 测试 ─────────────────────────────────


# ─── 完整工作流测试 ─────────────────────────────────────────


# ─── 隐式 eval 测试 ─────────────────────────────────────────


# ─── scan/recognize list 变量测试 ───────────────────────────


# ─── scan/recognize by 子句测试 ───────────────────────────


# ─── 换行续行测试 ─────────────────────────────────────────

def test_explicit_line_continuation():
    """测试显式续行：行尾反斜杠"""
    print("\n=== 测试显式续行 ===")
    # 行尾 \\ 续行
    program = parse_text('scan [scene].\\\n[f1, f2] as $result')
    n = program.body[0]
    assert isinstance(n, Scan)
    print("  scan [scene].\\\\\\n[f1, f2]: OK")

    # 多行续行
    program = parse_text('$list = [\\\n"a",\\\n"b",\\\n"c"\\\n]')
    n = program.body[0]
    assert isinstance(n, Eval)
    print("  eval $list = [\\\\\\n...\\\\\\n]: OK")


def test_implicit_line_continuation_brackets():
    """测试隐式续行：[] 内换行"""
    print("\n=== 测试隐式续行 [] ===")
    text = """\
scan [scene].[
f1,
f2,
f3
] as $result
"""
    program = parse_text(text)
    n = program.body[0]
    assert isinstance(n, Scan)
    assert n.fields is not None
    assert len(n.fields) == 3
    print("  scan [scene].[\\nf1,\\nf2\\n] as $result: OK")


def test_implicit_line_continuation_parens():
    """测试隐式续行：() 内换行"""
    print("\n=== 测试隐式续行 () ===")
    text = """\
$result = func(
"arg1",
"arg2"
)
"""
    program = parse_text(text)
    n = program.body[0]
    assert isinstance(n, Eval)
    assert n.func_name == "func"
    assert len(n.func_args) == 2
    print("  eval $result = func(\\n...\\n): OK")


def test_implicit_line_continuation_braces():
    """测试隐式续行：{} 内换行"""
    print("\n=== 测试隐式续行 {} ===")
    text = """\
$dict = {
}
"""
    program = parse_text(text)
    n = program.body[0]
    assert isinstance(n, Eval)
    assert n.func_name == "__dict__"
    print("  eval $dict = {\\n}: OK")


def test_no_continuation_outside_brackets():
    """测试括号外换行仍为语句终结"""
    print("\n=== 测试括号外换行 ===")
    text = """\
scan [scene].[f1] as $r1
scan [scene].[f2] as $r2
"""
    program = parse_text(text)
    assert len(program.body) == 2
    print("  括号外换行 = 语句终结: OK")


def test_crlf_line_continuation():
    """测试 CRLF 换行符的显式续行"""
    print("\n=== 测试 CRLF 续行 ===")
    # CRLF 续行：\\\r\n
    program = parse_text('scan [scene].\\\r\n[f1, f2] as $result')
    n = program.body[0]
    assert isinstance(n, Scan)
    print("  scan [scene].\\\\\\r\\n[f1, f2]: OK")

    # 多行 CRLF 续行
    program = parse_text('$list = [\\\r\n"a",\\\r\n"b"\\\r\n]')
    n = program.body[0]
    assert isinstance(n, Eval)
    print("  eval $list = [\\\\\\r\\n...\\\\\\r\\n]: OK")


# ─── 主入口 ─────────────────────────────────────────────────

def test_replay_input_trace():
    program = parse_text('replay input_trace "lvtrace/abc.lvtrace"')
    node = program.body[0]
    assert isinstance(node, ReplayInputTrace)
    assert node.path == "lvtrace/abc.lvtrace"


def test_crlf_document_parses_like_lf():
    """CRLF 文档必须与 LF 等价：编辑器 LSP 送的是文档原文，不经通用换行。

    括号内的换行会被预处理成空格，但那段只处理 \n；漏掉的 \r 会落到词法层，
    表现为「引擎读文件能跑、插件报语法错」。
    """
    lf = 'call f([\n    "a",\n    "b"\n])\n'
    crlf = lf.replace("\n", "\r\n")

    from_lf = parse_text(lf)
    from_crlf = parse_text(crlf)
    assert len(from_crlf.body) == len(from_lf.body)
    assert type(from_crlf.body[0]) is type(from_lf.body[0])


# ─── 注释与续行的相互作用 ───────────────────────────────────

def test_trailing_inline_comment_keeps_statement_boundary():
    """行尾注释不能吞掉语句终结的换行。

    COMMENT 曾写成 ``/#[^\\n]*\\n?/``：`log "a"  # 说明` 会把换行一并吃掉，
    下一行被拼进当前语句、直接报语法错误；末行带注释时连补 `\\n` 也救不回来。
    """
    program = parse_text('log "a"  # 点击确认\nlog "b"\n')
    assert len(program.body) == 2


def test_last_line_inline_comment_without_newline():
    program = parse_text('log "a"\nlog "b"  # 说明')
    assert len(program.body) == 2


def test_comment_brackets_do_not_swallow_following_lines():
    """注释里的半个括号不能影响续行状态机的括号深度。

    预处理与词法层是两套状态机：注释内的 `(` 曾被计入 depth，后续换行全被
    折叠成空格，整份脚本静默解析成 0 条语句——不报错，只是什么都不做。
    """
    program = parse_text('# (待补充说明\nlog "a"\nlog "b"\n')
    assert len(program.body) == 2


def test_comment_quote_does_not_open_string_state():
    program = parse_text('# 他说 "你好\nlog "a"\nlog "b"\n')
    assert len(program.body) == 2


def test_comment_inside_bracket_continuation_keeps_content():
    """括号续行里的行尾注释不能把续行内容一起吃掉。

    括号内的换行会被替换成空格，注释若留在文本里就会一路吃到逻辑行末尾，
    `[\\n 1, # 说明\\n 2\\n]` 会丢掉 `2 ]`。注释必须在预处理阶段整段丢弃。
    """
    program = parse_text(
        '$x = [\n    1,  # 第一项 (\n    2\n]\nlog "z"\n')
    assert len(program.body) == 2
    assert [a.value for a in program.body[0].func_args] == [1, 2]


def test_drag_distance_accepts_variable():
    """drag 距离复用 var_ref：ASCII 与中文变量名都必须能解析。

    过去 DRAG_DIST 自带一份 ASCII 变量正则并优先匹配，`up $次数` 在 drag
    里报语法错误、而 `wait $次数` 正常——同一份「变量名长什么样」有两份定义。
    """
    for name in ("$n", "$次数"):
        node = parse_text(f"drag [main].[panel][1][1] up {name}\n").body[0]
        assert isinstance(node, Drag)
        assert node.direction == "up"
        assert node.distance.name == name[1:]


def test_drag_distance_still_accepts_numbers():
    node = parse_text("drag [main].[panel][1][1] down 0.5\n").body[0]
    assert node.distance == 0.5
    node = parse_text("drag [main].[panel][1][1] up\n").body[0]
    assert node.distance == 1.0


def test_drag_distance_rejects_negative():
    """负距离在旧词法里是语法错误，放开会悄悄改变既有写法的含义。"""
    with pytest.raises(VisitError):
        parse_text("drag [main].[panel][1][1] up -1\n")


def test_for_loop_variable_must_start_with_dollar():
    """循环变量统一走 $var；`for name in` 这种裸名字写法仍被拒绝。"""
    with pytest.raises(LarkError):
        parse_text("for i in [1...3]\nend\n")


@case_matrix("code", [
    'if $a equals "x"\nend\n',
    "$x = $a.$b\n",
    '$x = $a."b"\n',
    "$x = $a.[b]\n",
    "$x = $a.[1]\n",
    "drag (0.1, 0.2) to (0.3, 0.4) duration [0.5, 0.7]\n",
    "wait [step]\n",
    "IF $a\nEND\n",
    "SCAN [a].[b] AS $x\n",
    "recognize [s] as RICH $m\n",
    'scan [s].[a] as $r with "equip"\n',
])
def test_removed_legacy_syntax_is_rejected(code):
    """多余/不合理的旧写法保持删除；只有 env: 守卫恢复兼容。"""
    with pytest.raises(LarkError):
        parse_text(code)


def test_timeline_if_guard_rejects_non_env_function():
    with pytest.raises(VisitError, match='if env'):
        parse_text('timeline\n    @0.0 if foo("desktop") -> press "S"\nend\n')


def test_env_guard_desugars_to_if_with_constant_string():
    """env:"x" -> 旧写法仍是 if env("x") -> 的语法糖。"""
    guard = parse_text('env:"desktop" -> press "F" after wait 0.3\n').body[0]
    assert isinstance(guard, If)
    assert isinstance(guard.condition, FuncCall)
    assert guard.condition.func_name == "env"
    assert guard.condition.func_args == [Literal("desktop")]
    assert [type(node).__name__ for node in guard.then_body] == ["Press", "Wait"]


def test_timeline_env_guard_legacy_sets_entry_env():
    timeline = parse_text(
        'timeline\n    @0.0 env:"desktop" -> press "S" hold 1\nend\n').body[0]
    assert timeline.entries[0].env == "desktop"


def test_eval_prefix_is_accepted_as_noop():
    """旧脚本的 eval 前缀保留兼容，与不带前缀的写法产出同一 AST。"""
    legacy = parse_text(
        'eval $x = 1\n'
        'eval $d.k = 2\n'
        'eval append($l, 1)\n'
    )
    modern = parse_text(
        '$x = 1\n'
        '$d.k = 2\n'
        'append($l, 1)\n'
    )
    assert legacy.body == modern.body


def test_string_escape_sequences_decode():
    """支持 \\n / \\t / \\" / \\\\；未列出的转义（如正则 \\d）原样保留。"""
    program = parse_text(
        'log "a\\nb"\n'
        'log "a\\tb"\n'
        'log "a\\"b"\n'
        'log "\\\\d+"\n'
        'log "\\d+"\n'
    )
    assert [node.message.value for node in program.body] == [
        "a\nb", "a\tb", 'a"b', "\\d+", "\\d+",
    ]


def test_path_strings_do_not_decode_escapes():
    """import / replay 的路径字符串保持原文，避免 Windows 路径被吃掉。"""
    assert parse_text('import "a\\nb.wf"\n').imports[0].path == "a\\nb.wf"
    assert parse_text('replay input_trace "a\\nb.lvtrace"\n').body[0].path == "a\\nb.lvtrace"


def test_new_1_0_converged_syntax_parses():
    """收敛后的统一写法与保留的 goto/@label 均正常解析。"""
    program = parse_text(
        '$x = 1\n'
        'append($l, 1)\n'
        '$v = $a[$b]["k"][1]\n'
        'drag (0.1, 0.2) to (0.3, 0.4) duration (0.5, 0.7)\n'
        'scan [s].[a] as $r using "equip"\n'
        'find [s].[a] as $h by contains "x" using "equip"\n'
        'recognize [s].[a] as rich $m with yysls_rich_parse\n'
        'for $i in [1...3]\n    log $i\nend\n'
        'if env("desktop") -> press "F"\n'
        'timeline\n    @0.0 if env("desktop") -> press "S" hold 1\nend\n'
        'screenshot from last\n'
        '@start\n'
        'goto start\n'
    )
    assert len(program.body) == 13


def test_string_escaped_quote_with_comment_and_line_continuation():
    """续行预处理必须识别字符串内转义引号，不把后续 # 当注释或把 \\ 续行吃坏。"""
    prog1 = parse_text('log "a\\"b # c"\n')
    assert prog1.body[0].message.value == 'a"b # c'

    prog2 = parse_text('$s = concat("a\\"b", \\\n    "c")\n')
    assert len(prog2.body) == 1

    from lark.exceptions import LarkError

    with pytest.raises(LarkError):
        parse_text('$s = "a\\"\nb"\n')


def test_mod_non_numeric_and_unary_minus_offset(tmp_path):
    """mod() 对非数字/null 模数与 % 同样按 0 报错；一元负号支持 Offset。"""
    from lvjiang.core.layout.coord_types import Offset
    from lvjiang.workflows.engine import WorkflowEngine
    from lvjiang.workflows.engine.signals import WorkflowUserError

    engine = WorkflowEngine(capture=None, ocr=None, input_ctrl=None, layout=None)
    for idx, code in enumerate([
        '$x = mod(5, "abc")\n',
        '$x = mod(5, null)\n',
        '$x = 5 % "abc"\n',
    ]):
        wf = tmp_path / f"mod_{idx}.wf"
        wf.write_text(code, encoding="utf-8")
        with pytest.raises(WorkflowUserError):
            engine.execute(wf)

    neg_wf = tmp_path / "neg_offset.wf"
    neg_wf.write_text('$neg = -$delta\n', encoding="utf-8")
    engine.execute(
        neg_wf,
        initial_variables={"delta": Offset(0.1, -0.2)},
    )
    assert engine.variables["neg"] == Offset(-0.1, 0.2)
