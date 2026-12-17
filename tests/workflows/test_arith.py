"""算术运算符语法解析与引擎求值测试

原为 print 式手写脚本（pytest 收集 0 条用例，失败不报错），
改写为标准 pytest 断言以纳入回归基线。
"""


import pytest

from lvjiang.workflows.errors import WorkflowUserError
from lvjiang.workflows.grammar import parse_text
from tests.case_matrix import case_matrix
from tests.workflows.conftest import make_engine

# ─── 语法解析 ──────────────────────────────────────────────


# ─── 引擎求值 ──────────────────────────────────────────────


class TestArithEval:
    @case_matrix("code,variables,expected", [
        # 基础运算（int+int→int）
        ("$x = 1 + 2", {}, 3),
        ("$x = 10 - 3", {}, 7),
        ("$x = 4 * 5", {}, 20),
        ("$x = 10 / 3", {}, 10 / 3),   # 浮点除
        # 变量参与
        ("$x = $a + $b", {"a": 10, "b": 20}, 30),
        ("$x = $a * 2 + 1", {"a": 5}, 11),
        # 括号改优先级
        ("$x = (1 + 2) * 3", {}, 9),
        ("$x = ($a + $b) * ($c - 1)", {"a": 2, "b": 3, "c": 4}, 15),
        # 负数
        ("$x = -5 + 3", {}, -2),
        ("$x = $a - 10", {"a": 3}, -7),
        # 取模（与 * / 同级）
        ("$x = 10 % 3", {}, 1),
        ("$x = 2 + 10 % 4", {}, 4),
        ("$x = $a % 3", {"a": 10}, 1),
        # 一元负号：只作用于变量/字段/函数/括号
        ("$x = -$a", {"a": 5}, -5),
        ("$x = -(1 + 2)", {}, -3),
        ("$x = 2 * -$a", {"a": 3}, -6),
        # 复杂嵌套
        ("$x = ($a + 1) * ($b - 2) / 2", {"a": 4, "b": 6}, 10.0),
    ])
    def test_eval_result(self, code, variables, expected):
        engine = make_engine()
        engine.variables = dict(variables)
        for stmt in parse_text(code).body:
            engine._exec_stmt(stmt)
        assert engine.variables.get("x") == expected

    def test_division_by_zero_is_an_error(self):
        """除 0 必须报错，不能再给 0.0。

        0.0 会被当成一次成功的除法：计数、比例、坐标全部按错的值继续算，
        运行看起来"跑完了"，只是结果和点位都不对。
        """
        engine = make_engine()
        with pytest.raises(WorkflowUserError, match="请检查除数变量"):
            for stmt in parse_text("$x = 10 / 0").body:
                engine._exec_stmt(stmt)
        assert "x" not in engine.variables

    def test_modulo_by_zero_is_an_error(self):
        engine = make_engine()
        with pytest.raises(WorkflowUserError, match="模数变量"):
            for stmt in parse_text("$x = 10 % 0").body:
                engine._exec_stmt(stmt)
        assert "x" not in engine.variables

    def test_compound_assignment_desugars_to_binary_op(self):
        engine = make_engine()
        engine.variables = {"s": "a", "d": {"k": 1}}
        code = (
            '$n = 5\n'
            '$n += 2\n'
            '$n *= 3\n'
            '$n -= 1\n'
            '$n /= 2\n'
            '$n %= 4\n'
            '$s += "b"\n'
            '$d.k += 4\n'
        )
        for stmt in parse_text(code).body:
            engine._exec_stmt(stmt)
        assert engine.variables["n"] == 2.0
        assert engine.variables["s"] == "ab"
        assert engine.variables["d"] == {"k": 5}


    @case_matrix("variables,expected", [
        ({"a": 9, "b": 5}, True),
        ({"a": 8, "b": 5}, False),
    ])
    def test_equality_both_sides_expr(self, variables, expected):
        engine = make_engine()
        engine.variables = dict(variables)
        prog = parse_text('if $a + 1 == $b * 2\n    log "eq"\nend\n')
        assert engine._eval_condition(prog.body[0].condition) is expected

    def test_float_equality_and_inequality_share_tolerance(self):        # float_equality_tolerance
        engine = make_engine()
        engine.variables = {}
        prog = parse_text('if 0.1 + 0.2 == 0.3\n    log "eq"\nend\n')
        assert engine._eval_condition(prog.body[0].condition) is True

        # float_inequality_tolerance
        engine = make_engine()
        engine.variables = {}
        prog = parse_text('if 0.1 + 0.2 != 0.3\n    log "ne"\nend\n')
        assert engine._eval_condition(prog.body[0].condition) is False
        prog = parse_text('if 0.1 + 0.2 != 0.4\n    log "ne"\nend\n')
        assert engine._eval_condition(prog.body[0].condition) is True


    @case_matrix("expression,variables,expected", [
        ("$title == $name", {"title": "测试方案甲", "name": "测试方案甲"}, True),
        ("$title != $name", {"title": "测试方案甲", "name": "测试方案甲"}, False),
        ("$title == $name", {"title": "测试方案甲", "name": "测试方案乙"}, False),
        ("$title != $name", {"title": "测试方案甲", "name": "测试方案乙"}, True),
        ('"方案" == "方案"', {}, True),
        ('"方案" != "方案"', {}, False),
        ("$a == $b", {"a": "1.0", "b": 1}, True),
        ("$a != $b", {"a": "1.0", "b": 1}, False),
        ("$a == $b", {"a": "001", "b": "1"}, False),
        ("$a != $b", {"a": "001", "b": "1"}, True),
        # null 只与 null 相等；此前 to_number 拒绝 None 使两者落到"不可比"，
        # == 恒假、!= 恒真，if $x != null 永远成立。
        ("$a == $b", {"a": None, "b": None}, True),
        ("$a != $b", {"a": None, "b": None}, False),
        ("$a == null", {"a": None}, True),
        ("$a != null", {"a": None}, False),
        ("$a != null", {"a": "abc"}, True),
        ("$a != null", {"a": 0}, True),
        ("$a == null", {"a": 0}, False),
        ("$a == null", {"a": ""}, False),
        # 布尔同理：to_number 刻意拒绝 bool（bool ⊂ int），必须先判掉
        ("$a == true", {"a": True}, True),
        ("$a == false", {"a": False}, True),
        ("$a != true", {"a": True}, False),
        ("$a != false", {"a": False}, False),
        ("$a == false", {"a": True}, False),
        ("$a == $b", {"a": True, "b": True}, True),
        ("$a != $b", {"a": True, "b": False}, True),
        # 布尔不是数字，也不是它的字面文本
        ("$a == 1", {"a": True}, False),
        ("$a == 0", {"a": False}, False),
        ("$a == null", {"a": False}, False),
        ('$a == "true"', {"a": True}, False),
    ])
    def test_equality_compares_by_type(
        self, expression, variables, expected,
    ):
        """相等比较按类型：字符串精确、布尔只比布尔、null 只比 null、其余按数字容差。"""
        engine = make_engine()
        engine.variables = variables
        prog = parse_text(f'if {expression}\n    log "matched"\nend\n')
        assert engine._eval_condition(prog.body[0].condition) is expected


