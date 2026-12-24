"""用当前默认工作台的副本跑一遍调度流程（不连接目标、不写用户运行态）。

验证目标：
- 队列能继续推进而不是把单元烧成 failed；
- 真实 batch_check 能在离线检查里通过；
- 目标未就绪（busy）时单元保持待派发；
- 最终包能收敛到历史队列。
"""
from __future__ import annotations

import json
import shutil
import tempfile
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REAL_FLOW = ROOT / "config" / "session" / "flow"
REAL_USERS = ROOT / "config" / "session" / "users"


def main() -> int:
    from lvjiang.apps.flow_schedule.core import (
        FlowCoordinator,
        FlowRunOutcome,
        FlowStore,
    )
    from lvjiang.apps.flow_schedule.runtime.expansion import task_catalog

    from lvjiang import constants
    from lvjiang.core.profile import layout as profile_layout
    from lvjiang.core.profile import repository, schema

    tmp = Path(tempfile.mkdtemp(prefix="lvjiang-flow-sim-"))
    flow_root = tmp / "flow"
    shutil.copytree(REAL_FLOW, flow_root)
    schedule_raw = json.loads(
        (flow_root / "schedule.json").read_text(encoding="utf-8"))
    lane_key = next(
        (
            str(key) for key, lane in (schedule_raw.get("lanes") or {}).items()
            if str(lane.get("active_package_id") or "") or lane.get("session_open")
        ),
        "window",
    )

    # Profile 必须隔离，检查脚本会调用 profile_get/declare_profiles。
    session_root = tmp / "session"
    session_root.mkdir()
    repository._DB_PATH = session_root / "profile.db"
    schema._PROFILE_PATH = session_root / "profile.yaml"
    schema._config = None
    repository.reset_profile_db()
    profile_layout.set_environment(profile_layout.LayoutMetric())
    constants.SESSION_CONFIG_DIR = session_root

    store = FlowStore(flow_root, users_dir=REAL_USERS)
    clock = [datetime(2026, 12, 9, 18, 0, 0)]

    def _now() -> datetime:
        return clock[0]

    queue: list[tuple[str, str, str]] = []
    busy_left = [3]

    def _hook(_ws, _pkg, step, instance_id) -> bool:
        queue.append(("hook", instance_id, str(step.get("phase") or "")))
        return True

    def _dispatch(_ws, _pkg, unit, instance_id) -> bool:
        queue.append(("task", instance_id, unit.task_id))
        return True

    coord = FlowCoordinator(
        store,
        dispatcher=_dispatch,
        hook_runner=_hook,
        now_fn=_now,
        script_catalog_fn=task_catalog,
        users_dir=REAL_USERS,
        lane_key_resolver=lambda *_args: lane_key,
    )
    coord.set_active_flow("default")
    coord.set_dispatch_enabled(True)

    idle_rounds = 0
    for _ in range(20000):
        clock[0] += timedelta(seconds=1)
        if not queue:
            coord.tick(evaluate_profile=False)
            if not queue:
                idle_rounds += 1
                clock[0] += timedelta(seconds=10)
                if idle_rounds >= 3:
                    break
                continue
        idle_rounds = 0
        while queue:
            kind, instance_id, label = queue.pop(0)
            if busy_left[0] > 0:
                busy_left[0] -= 1
                outcome = FlowRunOutcome(status="busy", error="模拟目标未就绪")
                print(f"[busy] {kind} {label}")
            else:
                outcome = FlowRunOutcome(status="completed")
            coord.on_run_finished("default", instance_id, outcome)

    state = store.load_state()
    ws = store.load_workspace("default")
    assert ws is not None
    statuses = Counter(str(record.get("status") or "") for record in state.unit_records)
    errors = [
        str(record.get("error") or "")
        for record in state.unit_records
        if record.get("status") in ("failed", "skipped") and record.get("error")
    ]
    pending_units = sum(1 for p in ws.packages for u in p.units if u.state == "pending")
    print("lane:", lane_key)
    print("dispatch_enabled:", state.dispatch_enabled)
    print("unit_records:", dict(statuses))
    print("packages:", [(p.id, p.name, p.state, p.dispatched_count, len(p.units)) for p in ws.packages])
    print("history:", [(p.id, p.name, p.state) for p in ws.history_packages])
    print("pending_units:", pending_units)
    print("tick_errors:", [r for r in state.recent_records if r.get("name") == "调度周期异常"])
    print("failed_errors:")
    for item in errors[:20]:
        print("  -", item)

    problems = []
    if state.dispatch_enabled is not True:
        problems.append("派发被意外暂停")
    if pending_units:
        problems.append(f"仍有 {pending_units} 个单元待派发")
    bad = [e for e in errors if "可执行性检查异常" in e or "启动校验未通过" in e]
    if bad:
        problems.append(f"出现检查/启动失败 {len(bad)} 条")
    print("RESULT:", "PASS" if not problems else "FAIL", problems)
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
