"""通用批量生命周期工作流的行为回归。

条目准备按参数选择登录页恢复：已经在登录页就直接登录、进程不在时启动、
进程仍在但不在登录页时重启。

启动后不等稳定帧——登录页背景动画常驻，根本不存在稳定帧；启动页
通过游戏 logo 判定，返回按钮只用来点击。
"""

from pathlib import Path

import pytest

from lvjiang.core.config import load_user_config
from lvjiang.core.layout.manager import load_layout_by_key
from lvjiang.core.paths import get_config_system_dir
from lvjiang.workflows.engine.signals import _ReturnSignal
from lvjiang.workflows.grammar import parse_text
from lvjiang.workflows.metadata import parse_metadata_file
from tests.workflows.conftest import make_engine

_BATCH_DIR: Path = get_config_system_dir() / "workflows" / "batch"
_PREPARE = _BATCH_DIR / "prepare_item.wf"
_LOGIN = get_config_system_dir() / "workflows" / "subcall" / "login.wf"
_FINISH = _BATCH_DIR / "finish_item.wf"

# 角色选择由 login.wf 的专项用例覆盖；这里保留真实的准备与恢复过程。
_STUB_SELECT_ROLE = (
    'def select_role($index, $role, $state, $skip_online, $max_wait)\n'
    '    return {"status": "success", "message": "", "state": $state}\n'
    'end\n'
)
_STUB_EXIT_TO_LOGIN = (
    'def exit_to_login()\n'
    '    mark_exit()\n'
    'end\n'
)


class _Device:
    """记录对客户端进程和画面的全部动作。"""

    def __init__(self, *, app_running: bool, startup_back=True,
                 in_login_page: bool = False, manual_recovery: bool = True):
        self.app_running = app_running
        self.startup_back = startup_back
        self.in_login_page = in_login_page
        self.manual_recovery = manual_recovery
        self.started = False
        self.calls: list[tuple] = []
        self.waits: list[float] = []

    def install(self, engine) -> None:
        workflow = engine._ensure_workflow()
        passthrough = workflow.call_function

        def call_function(name, args, engine=None):
            self.calls.append((name, *args))
            if name == "app_is_running":
                return self.app_running
            if name in ("app_start", "app_stop"):
                self.app_running = name == "app_start"
                if name == "app_start":
                    self.started = True
                return True
            if name in ("mark_exit", "pause"):
                if name == "pause" and self.manual_recovery:
                    self.in_login_page = True  # 模拟用户手动回到登录主页
                return None
            return passthrough(name, args, engine=engine)

        workflow.call_function = call_function
        workflow.match_region_templates = self._match_templates
        workflow.click_region = self._click
        workflow.ocr_scene_by = self._ocr
        workflow.wait_seconds = lambda seconds: self.waits.append(seconds)

    def _click(self, scene, key, **kwargs):
        self.calls.append(("click", scene, key))
        if (scene, key) == ("game_login_page", "back"):
            self.in_login_page = True

    def _ocr(self, scene, keys, value, mode, **kwargs):
        if self.in_login_page and (scene, "switch_role") in [
                (scene, key) for key in keys]:
            return "选择角色"
        return ""

    def _match_templates(self, regions, **kwargs):
        self.calls.append(("scan_image", tuple(r.key for r in regions)))
        if not self.startup_back or not self.started or self.in_login_page:
            return {}
        return {region.key: {"score": 0.9} for region in regions}

    def names(self) -> list:
        """只保留会改变现场的动作，忽略 log/日志类调用。"""
        watched = {
            "app_is_running", "app_start", "app_stop",
            "pause", "click", "scan_image",
        }
        return [call[0] for call in self.calls if call[0] in watched]


def _run_prepare(device: _Device, *, restart_app: bool) -> dict:
    """执行通用 prepare_item.wf，返回它的批量生命周期协议字典。"""
    program = parse_text(_PREPARE.read_text(encoding="utf-8"))
    engine = make_engine(
        layout=load_layout_by_key("android"),
        delay_params=load_user_config().delay_params,
        run_env="android",
    )
    device.install(engine)
    engine._procs = dict(program.procs)
    login_program = parse_text(_LOGIN.read_text(encoding="utf-8"))
    engine._procs.update(dict(login_program.procs))
    engine._procs["select_role"] = parse_text(_STUB_SELECT_ROLE).procs[
        "select_role"]
    engine.user_attributes_snapshot = {"u1": {
        "account": "acc", "role": "role", "role_index": "1", "tail": "1234",
    }}
    engine.variables = {
        "batch_users": ["u1"], "batch_index": 0,
        "batch_state": {"account": "acc"},
        "skip_online_role": True, "online_role_max_wait": 0,
        "allow_restart_app": restart_app,
    }
    try:
        engine._exec_body(program.body)
    except _ReturnSignal as signal:
        return signal.value
    raise AssertionError("条目准备必须返回批量生命周期协议字典")


