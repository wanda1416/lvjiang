"""系统内置函数测试

覆盖 _build_text / _save / _panel_rows / _panel_cols / _input / _check_env 的可测路径。
confirm / pause / notify 依赖平台原生弹窗，不纳入。
"""


import pytest

from lvjiang.core.input.base import InputBackendKind
from lvjiang.workflows.builtins import get_function
from lvjiang.workflows.engine.signals import WorkflowUserError
from lvjiang.workflows.grammar import parse_text
from tests.case_matrix import case_matrix
from tests.workflows.conftest import make_engine


def _fn(name):
    fn = get_function(name)
    assert fn is not None, f"内置函数 {name} 未注册"
    return fn


class MockEngine:
    """模拟引擎"""
    def __init__(self, ui_callback=None, save_callback=None, panel_alignments=None,
                 run_env="desktop", unattended=False):
        self._ui_callback = ui_callback
        self._save_callback = save_callback
        self._panel_alignments = panel_alignments or {}
        self.run_env = run_env
        self.unattended = unattended


class TestUnattended:
    """无人值守标记：批量勾选无人值守 / CLI headless 时为真。"""

    def test_is_unattended_true(self):
        assert _fn("is_unattended")(MockEngine(unattended=True)) is True

    def test_is_unattended_false_by_default(self):
        assert _fn("is_unattended")(MockEngine()) is False

    def test_is_unattended_no_engine(self):
        # 引擎缺失（解析期静态求值）时保守为假：宁可有人值守走 pause，
        # 也不要在没人时误判成无人值守直接放弃任务。
        assert _fn("is_unattended")(None) is False


class TestIsExit:
    """协作式退出与硬停止查询。"""

    def test_is_exit_false_by_default(self):
        engine = make_engine()
        assert _fn("is_exit")(engine) is False

    def test_is_exit_true_on_soft_or_hard_stop(self):
        soft = make_engine(soft_stop_check=lambda: True)
        hard = make_engine(stop_check=lambda: True)
        assert _fn("is_exit")(soft) is True
        assert _fn("is_exit")(hard) is True

    def test_is_exit_no_engine(self):
        assert _fn("is_exit")(None) is False


class TestBuildText:
    """测试消息拼接辅助函数（通过 confirm 等间接测试，但 _build_text 是模块私有的）

    由于 _build_text 是私有的，我们通过调用公开函数的行为来验证。
    """
    def test_concat_via_confirm(self):
        """通过 confirm 验证消息拼接（使用 ui_callback 捕获参数）"""
        captured = {}

        def mock_callback(kind, message=""):
            captured["kind"] = kind
            captured["message"] = message
            return True

        engine = MockEngine(ui_callback=mock_callback)
        _fn("confirm")(engine, "消息", "额外1", "额外2")
        assert captured["kind"] == "confirm"
        # confirm 将 _build_text 结果传给 callback
        assert captured["message"] == "消息额外1 额外2"


class TestSave:
    def test_save_with_callback(self):
        """有 save_callback 时调用"""
        called = []
        engine = MockEngine(save_callback=lambda: called.append(True))
        _fn("save")(engine)
        assert called == [True]

    def test_save_without_callback(self):
        """无 save_callback 时不报错"""
        engine = MockEngine(save_callback=None)
        result = _fn("save")(engine)
        assert result == ""


class TestPanelRows:
    def test_with_alignment(self):
        """有 alignment 时返回行数"""
        cal = type("C", (), {"n_rows": 5, "n_cols": 3})()
        engine = MockEngine(panel_alignments={("scene1", "panel1"): cal})
        result = _fn("panel_rows")(engine, "scene1", "panel1")
        assert result == 5

    def test_without_alignment(self):
        """无 alignment 时返回 0"""
        engine = MockEngine(panel_alignments={})
        result = _fn("panel_rows")(engine, "scene1", "panel1")
        assert result == 0


class TestPanelCols:
    def test_with_alignment(self):
        """有 alignment 时返回列数"""
        cal = type("C", (), {"n_rows": 5, "n_cols": 3})()
        engine = MockEngine(panel_alignments={("scene1", "panel1"): cal})
        result = _fn("panel_cols")(engine, "scene1", "panel1")
        assert result == 3

    def test_without_alignment(self):
        """无 alignment 时返回 0"""
        engine = MockEngine(panel_alignments={})
        result = _fn("panel_cols")(engine, "scene1", "panel1")
        assert result == 0


class TestInput:


    def test_with_callback_returns_value(self):
        """有 ui_callback 时返回回调结果"""
        engine = MockEngine(ui_callback=lambda kind, prompt="": "用户输入")
        result = _fn("input")(engine, "请输入:")
        assert result == "用户输入"


