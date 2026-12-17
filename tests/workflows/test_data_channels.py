"""session / context 通道与 call ... as $output 的能力回归。

这两项是旧语法收敛时被误删的真实能力入口：前者是 DSL 唯一能读写持久/临时
状态的通道，后者是唯一能读取子过程 collect 结果的入口。
"""

from lvjiang.workflows.grammar import parse_text
from lvjiang.workflows.grammar.ast_nodes import CallProc, EvalFieldChainAssign
from tests.workflows.conftest import make_engine


def test_session_context_and_call_output_parse():
    program = parse_text(
        '$v = session.equipped.head\n'
        'session.count = 2\n'
        'context["last"] = $v\n'
        'call $r = f() as $out\n'
    )
    assert program.body[1].__class__ is EvalFieldChainAssign
    call = program.body[3]
    assert isinstance(call, CallProc)
    assert call.result_var == "r"
    assert call.output_var == "out"


def test_session_context_channels_read_and_write():
    engine = make_engine()
    engine.session = {"equipped": {"head": "头盔"}}
    engine.context = {"slot": "bag_1_1"}
    program = parse_text(
        '$v = session.equipped.head\n'
        'session.count = 2\n'
        'context["last"] = $v\n'
        'collect session.equipped as "equipped"\n'
        'collect context.last\n'
    )
    engine._exec_body(program.body)

    assert engine.variables["v"] == "头盔"
    assert engine.session == {"equipped": {"head": "头盔"}, "count": 2}
    assert engine.context == {"slot": "bag_1_1", "last": "头盔"}
    assert engine.output == {"equipped": {"head": "头盔"}, "last": "头盔"}


def test_call_proc_binds_collected_output_dict():
    engine = make_engine()
    program = parse_text(
        'def proc()\n'
        '    collect true as "found"\n'
        '    collect 7 as "slot"\n'
        '    return 0\n'
        'end\n'
        'call $r = proc() as $out\n'
    )
    engine._procs = dict(program.procs)
    engine._exec_body(program.body)

    assert engine.variables["r"] == 0
    assert engine.variables["out"] == {"found": True, "slot": 7}