def _run_finish(
    device: _Device,
    *,
    stop_app: bool,
    stop_app_timeout: float | None = None,
) -> dict:
    """执行 finish_item.wf，用桩记录默认退出分支。"""
    program = parse_text(_FINISH.read_text(encoding="utf-8"))
    engine = make_engine(
        layout=load_layout_by_key("android"),
        delay_params=load_user_config().delay_params,
        run_env="android",
    )
    device.install(engine)
    engine._procs = dict(program.procs)
    engine._procs["exit_to_login"] = parse_text(
        _STUB_EXIT_TO_LOGIN).procs["exit_to_login"]
    engine.variables = {"batch_state": {}, "stop_app": stop_app}
    if stop_app_timeout is not None:
        engine.variables["stop_app_timeout"] = stop_app_timeout
    try:
        engine._exec_body(program.body)
    except _ReturnSignal as signal:
        return signal.value
    raise AssertionError("条目收尾必须返回批量生命周期协议字典")


def test_login_page_skips_client_process_operations():
    """已经在登录页：不查询进程，也不重启客户端。"""
    device = _Device(
        app_running=True, in_login_page=True)
    result = _run_prepare(device, restart_app=True)

    assert result["status"] == "success"
    assert device.names() == []


def test_prepare_keeps_legacy_manual_recovery_when_restart_is_disabled():
    device = _Device(app_running=True)

    result = _run_prepare(device, restart_app=False)

    assert result["status"] == "success"
    assert device.names() == ["scan_image", "pause"]


def test_stopped_client_is_started_then_returned_to_login_page():
    """客户端不在：启动后识别 logo，点击返回并确认登录主页。"""
    device = _Device(app_running=False)
    result = _run_prepare(device, restart_app=True)

    assert result["status"] == "success"
    assert device.names() == [
        "scan_image", "app_is_running", "app_start",
        "scan_image", "click",
    ]
    assert ("click", "game_login_page", "back") in device.calls
    assert ("scan_image", ("yysls_logo",)) in device.calls


def test_running_client_outside_login_page_is_restarted():
    """进程存在不代表在登录页；其他页面必须重启以恢复确定的登录现场。"""
    device = _Device(app_running=True)
    result = _run_prepare(device, restart_app=True)

    assert result["status"] == "success"
    assert device.names() == [
        "scan_image", "app_is_running", "app_stop",
        "app_start", "scan_image", "click",
    ]


def test_startup_logo_never_appears_falls_back_to_manual():
    """一直找不到启动页 logo 时必须停下来求助，不得盲点返回。"""
    device = _Device(
        app_running=False, startup_back=False,
        manual_recovery=False)
    result = _run_prepare(device, restart_app=True)

    assert result["status"] == "failed"
    assert "pause" in device.names()
    assert ("click", "game_login_page", "back") not in device.calls


def test_finish_item_defaults_to_exit_to_login():
    device = _Device(app_running=True)
    result = _run_finish(device, stop_app=False)

    assert ("mark_exit",) in device.calls
    assert "app_stop" not in device.names()
    assert device.waits == []
    assert result["state"]["page_state"] == 1
    assert result["state"]["role"] == ""


def test_finish_item_can_stop_app_instead_of_exiting():
    device = _Device(app_running=True)
    result = _run_finish(device, stop_app=True, stop_app_timeout=3)

    assert ("mark_exit",) not in device.calls
    assert device.names() == ["app_stop"]
    assert ("app_stop", "yyslscn", 15.0) in device.calls
    assert device.waits == [3.0]
    assert result["state"]["page_state"] == 0
    assert result["state"]["role"] == ""


@pytest.mark.parametrize("path", [_PREPARE, _FINISH])
def test_declared_parameters_match_the_variables_used(path):
    """`#% parameters` 声明的名字必须和脚本里 `$name` 的用法对得上。

    运行时由批量层按名字注入，声明改名而正文没改（或反过来）不会报错，
    只会让参数静默变成 null —— 跳过策略直接失效且没有任何提示。
    """
    source = path.read_text(encoding="utf-8")
    declared = {
        item["name"] for item in parse_metadata_file(path).get("parameters") or []
    }
    for name in declared:
        assert f"${name}" in source, f"{path.name} 声明了 {name} 却没有使用"


