"""设备端输入后端：drag hold 两段 stroke + ESC/HOME 全局动作

PC 上没有 Chaquopy，a11y / shell 的桥接函数整体 monkeypatch 成记录器，
只验证 InputBackend → 通道原语的分派与参数换算。
"""
from __future__ import annotations

import pytest

from lvjiang.core.config import InputSimConfig
from lvjiang.runtime.ondevice import a11y, shell
from lvjiang.runtime.ondevice import input as dev_input


@pytest.fixture
def calls(monkeypatch):
    """记录对 a11y / shell 桥的调用；time.sleep 置空，前后延迟不真等"""
    log: list[tuple] = []
    monkeypatch.setattr(dev_input.time, "sleep", lambda *_: None)
    # 手势桥接「成功返回 None，失败返回原因」，别用 True 冒充成功：那样每次调用
    # 都会被当成失败并把 True 当原因打出来。
    for name in ("tap", "swipe", "long_press", "hold_move"):
        monkeypatch.setattr(a11y, name, lambda *a, _n=name: log.append((_n, *a)))
    for name in ("back", "home"):
        monkeypatch.setattr(a11y, name, lambda *a, _n=name: log.append((_n, *a)) or True)
    for name in ("tap", "swipe"):
        monkeypatch.setattr(shell, name, lambda *a, _n=name: log.append(("shell." + _n, *a)) or "")
    monkeypatch.setattr(shell, "key_event", lambda code: log.append(("shell.key_event", code)) or True)
    return log


def _cfg() -> InputSimConfig:
    # 固定移动时长、零抖动，便于断言毫秒数
    return InputSimConfig(mouse_move_duration=(0.2, 0.2), click_random_offset=0,
                          before_click_wait=(0, 0), after_click_wait=(0, 0))


# ─── A11yInput ───────────────────────────────────────────

def test_a11y_drag_without_hold_is_plain_swipe(calls):
    inp = dev_input.A11yInput(_cfg())
    inp.drag_screen(10, 20, 110, 220, duration=0.5)
    assert calls == [("swipe", 10, 20, 110, 220, 500)]


def test_a11y_click_hold_uses_long_press(calls):
    inp = dev_input.A11yInput(_cfg())
    inp.click_screen(10, 20, hold=1.4)
    assert calls == [("long_press", 10, 20, 1400)]


def test_a11y_drag_with_hold_uses_two_stroke_hold_move(calls):
    inp = dev_input.A11yInput(_cfg())
    inp.drag_screen(10, 20, 110, 220, duration=0.3, hold=2.0)
    assert calls == [("hold_move", 10, 20, 110, 220, 300, 2000)]


def test_a11y_drag_default_duration_from_input_sim(calls):
    inp = dev_input.A11yInput(_cfg())
    inp.drag_screen(0, 0, 50, 50, hold=0.5)
    assert calls == [("hold_move", 0, 0, 50, 50, 200, 500)]


def test_a11y_hold_zero_or_negative_is_swipe(calls):
    inp = dev_input.A11yInput(_cfg())
    inp.drag_screen(0, 0, 50, 50, duration=0.1, hold=0)
    inp.drag_screen(0, 0, 50, 50, duration=0.1, hold=-1)
    assert calls == [("swipe", 0, 0, 50, 50, 100)] * 2


def test_a11y_esc_is_back_and_home_is_home(calls):
    inp = dev_input.A11yInput(_cfg())
    inp.key_down("ESC")
    inp.key_up("ESC")
    inp.key_down("HOME")
    inp.key_up("HOME")
    assert calls == [("back",), ("home",)]


def test_a11y_other_keys_not_supported(calls):
    inp = dev_input.A11yInput(_cfg())
    with pytest.raises(NotImplementedError, match="仅 ESC/HOME"):
        inp.key_down("W")
    with pytest.raises(NotImplementedError):
        inp.key_up("W")
    assert calls == []


def test_a11y_failed_global_action_does_not_raise(calls, monkeypatch, capsys):
    monkeypatch.setattr(a11y, "back", lambda: False)
    dev_input.A11yInput(_cfg()).key_down("ESC")
    assert "未成功" in capsys.readouterr().out


