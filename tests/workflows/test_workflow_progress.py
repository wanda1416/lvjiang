"""单 .wf 任务进度上报、历史耗时推算与 UI 展示测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lvjiang.core.history.daily import TaskHistoryRepository, TaskRunRecord
from lvjiang.workflows.analysis.program_check import check_progress_declarations
from lvjiang.workflows.engine import WorkflowEngine
from lvjiang.workflows.grammar.parser import parse_text
from lvjiang.workflows.metadata import build_flow_config, parse_metadata
from lvjiang.workflows.progress import (
    DurationEstimate,
    TaskProgress,
    build_progress_view,
    format_duration_ms,
)


class TestProvidesMetadata:
    def test_parse_valid_provides(self) -> None:
        text = "#% id: demo\n#% name: 示例\n#% provides: [progress, progress]\n"
        meta = parse_metadata(text)
        assert meta["provides"] == ["progress"]

    def test_parse_unknown_provides_rejected(self) -> None:
        text = "#% id: demo\n#% provides: [unknown_cap]\n"
        with pytest.raises(ValueError, match="未知能力"):
            parse_metadata(text)

    def test_parse_non_list_provides_rejected(self) -> None:
        text = "#% id: demo\n#% provides: progress\n"
        with pytest.raises(ValueError, match="列表"):
            parse_metadata(text)

    def test_build_flow_config_propagates_provides(self, tmp_path: Path) -> None:
        wf = tmp_path / "demo.wf"
        wf.write_text("#% id: demo\n#% name: 示例\n#% provides: [progress]\n", encoding="utf-8")
        cfg = build_flow_config(wf)
        assert cfg["provides"] == ["progress"]


class TestProgressDeclarationCheck:
    def test_consistent_declaration_and_call(self) -> None:
        src = (
            "#% id: ok_task\n"
            "#% runnable: true\n"
            "#% provides: [progress]\n"
            'eval progress(1, 10, "阶段")\n'
        )
        meta = parse_metadata(src)
        prog = parse_text(src)
        assert check_progress_declarations(meta, prog, {}) == []

    def test_declared_without_call_fails(self) -> None:
        src = (
            "#% id: missing_call\n"
            "#% runnable: true\n"
            "#% provides: [progress]\n"
            "eval $x = 1\n"
        )
        meta = parse_metadata(src)
        prog = parse_text(src)
        problems = check_progress_declarations(meta, prog, {})
        assert len(problems) == 1
        assert problems[0].kind == "missing_call"

    def test_call_without_declaration_fails(self) -> None:
        src = (
            "#% id: missing_decl\n"
            "#% runnable: true\n"
            "eval progress(1, 10)\n"
        )
        meta = parse_metadata(src)
        prog = parse_text(src)
        problems = check_progress_declarations(meta, prog, {})
        assert len(problems) == 1
        assert problems[0].kind == "missing_declaration"

    def test_non_entry_library_is_skipped(self) -> None:
        src = 'def helper()\n    eval progress_detail("子步骤")\nend\n'
        meta = parse_metadata(src)
        prog = parse_text(src)
        assert check_progress_declarations(meta, prog, {}) == []


class TestProgressViewAndEngine:
    def test_explicit_progress_view_and_eta(self) -> None:
        tp = TaskProgress(
            current=25,
            total=100,
            stage="炸鱼",
            detail="第 25 轮",
            unit="轮",
            updated_monotonic=110.0,
            anchor_monotonic=100.0,
        )
        view = build_progress_view(
            provides_progress=True,
            started_monotonic=100.0,
            now_monotonic=112.0,
            progress=tp,
            estimate=None,
        )
        assert view.mode == "explicit"
        assert view.ratio == pytest.approx(0.25)
        # Anchor elapsed = 10s for 25 items -> 30s remaining; 2s since report -> 28s smoothed
        assert view.eta_ms == 28_000
        assert view.overtime_ms == 0

    def test_historical_view_caps_at_95_and_switches_to_overtime(self) -> None:
        est = DurationEstimate(
            estimated_ms=100_000,
            sample_count=100,
            bucket="android",
        )
        mid = build_progress_view(
            provides_progress=False,
            started_monotonic=100.0,
            now_monotonic=160.0,
            estimate=est,
        )
        assert mid.mode == "historical"
        assert mid.ratio == pytest.approx(0.60)
        assert mid.eta_ms == 40_000
        assert mid.overtime_ms == 0

        near = build_progress_view(
            provides_progress=False,
            started_monotonic=100.0,
            now_monotonic=198.0,
            estimate=est,
        )
        assert near.ratio == pytest.approx(0.95)

        over = build_progress_view(
            provides_progress=False,
            started_monotonic=100.0,
            now_monotonic=215.0,
            estimate=est,
        )
        assert over.mode == "historical"
        assert over.ratio == pytest.approx(0.95)
        assert over.eta_ms is None
        assert over.overtime_ms == 15_000

    def test_none_mode_and_lifecycle_isolation(self) -> None:
        est = DurationEstimate(
            estimated_ms=60_000,
            sample_count=120,
            bucket="android",
        )
        v_none = build_progress_view(
            provides_progress=False,
            started_monotonic=100.0,
            now_monotonic=105.0,
            estimate=None,
        )
        assert v_none.mode == "none"
        assert v_none.ratio is None
        assert v_none.eta_ms is None

        # During prepare/finish lifecycle, historical estimate must NOT apply
        prep = TaskProgress(stage="切换角色", lifecycle_stage="prepare")
        v_prep = build_progress_view(
            provides_progress=False,
            started_monotonic=100.0,
            now_monotonic=130.0,
            progress=prep,
            estimate=est,
        )
        assert v_prep.mode == "none"
        assert v_prep.stage == "切换角色"

    def test_engine_explicit_and_subcall_downgrade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sub = tmp_path / "sub_helper.wf"
        sub.write_text(
            "def do_imported_sub()\n"
            '    eval progress(1, 99, "子阶段", "子明细", "步")\n'
            "end\n",
            encoding="utf-8",
        )
        wf = tmp_path / "prog_demo.wf"
        wf.write_text(
            "#% id: prog_demo\n"
            "#% name: 进度测试\n"
            "#% runnable: true\n"
            "#% provides: [progress]\n"
            'import "sub_helper.wf"\n'
            'eval progress(0, 6, "初始化", "准备中", "轮")\n'
            "call do_local_step()\n"
            "call do_imported_sub()\n"
            'eval progress(6, 6)\n'
            "def do_local_step()\n"
            '    eval progress(3, 6, "本地过程", "进行中", "轮")\n'
            "end\n",
            encoding="utf-8",
        )
        from lvjiang.workflows.engine.core import get_root_resolver
        real_resolver = get_root_resolver()
        orig_resolve_read = real_resolver.resolve_read

        def _resolve_read(rel: str) -> Path | None:
            if rel == "workflows/sub_helper.wf":
                return sub
            return orig_resolve_read(rel)

        monkeypatch.setattr(real_resolver, "resolve_read", _resolve_read)
        events: list[TaskProgress] = []
        engine = WorkflowEngine(capture=None, ocr=None, input_ctrl=None, layout=None)
        engine._progress_throttle_sec = 0.0
        engine.set_progress_callback(events.append)
        engine.execute(wf)

        assert len(events) >= 4
        assert all(ev.total == 6 for ev in events)
        assert all(ev.unit == "轮" for ev in events)
        assert any(
            ev.current == 3 and ev.stage == "本地过程" and ev.detail == "进行中"
            for ev in events
        )
        assert any("子明细" in ev.detail and "1/99步" in ev.detail for ev in events)
        assert events[-1].current == 6
        assert events[-1].total == 6
        # 省略 stage 时保留前序 stage，而不清空
        assert events[-1].stage == "本地过程"

    def test_format_duration_ms(self) -> None:
        assert format_duration_ms(0) == "00:00"
        assert format_duration_ms(65_000) == "01:05"
        assert format_duration_ms(3_661_000) == "1:01:01"


class TestHistoricalDurationEstimator:
    @staticmethod
    def _insert_runs(
        repo: TaskHistoryRepository,
        *,
        task_id: str,
        environment: str,
        durations_ms: list[int],
        status: str = "completed",
    ) -> None:
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        for idx, dur in enumerate(durations_ms):
            started = base + timedelta(minutes=idx)
            finished = started + timedelta(milliseconds=dur)
            run_id = f"{task_id}_{environment}_{status}_{dur}_{idx}"
            repo.create_task_run(
                TaskRunRecord(
                    task_run_id=run_id,
                    batch_run_id="",
                    username="test_user",
                    task_id=task_id,
                    task_name=task_id,
                    task_scope="daily",
                    source="single",
                    status=status,
                    started_at=started.isoformat(),
                    finished_at=finished.isoformat(),
                    duration_ms=dur,
                    params={},
                    result_path="",
                    log_path="",
                    error_message="",
                    environment=environment,
                )
            )

    def test_below_100_samples_returns_none(self, tmp_path: Path) -> None:
        repo = TaskHistoryRepository(tmp_path / "history.db")
        self._insert_runs(repo, task_id="t1", environment="android", durations_ms=[10_000] * 99)
        assert repo.estimate_task_duration("t1", environment="android") is None

    def test_trimmed_80_percent_mean_and_filtering(self, tmp_path: Path) -> None:
        repo = TaskHistoryRepository(tmp_path / "history.db")
        durations = [5_000] * 10 + [60_000] * 80 + [600_000] * 10
        self._insert_runs(repo, task_id="t2", environment="android", durations_ms=durations)
        self._insert_runs(repo, task_id="t2", environment="android", durations_ms=[1_000] * 20)
        self._insert_runs(
            repo, task_id="t2", environment="android", durations_ms=[999_000] * 20, status="failed",
        )
        self._insert_runs(repo, task_id="t2", environment="desktop", durations_ms=[999_000] * 20)

        est = repo.estimate_task_duration("t2", environment="android")
        assert est is not None
        assert est.sample_count == 100
        assert est.estimated_ms == 60_000


class TestTaskProgressWidget:
    def test_widget_modes(self, qtbot) -> None:
        from lvjiang.ui.execution.progress_widget import TaskProgressWidget

        widget = TaskProgressWidget()
        qtbot.addWidget(widget)
        assert not widget.isVisible()

        v_exp = build_progress_view(
            provides_progress=True,
            started_monotonic=10.0,
            now_monotonic=20.0,
            progress=TaskProgress(
                current=50,
                total=200,
                stage="炸鱼",
                detail="第 50 轮",
                unit="轮",
                updated_monotonic=20.0,
                anchor_monotonic=10.0,
            ),
        )
        widget.update_progress(v_exp, task_name="太极炸鱼")
        assert widget.isVisible()
        assert widget._bar.isVisible()
        assert widget._bar.value() == 250
        assert "50/200" in widget._metric_label.text()
        explicit_height = widget.sizeHint().height()

        est = DurationEstimate(estimated_ms=60_000, sample_count=100, bucket="android")
        v_hist = build_progress_view(
            provides_progress=False,
            started_monotonic=10.0,
            now_monotonic=85.0,
            estimate=est,
        )
        widget.update_progress(v_hist, task_name="历史任务")
        assert widget._bar.isVisible()
        assert widget._bar.value() == 950
        assert widget._metric_label.text() == "~95%"
        assert "100" not in widget._detail_label.text()
        assert "超时" in widget._time_label.text()
        assert widget.sizeHint().height() == explicit_height

        v_none = build_progress_view(
            provides_progress=False,
            started_monotonic=10.0,
            now_monotonic=22.0,
        )
        widget.update_progress(v_none, task_name="新任务")
        assert not widget._bar.isVisible()
        assert not widget._bottom_row.isVisible()
        assert widget._bar.sizePolicy().retainSizeWhenHidden()
        assert widget._bottom_row.sizePolicy().retainSizeWhenHidden()
        assert widget.sizeHint().height() == explicit_height

        v_none_detail = build_progress_view(
            provides_progress=False,
            started_monotonic=10.0,
            now_monotonic=22.0,
            progress=TaskProgress(detail="准备中", updated_monotonic=22.0),
        )
        widget.update_progress(v_none_detail, task_name="用户准备 · 角色甲")
        assert not widget._bar.isVisible()
        assert widget._bottom_row.isVisible()
        assert widget.sizeHint().height() == explicit_height

        widget.clear()
        assert not widget.isVisible()

        # 暂停态：进度条切换为置灰文案
        widget.update_progress(v_exp, task_name="太极炸鱼", paused=True)
        assert widget._last_paused is True
        assert widget._time_label.text() == "已暂停"


def test_engine_reuse_resets_progress_state(tmp_path: Path) -> None:
    """连续执行两个相同 total 的脚本时，引擎必须重置锚点与进度快照。"""
    wf_a = tmp_path / "task_a.wf"
    wf_a.write_text(
        "#% id: task_a\n"
        "#% runnable: true\n"
        "#% provides: [progress]\n"
        'eval progress(5, 10, "任务A", "明细A", "轮")\n',
        encoding="utf-8",
    )
    wf_b = tmp_path / "task_b.wf"
    wf_b.write_text(
        "#% id: task_b\n"
        "#% runnable: true\n"
        "#% provides: [progress]\n"
        'eval progress(1, 10, "任务B")\n',
        encoding="utf-8",
    )
    engine = WorkflowEngine(capture=None, ocr=None, input_ctrl=None, layout=None)
    engine.execute(wf_a)
    first_anchor = engine.latest_progress.anchor_monotonic
    assert first_anchor is not None

    engine.execute(wf_b)
    second = engine.latest_progress
    assert second is not None
    assert second.current == 1
    assert second.total == 10
    assert second.stage == "任务B"
    assert second.detail == ""
    assert second.anchor_monotonic is not None
    assert second.anchor_monotonic >= first_anchor


def test_lifecycle_task_boundary_resets_started_monotonic() -> None:
    """从 prepare_item 切入 task 阶段时应重置主任务计时起点，不透支历史预估。"""
    from types import SimpleNamespace

    from lvjiang.ui.main.execution_runs import ExecutionRunContext, RunState
    from lvjiang.ui.main.run_control import RunControlMixin

    ctx = ExecutionRunContext(
        task_run_id="r1",
        target_id="t1",
        target_snapshot=SimpleNamespace(id="t1", display_name="目标1"),
        name="江湖号令",
        username="角色甲",
        state=RunState.RUNNING,
        progress_provides=frozenset(),
        progress_started_monotonic=100.0,
        progress_estimate=DurationEstimate(estimated_ms=60_000, sample_count=100),
    )

    class _Manager:
        def run(self, task_run_id: str):
            return ctx if task_run_id == "r1" else None

    host = SimpleNamespace(
        _run_manager=_Manager(),
        _current_run_context=None,
        _update_target_progress_cells=lambda: None,
    )
    RunControlMixin._on_run_progress_updated(
        host, "r1", TaskProgress(stage="准备账号中", lifecycle_stage="prepare", updated_monotonic=120.0),
    )
    assert ctx.progress_started_monotonic == 100.0

    RunControlMixin._on_run_progress_updated(
        host, "r1", TaskProgress(lifecycle_stage="task", updated_monotonic=145.0),
    )
    assert ctx.progress_started_monotonic == 145.0
    view = ctx.progress_view(now_monotonic=145.0)
    assert view.mode == "historical"
    assert view.ratio == pytest.approx(0.0)


def test_batch_execution_context_delegation_and_pause_freeze() -> None:
    """批量运行上下文通过 batch_worker 委托提供进度，并在暂停态冻结显示时间。"""
    from types import SimpleNamespace

    from lvjiang.core.timing import ActiveClock
    from lvjiang.ui.main.execution_runs import ExecutionRunContext, RunState

    est_view = build_progress_view(
        provides_progress=False,
        started_monotonic=100.0,
        now_monotonic=130.0,
        estimate=DurationEstimate(estimated_ms=60_000, sample_count=100),
        paused=True,
    )
    calls: list[tuple[float | None, bool | None]] = []

    class _Worker:
        def current_task_progress(self, now_monotonic=None, *, paused=None):
            calls.append((now_monotonic, paused))
            return 1, 0, "s1", "任务一", est_view

    clock = ActiveClock(clock=lambda: 130.0)
    clock.begin_pause("pause_event", now=130.0)
    ctx = ExecutionRunContext(
        task_run_id="batch_1",
        target_id="t1",
        target_snapshot=SimpleNamespace(id="t1", display_name="目标1"),
        name="批量",
        username="角色甲",
        state=RunState.PAUSED,
        active_clock=clock,
        metadata={"batch": True, "batch_worker": _Worker()},
    )
    view = ctx.progress_view()
    assert view is est_view
    assert calls == [(None, True)]


def test_batch_tab_clears_task_progress_on_round_switch_and_idle(qtbot) -> None:
    """批量页切到历史轮或切到空闲目标时必须清空任务内进度卡片。"""
    import inspect
    from types import SimpleNamespace

    from PyQt6.QtWidgets import QLabel, QPushButton, QTableWidget

    from lvjiang.ui.batch.batch_tab import BatchTab
    from lvjiang.ui.execution.progress_widget import TaskProgressWidget

    table = QTableWidget(0, 3)
    qtbot.addWidget(table)
    label = QLabel()
    qtbot.addWidget(label)
    buttons = [QPushButton() for _ in range(4)]
    for b in buttons:
        qtbot.addWidget(b)
    widget = TaskProgressWidget(compact=True)
    qtbot.addWidget(widget)

    tab = SimpleNamespace(
        _host=SimpleNamespace(_run_state="idle"),
        _progress_table=table,
        _progress_row_index={},
        _progress_row_context={},
        _progress_task_plan={},
        _run_progress={},
        _visible_run_id="",
        _running=False,
        _progress_build=([], [], 1, False),
        _round_prev_btn=buttons[0],
        _round_next_btn=buttons[1],
        _round_latest_btn=buttons[2],
        _round_label=label,
        _task_progress_widget=widget,
        _refresh_run_button=lambda _s: None,
        _set_progress_column_widths=lambda: None,
    )
    for name in (
        "_build_progress_table",
        "_clear_task_progress_widget",
        "_row_round",
        "_row_label",
        "_display_round",
        "_set_status_item",
        "_render_progress_rows",
        "_set_round_controls_visible",
        "_refresh_round_header",
        "_show_round",
        "_scroll_to_running_row",
        "apply_task_plan",
        "bind_run",
        "show_run",
        "_show_run_contents",
        "update_run_task_progress",
    ):
        attr = inspect.getattr_static(BatchTab, name)
        fn = getattr(BatchTab, name)
        setattr(tab, name, fn if isinstance(attr, staticmethod) else fn.__get__(tab))

    tab._build_progress_table(["角色甲"], None, [], rounds=2)
    tab.bind_run("run1")
    v = build_progress_view(
        provides_progress=True,
        started_monotonic=10.0,
        now_monotonic=20.0,
        progress=TaskProgress(current=2, total=5, stage="阶段", updated_monotonic=20.0, anchor_monotonic=10.0),
    )
    tab.update_run_task_progress("run1", 2, 0, "s1", "脚本一", v)
    assert tab._task_progress_widget.isVisible()

    # 切到历史第 1 轮应清空
    tab._show_round(1)
    assert not tab._task_progress_widget.isVisible()

    # 切回最新并再次展示后，切到空闲 run 应清空
    tab._show_round(0)
    tab.update_run_task_progress("run1", 2, 0, "s1", "脚本一", v)
    assert tab._task_progress_widget.isVisible()
    tab.show_run("nonexistent")
    assert not tab._task_progress_widget.isVisible()


def test_try_estimate_task_duration_skips_missing_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """历史库不存在时 try_estimate_task_duration 直接返回 None 且不新建 DB 文件。"""
    from lvjiang.core.history import daily

    missing_db = tmp_path / "missing_history.db"
    monkeypatch.setattr(daily, "default_db_path", lambda: missing_db)
    assert daily.try_estimate_task_duration("gather_zhayu", environment="desktop") is None
    assert not missing_db.exists()


def test_resolve_hook_display_name() -> None:
    """生命周期 hook 展示名优先使用提交声明的 label，缺省按阶段 + 用户格式化。"""
    from lvjiang.ui.main.run_control import RunControlMixin

    assert RunControlMixin._resolve_hook_display_name(
        hook_wf="batch/prepare_item.wf",
        label="用户准备 · 角色甲",
        username="角色甲",
        variables={"batch_phase": "prepare_item"},
    ) == "用户准备 · 角色甲"

    assert RunControlMixin._resolve_hook_display_name(
        hook_wf="batch/prepare_item.wf",
        label="",
        username="角色甲",
        variables={"batch_phase": "prepare_item"},
    ) == "用户准备 · 角色甲"

    assert RunControlMixin._resolve_hook_display_name(
        hook_wf="batch/batch_setup.wf",
        label="",
        username="",
        variables={"batch_phase": "batch_setup"},
    ) == "批次准备"

    assert RunControlMixin._resolve_hook_display_name(
        hook_wf="custom/hook.wf",
        label="",
        username="",
        variables={},
    ) == "custom/hook.wf"


def test_refresh_current_progress_ui_clears_stale_status_bar_only_when_owned() -> None:
    """切到空闲/暂停/批量目标时应清掉本模块写入的单任务进度，但不冲掉其他状态栏提示。"""
    from types import SimpleNamespace

    from lvjiang.ui.main.run_control import RunControlMixin
    from lvjiang.workflows.progress import ProgressView

    class _FakeStatusBar:
        def __init__(self) -> None:
            self.msg = ""

        def showMessage(self, text: str) -> None:
            self.msg = text

        def currentMessage(self) -> str:
            return self.msg

        def clearMessage(self) -> None:
            self.msg = ""

    class _FakeHost:
        def __init__(self) -> None:
            self._daily_progress_widget = None
            self._batch_tab = None
            self._current_run_context = None
            self._status_bar = _FakeStatusBar()
            self._status_bar_progress_text = ""

        def statusBar(self) -> _FakeStatusBar:
            return self._status_bar

        _clear_progress_status_bar_message = RunControlMixin._clear_progress_status_bar_message
        _refresh_current_progress_ui = RunControlMixin._refresh_current_progress_ui

    host = _FakeHost()
    view = ProgressView(mode="explicit", current=2, total=5, ratio=0.4, elapsed_ms=10_000)
    host._current_run_context = SimpleNamespace(
        name="任务A",
        metadata={},
        state=SimpleNamespace(value="running"),
        progress_view=lambda: view,
    )
    host._refresh_current_progress_ui()
    assert "任务A" in host._status_bar.msg

    # 切换到空闲目标：自动清掉旧进度文案
    host._current_run_context = None
    host._refresh_current_progress_ui()
    assert host._status_bar.msg == ""

    # 切到其他目标前若状态栏已被别的提示覆盖，不得误清
    host._current_run_context = SimpleNamespace(
        name="任务A",
        metadata={},
        state=SimpleNamespace(value="running"),
        progress_view=lambda: view,
    )
    host._refresh_current_progress_ui()
    host._status_bar.showMessage("配置已保存")
    host._current_run_context = None
    host._refresh_current_progress_ui()
    assert host._status_bar.msg == "配置已保存"


def test_refresh_current_progress_ui_formats_task_and_username(qtbot) -> None:
    """正式任务展示「任务名 · 用户名」，已含用户名的阶段标题不重复拼接。"""
    from types import SimpleNamespace

    from lvjiang.ui.execution.progress_widget import TaskProgressWidget
    from lvjiang.ui.main.run_control import RunControlMixin
    from lvjiang.workflows.progress import ProgressView

    widget = TaskProgressWidget()
    qtbot.addWidget(widget)

    class _FakeStatusBar:
        def __init__(self) -> None:
            self.msg = ""

        def showMessage(self, text: str) -> None:
            self.msg = text

        def currentMessage(self) -> str:
            return self.msg

        def clearMessage(self) -> None:
            self.msg = ""

    class _FakeHost:
        def __init__(self) -> None:
            self._daily_progress_widget = widget
            self._batch_tab = None
            self._current_run_context = None
            self._status_bar = _FakeStatusBar()
            self._status_bar_progress_text = ""

        def statusBar(self) -> _FakeStatusBar:
            return self._status_bar

        _clear_progress_status_bar_message = RunControlMixin._clear_progress_status_bar_message
        _refresh_current_progress_ui = RunControlMixin._refresh_current_progress_ui

    host = _FakeHost()
    view_task = ProgressView(mode="historical", ratio=0.3, elapsed_ms=10_000, eta_ms=20_000)
    host._current_run_context = SimpleNamespace(
        name="太极炸鱼",
        username="角色甲",
        metadata={},
        state=SimpleNamespace(value="running"),
        progress_view=lambda: view_task,
    )
    host._refresh_current_progress_ui()
    assert widget._title_label.text() == "太极炸鱼 · 角色甲"
    assert host._status_bar.msg.startswith("太极炸鱼 · 角色甲 · ")

    view_prep = ProgressView(mode="none", elapsed_ms=5_000)
    host._current_run_context = SimpleNamespace(
        name="用户准备 · 角色甲",
        username="角色甲",
        metadata={},
        state=SimpleNamespace(value="running"),
        progress_view=lambda: view_prep,
    )
    host._refresh_current_progress_ui()
    assert widget._title_label.text() == "用户准备 · 角色甲"
    assert host._status_bar.msg.startswith("用户准备 · 角色甲 · ")


class TestActiveClockAndPauseExclusion:
    def test_active_clock_multi_and_overlapping_pauses(self) -> None:
        from lvjiang.core.timing import ActiveClock

        now = [100.0]
        clock = ActiveClock(clock=lambda: now[0])
        assert clock.active_time() == pytest.approx(100.0)
        assert not clock.is_paused

        # 第一次暂停 10 分钟（600s）
        clock.begin_pause("pause_event", now=110.0)
        clock.begin_pause("pause_event", now=120.0)  # 同源幂等
        now[0] = 300.0
        assert clock.is_paused
        assert clock.active_time() == pytest.approx(110.0)

        # 重叠交互弹窗，不重复扣除
        with clock.paused("ui_dialog"):
            now[0] = 500.0
            assert clock.active_time() == pytest.approx(110.0)

        # ui_dialog 结束但 pause_event 仍在，保持冻结
        now[0] = 710.0
        assert clock.is_paused
        assert clock.active_time() == pytest.approx(110.0)

        # 恢复后从 110.0 平滑继续
        clock.end_pause("pause_event", now=710.0)
        assert not clock.is_paused
        assert clock.paused_seconds() == pytest.approx(600.0)
        assert clock.active_time() == pytest.approx(110.0)

        now[0] = 720.0
        assert clock.active_time() == pytest.approx(120.0)

    def test_explicit_eta_and_drift_ignore_10min_pause(self) -> None:
        from lvjiang.core.timing import ActiveClock

        now = [100.0]
        clock = ActiveClock(clock=lambda: now[0])
        engine = WorkflowEngine(
            capture=None, ocr=None, input_ctrl=None, layout=None, active_clock=clock,
        )
        engine._provides = frozenset({"progress"})

        # t=100: 确立 total=10
        engine.report_progress(current=0, total=10, stage="炸鱼")
        # 跑 1 轮耗 10s
        now[0] = 110.0
        engine.report_progress(current=1, total=10, stage="炸鱼")

        # 暂停 10 分钟 (600s)
        clock.begin_pause("pause_event", now=115.0)
        now[0] = 400.0
        view_paused = build_progress_view(
            provides_progress=True,
            started_monotonic=100.0,
            now_monotonic=clock.active_time(),
            progress=engine.latest_progress,
            paused=True,
        )
        # 暂停期间 elapsed=15s, drift=5s -> 90s - 5s = 85s，不因 paused=True 往回跳
        assert view_paused.elapsed_ms == 15_000
        assert view_paused.eta_ms == 85_000

        # 恢复后继续跑第 2 轮（又实际跑了 5s）
        clock.end_pause("pause_event", now=715.0)
        now[0] = 720.0
        engine.report_progress(current=2, total=10, stage="炸鱼")
        view_resumed = build_progress_view(
            provides_progress=True,
            started_monotonic=100.0,
            now_monotonic=clock.active_time(),
            progress=engine.latest_progress,
            paused=False,
        )
        assert view_resumed.elapsed_ms == 20_000
        # 2 轮共实际耗时 20s -> 每轮 10s -> 剩 8 轮 = 80s（绝不会拉爆成数千秒）
        assert view_resumed.eta_ms == 80_000

    def test_historical_progress_no_jump_across_pause_and_late_batch_clock(self) -> None:
        from types import SimpleNamespace

        from lvjiang.core.timing import ActiveClock
        from lvjiang.runtime.batch.models import BatchContext, BatchRunSpec, BatchScript
        from lvjiang.runtime.batch.scheduler import BatchScheduler
        from lvjiang.runtime.ondevice.task_runner import _TaskState
        from lvjiang.ui.main.execution_runs import ExecutionRunContext, RunState

        now = [100.0]
        clock = ActiveClock(clock=lambda: now[0])
        est = DurationEstimate(estimated_ms=100_000, sample_count=100)

        # 1. ExecutionRunContext 历史估算在暂停恢复后不跳变
        ctx = ExecutionRunContext(
            task_run_id="r1",
            target_id="t1",
            target_snapshot=SimpleNamespace(id="t1", display_name="目标1"),
            name="任务",
            username="角色甲",
            state=RunState.RUNNING,
            progress_provides=frozenset(),
            progress_started_monotonic=clock.active_time(),
            progress_estimate=est,
            active_clock=clock,
        )
        now[0] = 120.0
        clock.begin_pause("pause_event")
        ctx.state = RunState.PAUSED
        now[0] = 720.0
        v_paused = ctx.progress_view()
        assert v_paused.elapsed_ms == 20_000
        assert v_paused.ratio == pytest.approx(0.20)
        assert v_paused.paused is True

        clock.end_pause("pause_event")
        ctx.state = RunState.RUNNING
        now[0] = 730.0
        v_resumed = ctx.progress_view()
        assert v_resumed.elapsed_ms == 30_000
        assert v_resumed.ratio == pytest.approx(0.30)
        assert v_resumed.overtime_ms == 0

        # 2. BatchScheduler 在构造后才绑定 ctx.active_clock（模拟 Android batch）
        b_ctx = BatchContext(capture=None, ocr=None, input_ctrl=None, layout=None)
        spec = BatchRunSpec(
            group_id="g1",
            name="测试组",
            entries=["角色甲"],
            scripts=[BatchScript(id="s1", name="脚本1")],
        )
        scheduler = BatchScheduler(
            spec,
            b_ctx,
            SimpleNamespace(_users_dir=Path(".")),
            lambda: False,
        )
        b_ctx.active_clock = clock
        scheduler._active_task_progress = {
            "round_number": 1,
            "run_idx": 0,
            "script_id": "s1",
            "script_name": "脚本1",
            "provides_progress": False,
            "started_monotonic": clock.active_time(),
            "estimate": est,
            "latest_progress": None,
        }
        now[0] = 740.0
        _, _, _, _, b_view = scheduler.current_task_progress()
        assert b_view.elapsed_ms == 10_000
        assert b_view.ratio == pytest.approx(0.10)
        clock.begin_pause("pause_event")
        now[0] = 840.0
        _, _, _, _, b_paused = scheduler.current_task_progress()
        assert b_paused.elapsed_ms == 10_000
        assert b_paused.paused is True
        clock.end_pause("pause_event")
        now[0] = 850.0
        _, _, _, _, b_resumed = scheduler.current_task_progress()
        assert b_resumed.elapsed_ms == 20_000
        assert b_resumed.ratio == pytest.approx(0.20)

        # 3. ondevice _TaskState 使用 active_clock，paused 时冻结 progress 与 elapsed
        st = _TaskState()
        st.begin("t1", "测试", "角色甲")
        st._active_clock = clock
        st._started_active = clock.active_time()
        st._progress_started_monotonic = clock.active_time()
        st._progress_estimate = est
        now[0] = 860.0
        clock.begin_pause("pause_gate")
        st._state = "paused"
        now[0] = 900.0
        snap = st.snapshot()
        assert snap["elapsed"] == pytest.approx(10.0)
        assert snap["progress"]["elapsed_ms"] == 10_000
        assert snap["progress"]["paused"] is True

    def test_blocking_ui_callback_greys_progress_and_excludes_wait(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from types import SimpleNamespace

        from lvjiang.core.timing import ActiveClock
        from lvjiang.ui.main import run_control
        from lvjiang.ui.main.execution_runs import ExecutionRunContext, RunState

        now = [100.0]
        clock = ActiveClock(clock=lambda: now[0])
        ctx = ExecutionRunContext(
            task_run_id="r1",
            target_id="t1",
            target_snapshot=SimpleNamespace(id="t1", display_name="目标1"),
            name="任务",
            username="角色甲",
            state=RunState.RUNNING,
            progress_provides=frozenset(),
            progress_started_monotonic=100.0,
            active_clock=clock,
        )
        observed: list[tuple[str, bool, bool]] = []

        class _FakeSignal:
            def emit(self, req: dict) -> None:
                view = ctx.progress_view()
                observed.append((req["action"], ctx.active_clock.is_paused, bool(view.paused)))
                now[0] += 60.0
                req["result"] = req["action"]
                req["done"].set()

        class _FakeHelper:
            def __init__(self, _host, **_kwargs) -> None:
                self.request = _FakeSignal()

        monkeypatch.setattr(run_control, "_UIHelper", _FakeHelper)
        host = SimpleNamespace(
            _current_run_context=ctx,
            _is_stopped=lambda: False,
            _ui_helper=None,
        )
        cb = run_control.RunControlMixin._create_ui_callback(host, ctx)

        for action in ("pause", "confirm", "choose", "input"):
            assert cb(action, message="m") == action
            assert not ctx.active_clock.is_paused
        assert observed == [
            ("pause", True, True),
            ("confirm", True, True),
            ("choose", True, True),
            ("input", True, True),
        ]
        # 四次各 60s 的阻塞交互弹窗全部被扣除
        assert ctx.progress_view().elapsed_ms == 0

        # notify / app_event 非阻塞不应置灰也不扣除耗时
        observed.clear()
        assert cb("notify", message="m") == "notify"
        assert ctx.progress_view().elapsed_ms == 60_000
        assert cb("app_event", event=None) == "app_event"
        assert ctx.progress_view().elapsed_ms == 120_000
        assert observed == [
            ("notify", False, False),
            ("app_event", False, False),
        ]

    def test_history_estimate_uses_active_duration_and_legacy_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from lvjiang.core.history.daily import TaskRunSession
        from lvjiang.core.timing import ActiveClock

        repo = TaskHistoryRepository(tmp_path / "hist.db")
        # 100 条包含超长暂停但实际仅 10s 的记录 -> 均值应为 10_000ms，不能被 610_000ms 拉高
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        for idx in range(100):
            started = base + timedelta(minutes=idx)
            finished = started + timedelta(milliseconds=610_000)
            repo.create_task_run(
                TaskRunRecord(
                    task_run_id=f"p_{idx}",
                    batch_run_id="",
                    username="u1",
                    task_id="fish",
                    task_name="炸鱼",
                    task_scope="daily",
                    source="single",
                    status="completed",
                    started_at=started.isoformat(),
                    finished_at=finished.isoformat(),
                    duration_ms=610_000,
                    active_duration_ms=10_000,
                    params={},
                    result_path="",
                    log_path="",
                    error_message="",
                    environment="desktop",
                )
            )
        est = repo.estimate_task_duration("fish", environment="desktop")
        assert est is not None
        assert est.estimated_ms == 10_000

        # 旧记录 active_duration_ms=None 时通过 COALESCE 回退 duration_ms
        for idx in range(100):
            started = base + timedelta(minutes=idx)
            finished = started + timedelta(milliseconds=25_000)
            repo.create_task_run(
                TaskRunRecord(
                    task_run_id=f"leg_{idx}",
                    batch_run_id="",
                    username="u1",
                    task_id="legacy_task",
                    task_name="旧任务",
                    task_scope="daily",
                    source="single",
                    status="completed",
                    started_at=started.isoformat(),
                    finished_at=finished.isoformat(),
                    duration_ms=25_000,
                    active_duration_ms=None,
                    params={},
                    result_path="",
                    log_path="",
                    error_message="",
                    environment="desktop",
                )
            )
        est_leg = repo.estimate_task_duration("legacy_task", environment="desktop")
        assert est_leg is not None
        assert est_leg.estimated_ms == 25_000

        # TaskRunSession 写入时同时记录 wall duration_ms 和 active_duration_ms
        now = [1000.0]
        monkeypatch.setattr("lvjiang.core.history.daily.time.monotonic", lambda: now[0])
        clock = ActiveClock(clock=lambda: now[0])
        sess = TaskRunSession(
            username="u1",
            task_id="t_sess",
            task_name="会话",
            task_scope="daily",
            params={},
            source="single",
            repository=repo,
            log_root=tmp_path / "logs",
            active_clock=clock,
        )
        now[0] = 1005.0
        clock.begin_pause("pause_event")
        now[0] = 1065.0
        clock.end_pause("pause_event")
        now[0] = 1070.0
        sess.finish(status="completed")
        saved = repo.get_task_run(sess.task_run_id)
        assert saved is not None
        assert saved.duration_ms == 70_000
        assert saved.active_duration_ms == 10_000

    def test_batch_report_renders_active_and_pause_durations(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from lvjiang.core.timing import ActiveClock
        from lvjiang.runtime.batch.report import BatchReport

        now = [100.0]
        monkeypatch.setattr("lvjiang.runtime.batch.report.time.monotonic", lambda: now[0])
        clock = ActiveClock(clock=lambda: now[0])

        report = BatchReport("测试组", [("s1", "炸鱼")], {}, total_rows=1, active_clock=clock)
        report.start_batch()
        report.start_entry("角色甲", "角色甲")
        report.start_script("s1", "炸鱼")
        now[0] = 110.0
        clock.begin_pause("pause_event")
        now[0] = 170.0
        clock.end_pause("pause_event")
        now[0] = 175.0
        report.end_script("成功")
        report.end_entry()
        report.end_batch()

        md = report.render()
        assert "实际运行 15.0s" in md
        assert "暂停 1m 00s" in md
        assert "（15.0s，总 1m 15s，暂停 1m 00s）" in md

    def test_daily_history_duration_cell_formatting(self) -> None:
        from lvjiang.ui.daily_history_dialog import DailyHistoryDialog

        rec_paused = TaskRunRecord(
            task_run_id="r1", batch_run_id="", username="u1", task_id="t1",
            task_name="炸鱼", task_scope="daily", source="single", status="completed",
            started_at="2026-01-01T00:00:00", finished_at="2026-01-01T00:10:15",
            duration_ms=615_000, active_duration_ms=15_000,
            params={}, result_path="", log_path="", error_message="",
        )
        cell, tip = DailyHistoryDialog._format_duration_cell(rec_paused)
        assert cell == "15.0 s（总 615.0 s）"
        assert "615.0 s" in tip
        assert "600.0 s" in tip

        rec_legacy = TaskRunRecord(
            task_run_id="r2", batch_run_id="", username="u1", task_id="t1",
            task_name="炸鱼", task_scope="daily", source="single", status="completed",
            started_at="2026-01-01T00:00:00", finished_at="2026-01-01T00:00:15",
            duration_ms=15_000, active_duration_ms=None,
            params={}, result_path="", log_path="", error_message="",
        )
        cell_leg, tip_leg = DailyHistoryDialog._format_duration_cell(rec_legacy)
        assert cell_leg == "15.0 s"
        assert tip_leg == "15.0 s"