# ─── 字符串拼接 ──────────────────────────────────────────────


class TestStringConcat:
    @case_matrix("code,variables,expected", [
        # 字面量拼接
        ('$x = "hello" + " world"', {}, "hello world"),
        # 变量 + 字面量
        ('$x = $name + "!"', {"name": "hi"}, "hi!"),
        # 字面量 + 变量
        ('$x = "prefix_" + $val', {"val": "test"}, "prefix_test"),
        # 变量 + 变量
        ('$x = $a + $b', {"a": "foo", "b": "bar"}, "foobar"),
        # 数字 + 字符串（数字转字符串）
        ('$x = $n + " items"', {"n": 3}, "3 items"),
        # 字符串 + 数字
        ('$x = "count: " + $n', {"n": 42}, "count: 42"),
        # null + 字符串（null 视为空串）
        ('$x = $null + "text"', {}, "text"),
        # 字符串 + null
        ('$x = "text" + $null', {}, "text"),
        # 链式拼接
        ('$x = "a" + "b" + "c"', {}, "abc"),
        # int+int→int
        ('$x = 1 + 2', {}, 3),
        # 任一侧为 str → 字符串拼接
        ('$x = $a + $b', {"a": "1.0", "b": "2.0"}, "1.02.0"),
        # str + int → 拼接
        ('$x = $a + 1', {"a": "5"}, "51"),
        # int + str → 拼接
        ('$x = 1 + $b', {"b": "5"}, "15"),
        # null + 数值字符串 → 拼接（null 视为空串，不应走算术）
        ('$x = $null + "5"', {}, "5"),
        ('$x = "5" + $null', {}, "5"),
    ])
    def test_string_concat(self, code, variables, expected):
        engine = make_engine()
        engine.variables = dict(variables)
        for stmt in parse_text(code).body:
            engine._exec_stmt(stmt)
        assert engine.variables.get("x") == expected