def test_a11y_gesture_failure_prints_the_device_reason(calls, monkeypatch, capsys):
    """手势失败要带出设备端的原因，不能再自己猜「无障碍开关未开？」。

    被系统取消的短点击先按操作间隔重试；耗尽后仍只报一次最终原因。
    失败有四种互不相干的来源（服务未连接 / dispatchGesture 被拒 / 被真实触摸
    打断 / 等回调超时），猜错一次就会把排查引到完全无关的方向。
    """
    monkeypatch.setattr(
        "lvjiang.core.input.gesture_cancel.precise_wait", lambda *_a, **_k: True)

    def _tap(*args):
        calls.append(("tap", *args))
        return "手势被系统取消（真实触摸、系统弹窗或其他无障碍服务打断）"

    monkeypatch.setattr(a11y, "tap", _tap)
    from lvjiang.core.config.models import AndroidRecoveryConfig

    inp = dev_input.A11yInput(_cfg())
    inp.bind_gesture_retry(AndroidRecoveryConfig(
        gesture_cancel_retry=True, gesture_cancel_attempts=2))
    inp.click_screen(10, 20)

    out = capsys.readouterr().out
    assert "点击未成功：手势被系统取消" in out
    assert out.count("点击未成功") == 1
    assert "重试 1/2" in out and "重试 2/2" in out
    assert "无障碍开关未开" not in out
    assert [item[0] for item in calls] == ["tap", "tap", "tap"]


def test_a11y_gesture_success_prints_nothing(calls, capsys):
    """成功是 None：别把成功当失败刷日志。"""
    dev_input.A11yInput(_cfg()).click_screen(10, 20)

    assert "未成功" not in capsys.readouterr().out


# ─── ShellInput ──────────────────────────────────────────

def test_shell_drag_hold_merges_into_swipe_duration(calls):
    inp = dev_input.ShellInput(_cfg())
    inp.drag_screen(10, 20, 110, 220, duration=0.3, hold=2.0)
    assert calls == [("shell.swipe", 10, 20, 110, 220, 2300)]


def test_shell_click_hold_uses_stationary_swipe(calls):
    inp = dev_input.ShellInput(_cfg())
    inp.click_screen(10, 20, hold=1.4)
    assert calls == [("shell.swipe", 10, 20, 10, 20, 1400)]


def test_shell_esc_home_keyevents(calls):
    inp = dev_input.ShellInput(_cfg())
    inp.key_down("ESC")
    inp.key_down("HOME")
    assert calls == [("shell.key_event", 4), ("shell.key_event", 3)]


# ─── press 指令端到端：KeyStateRegistry → 设备后端 ───────

def test_press_esc_via_key_state_registry(calls):
    from lvjiang.workflows.engine.key_state import KeyStateRegistry

    reg = KeyStateRegistry(dev_input.A11yInput(_cfg()))
    reg.key_down("ESC")
    reg.key_up("ESC")
    assert calls == [("back",)]


# ─── A11yInput 时间线 ────────────────────────────────────
from lvjiang.core.input.base import TimelineUnsupported  # noqa: E402
from lvjiang.core.input.timeline import TimelineStep  # noqa: E402


@pytest.fixture
def timelines(monkeypatch):
    """记录下发给 a11y.timeline 的 strokes；默认成功（返回 None）"""
    log: list[list[tuple]] = []
    monkeypatch.setattr(a11y, "timeline", lambda strokes: log.append(list(strokes)))
    return log


def test_a11y_timeline_click_and_drag_become_one_stroke_batch(timelines):
    inp = dev_input.A11yInput(_cfg())
    inp.run_timeline([
        TimelineStep(offset=0.0, kind="touch", x1=300, y1=800, x2=300, y2=600,
                     move=0.1, hold=1.2),
        TimelineStep(offset=0.26, kind="touch", x1=1500, y1=900, x2=1500, y2=900,
                     hold=0.2),
    ])
    assert timelines == [[
        (0, 100, 1200, 300, 800, 300, 600),
        (260, 0, 200, 1500, 900, 1500, 900),
    ]]