def test_recovery_restart_updates_original_batch_state(monkeypatch):
    """未知页面重启后，选中的账号必须写回调度器原状态，供后续条目复用。"""
    engine = make_engine(run_env="desktop")
    program = parse_text((_BATCH_DIR / "recover_to_login.wf").read_text(encoding="utf-8"))
    engine._procs = {**program.procs, **parse_text(_LOGIN.read_text(encoding="utf-8")).procs}
    engine._procs.update(parse_text(
        'def is_in_login_page()\nreturn 0\nend\n'
        'def is_in_startup_page()\nreturn 0\nend\n'
        'def wait_for_switch_users_page()\nreturn 1\nend\n'
        'def select_account_and_login($tail, $max, $target)\nreturn 1\nend\n'
        'def leave_startup_page()\nreturn 1\nend\n').procs)
    state = {"account": "old_account", "role": "old_role", "page_state": 0}
    engine.variables.update({"batch_state": state, "batch_recover_username": "user"})
    engine.user_attributes_snapshot = {"user": {"account": "target_account", "tail": "1234"}}
    workflow = engine._ensure_workflow()
    original_call = workflow.call_function

    def call_function(name, args, engine=None):
        if name == "app_is_running":
            return False
        return original_call(name, args, engine=engine)

    monkeypatch.setattr(workflow, "call_function", call_function)
    actions = []
    monkeypatch.setattr(engine, "_exec_android_app", lambda node: actions.append(node.action))
    monkeypatch.setattr(engine, "_exec_screenshot", lambda **kwargs: None)
    with pytest.raises(_ReturnSignal) as returned:
        engine._exec_body(program.body)
    assert returned.value.value["status"] == "success"
    assert returned.value.value["state"] is state
    assert state == {"account": "target_account", "role": "", "page_state": 1}
    assert actions == ["start"]


def test_recovery_restart_falls_back_to_candidate_with_credentials(monkeypatch):
    """首位用户名缺少 account/tail 时，恢复 wf 自行顺延到 batch_recover_candidates 中首个可用用户。"""
    engine = make_engine(run_env="desktop")
    program = parse_text((_BATCH_DIR / "recover_to_login.wf").read_text(encoding="utf-8"))
    engine._procs = {**program.procs, **parse_text(_LOGIN.read_text(encoding="utf-8")).procs}
    engine._procs.update(parse_text(
        'def is_in_login_page()\nreturn 0\nend\n'
        'def is_in_startup_page()\nreturn 0\nend\n'
        'def wait_for_switch_users_page()\nreturn 1\nend\n'
        'def select_account_and_login($tail, $max, $target)\nreturn 1\nend\n'
        'def leave_startup_page()\nreturn 1\nend\n').procs)
    state = {"account": "", "role": "", "page_state": 0}
    engine.variables.update({
        "batch_state": state,
        "batch_recover_username": "u_empty",
        "batch_recover_candidates": ["u_empty", "u_valid"],
    })
    engine.user_attributes_snapshot = {
        "u_empty": {},
        "u_valid": {"account": "fallback_acc", "tail": "5678"},
    }
    workflow = engine._ensure_workflow()
    original_call = workflow.call_function

    def call_function(name, args, engine=None):
        if name == "app_is_running":
            return False
        return original_call(name, args, engine=engine)

    monkeypatch.setattr(workflow, "call_function", call_function)
    monkeypatch.setattr(engine, "_exec_android_app", lambda node: None)
    monkeypatch.setattr(engine, "_exec_screenshot", lambda **kwargs: None)
    with pytest.raises(_ReturnSignal) as returned:
        engine._exec_body(program.body)
    assert returned.value.value["status"] == "success"
    assert state == {"account": "fallback_acc", "role": "", "page_state": 1}


