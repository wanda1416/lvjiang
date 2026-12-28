"""04-wf-simulation-hardening P0 门禁与 ReplayProfilePort 回归测试。

覆盖：
1. 无人值守弹窗门禁：pause 触发 unattended_pause；未授权 confirm 判失败并带种类/消息/行号；
   ui_script.responses 显式授权后同脚本恢复通过；notify 非阻塞旁路。
2. expectations.must_visit / forbid 状态覆盖断言。
3. result.json 始终如实标注 cached / tolerated_mismatch / recording_complete。
4. profile_snapshot + start_wall_time 离线回放端到端闭环。
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.core.simulation.test_runner import change_workflow

from lvjiang.runtime.simulation.demo import make_demo
from lvjiang.runtime.simulation.runner import run_cases


def _patch_spec(root: Path, **updates) -> None:
    path = root / "scenario.json"
    spec = json.loads(path.read_text(encoding="utf-8"))
    spec.update(updates)
    path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")


def test_unattended_popup_gate_and_ui_script_authorization(tmp_path):
    # 1) pause -> unattended_pause（不卡死）
    pause_case = tmp_path / "pause_case"
    make_demo(pause_case)
    _patch_spec(pause_case, terminal=["start"])
    change_workflow(pause_case, 'eval pause("人工介入")\nreturn 0\n')

    # 2) confirm 未授权 -> unsupported_interaction，包含种类/消息/行号
    unauth_case = tmp_path / "unauth_confirm"
    make_demo(unauth_case)
    _patch_spec(unauth_case, terminal=["start"])
    change_workflow(unauth_case, 'eval $ok = confirm("确认扣费")\nreturn 0\n')

    # 3) 同脚本经 ui_script.responses 显式授权 + notify 非阻塞 -> passed
    auth_case = tmp_path / "auth_confirm"
    make_demo(auth_case)
    _patch_spec(
        auth_case,
        terminal=["start"],
        ui_script={"responses": [{"kind": "confirm", "value": True, "message_contains": "扣费"}]},
        expected_return=0,
    )
    change_workflow(
        auth_case,
        'eval notify("开始")\neval $ok = confirm("确认扣费")\nif $ok\n    return 0\nend\nreturn -1\n',
    )
    results = run_cases(
        [pause_case, unauth_case, auth_case], tmp_path / "out", jobs=2
    )
    r_pause, r_unauth, r_auth = results

    assert r_pause["status"] == "failed"
    assert r_pause["code"] == "unattended_pause"
    assert "kind=pause" in r_pause["error"]
    assert "line=1" in r_pause["error"]

    assert r_unauth["status"] == "unsupported"
    assert r_unauth["code"] == "unsupported_interaction"
    assert "kind=confirm" in r_unauth["error"]
    assert "确认扣费" in r_unauth["error"]
    assert "line=1" in r_unauth["error"]

    assert r_auth["status"] == "passed"
    assert r_auth["cached"] == 0
    assert r_auth["tolerated_mismatch"] == 0
    assert r_auth["recording_complete"] is False


def test_expectations_must_visit_and_forbid(tmp_path):
    # 缺少 must_visit 中间状态 -> expectation_failed
    missing_case = tmp_path / "missing_must"
    make_demo(missing_case)
    _patch_spec(
        missing_case,
        terminal=["start"],
        expectations={"must_visit": ["start", "done"]},
    )
    change_workflow(missing_case, "return 0\n")

    # 命中 forbid 状态 -> expectation_failed
    forbid_case = tmp_path / "hit_forbid"
    make_demo(forbid_case)
    _patch_spec(
        forbid_case,
        terminal=["start"],
        expectations={"forbid": ["start"]},
    )
    change_workflow(forbid_case, "return 0\n")

    results = run_cases([missing_case, forbid_case], tmp_path / "out", jobs=2)
    assert results[0]["status"] == "failed"
    assert results[0]["code"] == "expectation_failed"
    assert "done" in results[0]["error"]

    assert results[1]["status"] == "failed"
    assert results[1]["code"] == "expectation_failed"
    assert "start" in results[1]["error"]


def test_offline_profile_snapshot_and_wall_clock_replay(tmp_path):
    case = tmp_path / "profile_replay"
    make_demo(case)
    _patch_spec(
        case,
        terminal=["start"],
        environment={
            "session": {"username": "tester"},
            "unattended": True,
            "start_wall_time": 1700000000.0,
            "rng_seed": 42,
        },
        profile_snapshot={
            "values": {"tester": {"stamina": 10}},
            "models": {"stamina": "counter"},
            "history_aggregates": [
                {
                    "args": {
                        "username": "tester",
                        "key": "stamina",
                        "operation": "sum",
                        "source": None,
                        "change_types": None,
                        "direction": "all",
                        "period": None,
                    },
                    "value": 30.0,
                }
            ],
        },
        expected_return=0,
    )
    change_workflow(
        case,
        (
            'eval $cur = profile_inc("stamina", 5)\n'
            'eval $hist = profile_history_aggregate("stamina", "sum")\n'
            'eval $total = $cur + $hist\n'
            'eval $ts = clock()\n'
            'if $total == 45 and $ts >= 1700000000\n'
            '    return 0\n'
            'end\n'
            'return -1\n'
        ),
    )
    result = run_cases([case], tmp_path / "out", jobs=1)[0]
    assert result["status"] == "passed", result
    assert result["return_value"] == 0