def test_a11y_timeline_gather_du_gao_forward_jump(timelines):
    """刷毒前跳：安卓侧推前进摇杆 + 两跳，三路一次并发下发"""
    inp = dev_input.A11yInput(_cfg())
    inp.run_timeline([
        TimelineStep(offset=0.0, kind="touch", x1=400, y1=700, x2=400, y2=520,
                     move=0.1, hold=1.2, label="general_move/move_forward"),
        TimelineStep(offset=0.26, kind="touch", x1=1600, y1=850, x2=1600, y2=850,
                     hold=0.2, label="general_combat/tiaoyue"),
        TimelineStep(offset=1.0, kind="touch", x1=1600, y1=850, x2=1600, y2=850,
                     hold=0.2, label="general_combat/tiaoyue"),
    ])
    assert timelines == [[
        (0, 100, 1200, 400, 700, 400, 520),
        (260, 0, 200, 1600, 850, 1600, 850),
        (1000, 0, 200, 1600, 850, 1600, 850),
    ]]


def _walk(node):
    import dataclasses

    yield node
    if dataclasses.is_dataclass(node):
        for f in dataclasses.fields(node):
            yield from _walk(getattr(node, f.name))
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _walk(item)


def test_a11y_timeline_runs_gather_du_gao_forward_jump_block(timelines):
    """直接取 gather_du_gao.wf 里的前跳 timeline 块，按安卓布局编译后交给 A11yInput。

    这就是工单 F-20261223-4538a9ae 报「第 107 行：当前输入通道（a11y）不支持
    输入时间线」的那一块。
    """
    import json
    from pathlib import Path
    from types import SimpleNamespace

    from lvjiang.core.layout.models import Arrow, Point
    from lvjiang.workflows.engine.actions import _ActionsMixin
    from lvjiang.workflows.engine.timeline import _TimelineMixin
    from lvjiang.workflows.grammar import parse_text
    from lvjiang.workflows.grammar.ast_nodes import Timeline

    base = Path("config/system/layouts/android/general")
    combat = json.loads((base / "general_combat.json").read_text(encoding="utf-8"))
    move = json.loads((base / "general_move.json").read_text(encoding="utf-8"))
    def _points(data):
        return [Point(p["key"], p["cx_ratio"], p["cy_ratio"],
                      activation_key=p.get("activation_key", ""))
                for p in data.get("points", [])]

    regions: dict = {"general_combat": [], "general_move": []}
    points = {"general_combat": _points(combat), "general_move": _points(move)}
    arrows = {"general_move": [
        Arrow(a["key"], from_key=a["from_key"], to_key=a.get("to_key"))
        for a in move.get("arrows", [])]}

    class _Layout:
        def get_scene_regions(self, scene): return regions.get(scene, [])
        def get_scene_points(self, scene): return points.get(scene, [])
        def get_scene_arrows(self, scene): return arrows.get(scene, [])

    class _Workflow:
        def _region_to_screen(self, region, jitter=True):
            return int(region.x_ratio * 2400), int(region.y_ratio * 1080)

        def _point_to_screen(self, point, jitter=True):
            return int(point.cx_ratio * 2400), int(point.cy_ratio * 1080)

        def _ratio_to_screen(self, cx, cy):
            return int(cx * 2400), int(cy * 1080)

    class _Host(_TimelineMixin):
        run_env = "android"
        _layout = _Layout()
        variables: dict = {}
        _input = SimpleNamespace()
        _resolve_hold_duration = _ActionsMixin._resolve_hold_duration

        def _resolve(self, value):
            return getattr(value, "value", value)

        def _ensure_workflow(self):
            return _Workflow()

    src = Path("config/system/workflows/gather/gather_du_gao.wf").read_text(encoding="utf-8")
    blocks = [n for n in _walk(parse_text(src).body) if isinstance(n, Timeline)]
    assert len(blocks) == 1 and blocks[0].line_no == 107
    host = _Host()
    entries = [e for e in blocks[0].entries if not e.env or e.env == "android"]
    steps = [host._compile_timeline_entry(e) for e in entries]
    assert [s.kind for s in steps] == ["touch", "touch", "touch"]

    dev_input.A11yInput(_cfg()).run_timeline(steps)

    assert len(timelines) == 1
    strokes = timelines[0]
    assert [(s[0], s[1], s[2]) for s in strokes] == [
        (0, 100, 1200), (260, 0, 200), (1000, 0, 200)]
    # 前进摇杆：从 move_center 推到 move_forward；两跳落在同一个跳跃触点
    assert strokes[0][3:5] != strokes[0][5:7]
    assert strokes[1][3:] == strokes[2][3:]
    assert strokes[1][3:5] == strokes[1][5:7]