def test_prepare_item_prefers_batch_selected_username():
    """显式注入 $batch_selected_username 时优先使用它，避免属性模式下拿单元值当用户名。"""
    program = parse_text(_PREPARE.read_text(encoding="utf-8"))
    engine = make_engine(run_env="android")
    seen_users = []
    stub = parse_text(
        'def prepare_user($name, $state, $skip, $wait, $roll, $restart)\n'
        '    $state.login_user = $name\n'
        '    return {"status": "success", "state": $state}\n'
        'end\n'
    )
    engine._procs = dict(stub.procs)
    engine.variables = {
        "batch_users": ["acc_1"],
        "batch_index": 0,
        "batch_selected_username": "role_b",
        "batch_state": {},
        "skip_online_role": True,
        "online_role_max_wait": 0,
        "max_roll_account": 50,
        "allow_restart_app": False,
    }
    try:
        engine._exec_body(program.body)
        raise AssertionError("prepare_item.wf 必须 return 结果")
    except _ReturnSignal as signal:
        seen_users.append(signal.value["state"]["login_user"])
    assert seen_users == ["role_b"]


def _setup_restart_online_engine(
    monkeypatch,
    *,
    app_running: bool,
    initial_state: dict,
    users: dict,
):
    """构造带强杀重启 + 在线弹窗模拟的 DSL 引擎。"""
    from lvjiang.workflows.builtins import _registry

    engine = make_engine(run_env="android", layout=load_layout_by_key("android"))
    for name in ("subcall/login.wf", "subcall/page_detection.wf",
                 "subcall/navigation.wf", "batch/recover_to_login.wf"):
        engine._procs.update(parse_text((get_config_system_dir() / "workflows" / name).read_text(encoding="utf-8")).procs)
    engine.user_attributes_snapshot = users
    engine.variables["batch_state"] = initial_state

    screen = {"page": "in_game", "running": app_running, "online_seen": False}
    actions: list[str] = []

    def fake_running(*_args):
        return screen["running"]

    def fake_stop(*_args, **_kwargs):
        actions.append("app_stop")
        screen["running"] = False
        return True

    def fake_start(*_args, **_kwargs):
        actions.append("app_start")
        screen["running"] = True
        screen["page"] = "startup"
        return True

    fake_running._inject = None
    fake_stop._inject = None
    fake_start._inject = None
    monkeypatch.setitem(_registry._FUNCTION_REGISTRY, "app_is_running", fake_running)
    monkeypatch.setitem(_registry._FUNCTION_REGISTRY, "app_stop", fake_stop)
    monkeypatch.setitem(_registry._FUNCTION_REGISTRY, "app_start", fake_start)

    def app(node):
        actions.append("app_" + node.action)
        if node.action == "stop":
            screen["running"] = False
        elif node.action == "start":
            screen["running"] = True
            screen["page"] = "startup"

    def click(node):
        target = node.target
        key = target.panel if hasattr(target, "panel") else getattr(target, "entity", getattr(target, "name", ""))
        actions.append(key)
        if key == "back":
            screen["page"] = "base"
        elif key == "switch_user":
            screen["page"] = "users"
        elif key == "login":
            screen["page"] = "base"
        elif key == "switch_role":
            if not screen["online_seen"]:
                screen["page"] = "online"
                screen["online_seen"] = True
            else:
                screen["page"] = "roles"
        elif key == "confirm":
            screen["page"] = "roles"
        elif key == "cancel":
            screen["page"] = "base"
        elif key == "enter":
            screen["page"] = "main"

    def scan(node):
        page = screen["page"]
        keys = [field.value for field in node.fields]
        values = {
            "online_label": "账号内已有角色在线，是否下线并选择其他角色登录？" if page == "online" else "",
            "switch_role": "选择角色" if page == "base" else "",
            "enter": "进入游戏" if page == "roles" else "",
            "yysls_logo": "logo" if page == "startup" else "",
            "menu": "菜单" if page == "main" else "",
            "more_user": "更多用户" if page == "base" else "",
        }
        if node.by:
            engine.variables[node.target.name] = next((values.get(k, "") for k in keys if values.get(k)), "")
        else:
            engine.variables[node.target.name] = {k: values.get(k, "") for k in keys}

    def find(node):
        target_text = engine._resolve(node.by.target) if node.by else ""
        engine.variables[node.var_name] = f"matched:{target_text}"

    monkeypatch.setattr(engine, "_exec_android_app", app)
    monkeypatch.setattr(engine, "_exec_click", click)
    monkeypatch.setattr(engine, "_exec_scan", scan)
    monkeypatch.setattr(engine, "_exec_find", find)
    monkeypatch.setattr(engine, "_exec_wait", lambda node: None)
    monkeypatch.setattr(engine, "_exec_screenshot", lambda **kwargs: None)
    return engine, actions, initial_state, screen