class TestCheckEnv:
    @case_matrix("allowed", [["android"], "android"])
    def test_matching_env_returns_true(self, allowed):
        """允许列表和单个环境名均可匹配当前环境。"""
        engine = MockEngine(run_env="android")

        assert _fn("check_env")(engine, allowed) is True

    def test_mismatching_env_raises_workflow_user_error(self):
        """环境不匹配时抛出可由工作流引擎处理的用户错误。"""
        engine = MockEngine(run_env="android")

        with pytest.raises(
            WorkflowUserError,
            match=r"当前环境 'android' 不在允许列表 \['desktop'\]",
        ):
            _fn("check_env")(engine, ["desktop"])

    def test_env_reads_engine_snapshot(self):
        engine = MockEngine(run_env="android")

        assert _fn("env")(engine) == "android"
        assert _fn("env")(engine, "android") is True
        assert _fn("env")(engine, "desktop") is False


class TestInputBackendKind:
    @case_matrix(
        ("kind", "send", "post", "device"),
        [
            (InputBackendKind.SEND, True, False, False),
            (InputBackendKind.POST, False, True, False),
            (InputBackendKind.UNKNOWN, False, False, False),
            (InputBackendKind.ADB, False, False, True),
            (InputBackendKind.AGENT, False, False, True),
            (InputBackendKind.A11Y, False, False, True),
            (InputBackendKind.SHELL, False, False, True),
        ],
    )
    def test_send_post_device_use_abstract_backend_identity(
        self, kind, send, post, device,
    ):
        """三者互斥且完备：任一后端至多命中一个，设备端全部归 is_device。"""
        engine = MockEngine()
        engine._input = type("Backend", (), {"kind": kind})()

        assert _fn("is_send")(engine) is send
        assert _fn("is_post")(engine) is post
        assert _fn("is_device")(engine) is device
        assert sum((send, post, device)) <= 1

    def test_missing_engine_returns_false(self):
        assert _fn("is_send")(None) is False
        assert _fn("is_post")(None) is False
        assert _fn("is_device")(None) is False

    @case_matrix(
        ("kind", "expected"),
        [
            (InputBackendKind.SEND, 1),
            (InputBackendKind.POST, 0),
            (InputBackendKind.ADB, 0),
        ],
    )
    def test_is_send_is_safe_as_bare_dsl_condition(self, kind, expected):
        engine = make_engine()
        engine._input.kind = kind
        program = parse_text(
            "eval $hit = 0\n"
            "if is_send()\n"
            "    eval $hit = 1\n"
            "end\n"
        )

        engine._exec_body(program.body)

        assert engine.variables["hit"] == expected


class TestAppControllerTarget:
    @case_matrix(
        ("kind", "expected"),
        [
            (InputBackendKind.ADB, "android"),
            (InputBackendKind.AGENT, "android"),
            (InputBackendKind.A11Y, "android"),
            (InputBackendKind.SHELL, "android"),
            (InputBackendKind.SEND, "pc"),
            (InputBackendKind.POST, "pc"),
        ],
    )
    def test_controller_target_comes_from_input_backend(
        self, monkeypatch, kind, expected,
    ):
        from lvjiang.core import app_controller as app_module
        from lvjiang.workflows.builtins.system import _apps

        captured = {}

        class Controller:
            def __init__(self, *args, **kwargs):
                captured.update(kwargs)

        monkeypatch.setattr(app_module, "AppController", Controller)
        engine = make_engine()
        engine._input.kind = kind

        assert isinstance(_apps(engine), Controller)
        assert captured["target_platform"] == expected

    def test_unknown_backend_does_not_guess_from_env_or_connection(self, monkeypatch):
        from lvjiang.core import app_controller as app_module
        from lvjiang.workflows.builtins.system import _apps

        monkeypatch.setattr(app_module, "_active_connection_platform", "android")
        engine = make_engine(run_env="android")
        engine._input.kind = InputBackendKind.UNKNOWN

        with pytest.raises(WorkflowUserError, match="输入后端类型未知"):
            _apps(engine)


class TestIsDeviceInDsl:
    """is_device 作为 DSL 裸条件的行为，以及与 env / is_send 的区别。"""

    @case_matrix(
        ("kind", "expected"),
        [
            (InputBackendKind.ADB, 1),
            (InputBackendKind.A11Y, 1),
            (InputBackendKind.SHELL, 1),
            (InputBackendKind.AGENT, 1),
            (InputBackendKind.SEND, 0),
            (InputBackendKind.POST, 0),
            (InputBackendKind.UNKNOWN, 0),
        ],
    )
    def test_bare_condition(self, kind, expected):
        engine = make_engine()
        engine._input.kind = kind
        program = parse_text(
            "eval $hit = 0\n"
            "if is_device()\n"
            "    eval $hit = 1\n"
            "end\n"
        )

        engine._exec_body(program.body)

        assert engine.variables["hit"] == expected

    def test_orthogonal_to_env(self):
        """env 问的是配置的工作环境，is_device 问的是指令打给谁。

        桌面环境下也可能挂着 ADB 后端（PC 连手机跑），两者不能互相替代。
        """
        engine = make_engine(run_env="desktop")
        engine._input.kind = InputBackendKind.ADB
        program = parse_text(
            "eval $env_desktop = env(\"desktop\")\n"
            "eval $on_device = is_device()\n"
        )

        engine._exec_body(program.body)

        assert engine.variables["env_desktop"] is True
        assert engine.variables["on_device"] is True
