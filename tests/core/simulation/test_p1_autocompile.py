"""04-wf-simulation-hardening P1.1: 录制自动落盘 context.json 与 tape 自动编译回归测试。"""

from __future__ import annotations

import json
from pathlib import Path

from tests.core.simulation.test_runner import change_workflow

from lvjiang.runtime.simulation.demo import make_demo
from lvjiang.runtime.simulation.recording import compile_tape
from lvjiang.runtime.simulation.runner import run_cases


def test_auto_chain_compile_and_action_verified_replay(tmp_path):
    # 1) 先跑一次 demo 并开启全任务录制
    demo_dir = tmp_path / "demo"
    make_demo(demo_dir)
    rec_run = run_cases([demo_dir], tmp_path / "rec_out", jobs=1, record=True)[0]
    assert rec_run["status"] == "passed"
    assert rec_run["recording_complete"] is True
    recording_dir = Path(rec_run["case_directory"]) / "recording"

    # 2) 不写 annotations、不指定 terminal，直接 auto_chain 编译为离线回归用例
    compiled = tmp_path / "auto_compiled"
    compile_tape(
        recording_dir,
        compiled,
        workflow=demo_dir / "task.wf",
        layout=json.loads((demo_dir / "scenario.json").read_text(encoding="utf-8")).get("layout"),
        auto_chain=True,
    )
    spec = json.loads((compiled / "scenario.json").read_text(encoding="utf-8"))
    assert len(spec["states"]) >= 2
    assert len(spec["edges"]) >= 1
    assert spec["terminal"]

    # 3) 脱离设备重放自动编译出的用例应通过
    replay = run_cases([compiled], tmp_path / "replay_ok", jobs=1)[0]
    assert replay["status"] == "passed", replay

    # 4) 篡改动作（模拟改动导致触发了错误操作），必须立刻判红（非盲播）
    change_workflow(compiled, 'press "ESC"\nreturn 0\n')
    bad = run_cases([compiled], tmp_path / "replay_bad", jobs=1)[0]
    assert bad["status"] == "unsupported"
    assert bad["code"] == "unsupported_transition"


def test_compile_tape_auto_loads_context_json(tmp_path):
    demo_dir = tmp_path / "demo"
    make_demo(demo_dir)
    rec_run = run_cases([demo_dir], tmp_path / "rec_out", jobs=1, record=True)[0]
    recording_dir = Path(rec_run["case_directory"]) / "recording"

    # 模拟 recording_scope 落盘的 context.json
    (recording_dir / "context.json").write_text(
        json.dumps(
            {
                "run_env": "desktop",
                "environment": {
                    "start_wall_time": 1700000000.0,
                    "unattended": True,
                    "session": {"username": "u_auto"},
                },
                "profile_snapshot": {
                    "values": {"u_auto": {"gold": 99}},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    compiled = tmp_path / "compiled_with_ctx"
    compile_tape(
        recording_dir,
        compiled,
        workflow=demo_dir / "task.wf",
        layout=json.loads((demo_dir / "scenario.json").read_text(encoding="utf-8")).get("layout"),
        auto_chain=True,
    )
    spec = json.loads((compiled / "scenario.json").read_text(encoding="utf-8"))
    assert spec["run_env"] == "desktop"
    assert spec["environment"]["start_wall_time"] == 1700000000.0
    assert spec["profile_snapshot"]["values"]["u_auto"]["gold"] == 99