def test_prepare_user_restart_same_account_forces_online_and_clears_flag(monkeypatch):
    """强杀重启后同账号选角自动确认顶下线，并在登录成功后清除强杀标记。"""
    users = {"u_a": {"account": "acc_a", "role": "r1", "role_index": 1, "tail": "1111"}}
    state = {"account": "acc_a", "role": "r1", "page_state": 2}
    engine, actions, state, _screen = _setup_restart_online_engine(
        monkeypatch, app_running=True, initial_state=state, users=users,
    )
    result = engine._run_proc(engine._procs["prepare_user"], ["u_a", state, True, 0, 10, True])[0]
    assert result["status"] == "success"
    assert "confirm" in actions and "cancel" not in actions
    assert "forced_offline_account" not in state
    assert state["page_state"] == 2
    assert state["role"] == "r1"


def test_prepare_user_restart_other_account_clears_flag_and_keeps_skip_online_policy(monkeypatch):
    """强杀 A 账号后切到 B 账号立即清除 A 的强杀标记，且遇到在线弹窗仍按正常策略取消跳过。"""
    users = {"u_b": {"account": "acc_b", "role": "r2", "role_index": 1, "tail": "2222"}}
    state = {"account": "acc_a", "role": "r1", "page_state": 2}
    engine, actions, state, _screen = _setup_restart_online_engine(
        monkeypatch, app_running=True, initial_state=state, users=users,
    )
    result = engine._run_proc(engine._procs["prepare_user"], ["u_b", state, True, 0, 10, True])[0]
    assert result["status"] == "skipped"
    assert "cancel" in actions and "confirm" not in actions
    assert "forced_offline_account" not in state


def test_prepare_user_unknown_account_does_not_force_online(monkeypatch):
    """强杀前原账号未知时（如外部遗留客户端），不记录强杀标记，也不顶下线。"""
    users = {"u_a": {"account": "acc_a", "role": "r1", "role_index": 1, "tail": "1111"}}
    state_unknown: dict = {}
    engine, actions, state_unknown, _screen = _setup_restart_online_engine(
        monkeypatch, app_running=True, initial_state=state_unknown, users=users,
    )
    res = engine._run_proc(engine._procs["prepare_user"], ["u_a", state_unknown, True, 0, 10, True])[0]
    assert res["status"] == "skipped"
    assert "cancel" in actions and "confirm" not in actions
    assert "forced_offline_account" not in state_unknown


def test_android_recover_pending_zero_does_not_forge_account_and_keeps_switch_account(monkeypatch):
    """Android batch_state 为空时经 recover_to_login(pending=0) 重启，绝不伪造 account 且后续仍走 switch_account。"""
    users = {"u_a": {"account": "acc_a", "role": "r1", "role_index": 1, "tail": "1111"}}
    state: dict = {}
    engine, actions, state, screen = _setup_restart_online_engine(
        monkeypatch, app_running=True, initial_state=state, users=users,
    )
    program = parse_text((_BATCH_DIR / "recover_to_login.wf").read_text(encoding="utf-8"))
    engine.variables.update({"batch_recover_username": "u_a", "batch_recover_pending": 0})
    with pytest.raises(_ReturnSignal) as ret:
        engine._exec_body(program.body)
    assert ret.value.value["status"] == "success"
    assert "account" not in state
    assert "forced_offline_account" not in state

    # 紧接着进入 prepare_user：因为 batch_state.account 为空，必须执行 switch_account
    actions.clear()
    screen["online_seen"] = False
    prep_res = engine._run_proc(engine._procs["prepare_user"], ["u_a", state, True, 0, 10, True])[0]
    assert prep_res["status"] == "skipped"
    assert "switch_user" in actions and "login" in actions
    assert "cancel" in actions and "confirm" not in actions


def test_android_recover_after_prepare_abort_records_target_account_and_clears_stale_account(monkeypatch):
    """Android prepare_item 切号后中断（page_state=1 且残留旧账号），恢复应记录目标账号并清空陈旧 account。"""
    users = {"u_b": {"account": "acc_b", "role": "r2", "role_index": 1, "tail": "2222"}}
    state = {"account": "acc_prev", "role": "", "page_state": 1}
    engine, actions, state, screen = _setup_restart_online_engine(
        monkeypatch, app_running=True, initial_state=state, users=users,
    )
    program = parse_text((_BATCH_DIR / "recover_to_login.wf").read_text(encoding="utf-8"))
    engine.variables.update({"batch_recover_username": "u_b", "batch_recover_pending": 0})
    with pytest.raises(_ReturnSignal) as ret:
        engine._exec_body(program.body)
    assert ret.value.value["status"] == "success"
    assert state["forced_offline_account"] == "acc_b"
    assert state["account"] == ""

    # 后续同账号再跑 prepare_user：先走 switch_account（切回 acc_b 不清标记），选角自动顶下线并清标记
    actions.clear()
    screen["online_seen"] = False
    prep_res = engine._run_proc(engine._procs["prepare_user"], ["u_b", state, True, 0, 10, True])[0]
    assert prep_res["status"] == "success"
    assert "switch_user" in actions and "login" in actions
    assert "confirm" in actions and "cancel" not in actions
    assert "forced_offline_account" not in state