def test_a11y_timeline_does_not_apply_random_offset(timelines):
    cfg = InputSimConfig(mouse_move_duration=(0.2, 0.2), click_random_offset=50,
                         before_click_wait=(0, 0), after_click_wait=(0, 0))
    dev_input.A11yInput(cfg).run_timeline([
        TimelineStep(offset=0.0, kind="touch", x1=100, y1=200, x2=100, y2=200, hold=0.1),
    ])
    assert timelines == [[(0, 0, 100, 100, 200, 100, 200)]]


def test_a11y_timeline_checks_geometry_before_dispatch(timelines):
    inp = dev_input.A11yInput(_cfg())

    def _rotated():
        raise RuntimeError("屏幕方向已变化")

    inp.geometry_check = _rotated
    with pytest.raises(RuntimeError, match="屏幕方向已变化"):
        inp.run_timeline([
            TimelineStep(offset=0.0, kind="touch", x1=1, y1=2, x2=1, y2=2, hold=0.1),
        ])
    assert timelines == []


def test_a11y_timeline_rejects_key_steps(timelines):
    inp = dev_input.A11yInput(_cfg())
    with pytest.raises(TimelineUnsupported, match="key"):
        inp.run_timeline([
            TimelineStep(offset=0.0, kind="touch", x1=1, y1=2, x2=1, y2=2, hold=0.1),
            TimelineStep(offset=0.0, kind="key", key="W", hold=1.3),
        ])
    assert timelines == []


def test_a11y_timeline_rejects_empty_and_over_limit(timelines):
    inp = dev_input.A11yInput(_cfg())
    with pytest.raises(ValueError, match="没有任何步骤"):
        inp.run_timeline([])
    with pytest.raises(ValueError, match="超过同时可注入的上限"):
        inp.run_timeline([
            TimelineStep(offset=0.0, kind="touch", x1=i, y1=i, x2=i, y2=i, hold=0.1)
            for i in range(11)
        ])
    assert timelines == []


def test_a11y_timeline_native_failure_raises(monkeypatch):
    monkeypatch.setattr(
        a11y, "timeline",
        lambda strokes: "时间线手势未完成（可能被真实触摸取消）")
    with pytest.raises(RuntimeError, match="时间线未成功：时间线手势未完成"):
        dev_input.A11yInput(_cfg()).run_timeline([
            TimelineStep(offset=0.0, kind="touch", x1=1, y1=2, x2=1, y2=2, hold=0.1),
        ])


def test_shell_input_still_refuses_timeline():
    with pytest.raises(TimelineUnsupported, match="shell"):
        dev_input.ShellInput(_cfg()).run_timeline([
            TimelineStep(offset=0.0, kind="touch", x1=1, y1=2, x2=1, y2=2, hold=0.1),
        ])


def test_a11y_bridge_timeline_passes_parallel_arrays(monkeypatch):
    """a11y.timeline 把各路拆成七个并行数组交给 A11yBridge.timelineArrays"""
    seen = []

    class _Bridge:
        def timelineArrays(self, *columns):  # noqa: N802 — Kotlin 方法名
            seen.append(columns)
            return None

    monkeypatch.setattr(a11y, "_bridge", lambda: _Bridge())
    assert a11y.timeline([
        (0, 100, 1200, 400, 700, 400, 520),
        (260, 0, 200, 1600, 850, 1600, 850),
    ]) is None
    assert seen == [(
        [0, 260], [100, 0], [1200, 200],
        [400, 1600], [700, 850], [400, 1600], [520, 850],
    )]

    class _Failing(_Bridge):
        def timelineArrays(self, *columns):  # noqa: N802
            return "无障碍服务未连接"

    monkeypatch.setattr(a11y, "_bridge", lambda: _Failing())
    assert a11y.timeline([(0, 0, 100, 1, 1, 1, 1)]) == "无障碍服务未连接"