def test_recover_to_login_forced_offline_flag_by_pending(monkeypatch):
    """recover_to_login.wf 在 pending=0 强杀后保留强杀标记；pending=1 重登后清除标记。"""
    from lvjiang.workflows.builtins import _registry

    users = {"u_a": {"account": "acc_a", "role": "r1", "role_index": 1, "tail": "1111"}}
    # 1. pending=0：强杀后停在登录主页，必须保留 forced_offline_account 供下一条目消费
    engine = make_engine(run_env="android", layout=load_layout_by_key("android"))
    program = parse_text((_BATCH_DIR / "recover_to_login.wf").read_text(encoding="utf-8"))
    engine._procs = {**program.procs, **parse_text(_LOGIN.read_text(encoding="utf-8")).procs}
    engine._procs.update(parse_text(
        'def is_in_login_page()\nreturn 0\nend\n'
        'def is_in_startup_page()\nreturn 0\nend\n'
        'def leave_startup_page()\nreturn 1\nend\n',
    ).procs)
    state = {"account": "acc_a", "role": "r1", "page_state": 2}
    engine.variables.update({"batch_state": state, "batch_recover_username": "u_a", "batch_recover_pending": 0})
    engine.user_attributes_snapshot = users

    def running_fn(*_a):
        return True

    def app_noop(*_a, **_kw):
        return True

    running_fn._inject = None
    app_noop._inject = None
    monkeypatch.setitem(_registry._FUNCTION_REGISTRY, "app_is_running", running_fn)
    monkeypatch.setitem(_registry._FUNCTION_REGISTRY, "app_stop", app_noop)
    monkeypatch.setitem(_registry._FUNCTION_REGISTRY, "app_start", app_noop)
    monkeypatch.setattr(engine, "_exec_android_app", lambda node: None)
    monkeypatch.setattr(engine, "_exec_screenshot", lambda **kwargs: None)
    with pytest.raises(_ReturnSignal) as ret0:
        engine._exec_body(program.body)
    assert ret0.value.value["status"] == "success"
    assert state["forced_offline_account"] == "acc_a"
    assert "forced_offline_at" not in state

    # 2. pending=1：阶段二重登主页成功后清除强杀标记
    engine2 = make_engine(run_env="android")
    engine2._procs = dict(engine._procs)
    engine2._procs.update(parse_text(
        'def relogin_current_role($u, $s)\nreturn 1\nend\n',
    ).procs)
    state2 = {"account": "acc_a", "role": "", "page_state": 1, "forced_offline_account": "acc_a"}
    engine2.variables.update({"batch_state": state2, "batch_recover_username": "u_a", "batch_recover_pending": 1})
    engine2.user_attributes_snapshot = users
    with pytest.raises(_ReturnSignal) as ret1:
        engine2._exec_body(program.body)
    assert ret1.value.value["status"] == "success"
    assert "forced_offline_account" not in state2


def test_finish_item_skips_exit_when_already_at_login_page():
    """已经在登录主页（page_state == 1）且 stop_app=False 时，finish_item 跳过 exit_to_login。"""
    program = parse_text(_FINISH.read_text(encoding="utf-8"))
    engine = make_engine(layout=load_layout_by_key("android"), delay_params=load_user_config().delay_params, run_env="android")
    device = _Device(app_running=True)
    device.install(engine)
    engine._procs = dict(program.procs)
    engine._procs["exit_to_login"] = parse_text(_STUB_EXIT_TO_LOGIN).procs["exit_to_login"]
    engine.variables = {"batch_state": {"page_state": 1, "role": "r1"}, "stop_app": False}
    with pytest.raises(_ReturnSignal) as signal:
        engine._exec_body(program.body)
    assert signal.value.value["status"] == "success"
    assert ("mark_exit",) not in device.calls
    assert signal.value.value["state"]["role"] == ""
