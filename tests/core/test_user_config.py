"""用户配置加载链与保存函数测试

覆盖链路：
- 代码默认值 ← session.json（settings 节点）
- 代码默认值 ← app.yaml（input_simulation/delay_params，经 core.config 合并）

保存函数：
- save_settings 写 session.json/settings；save_reference_grid 写 interface.json/ui_state/reference_manager/grid
- save_app_config（经 core.config 写入 app.yaml）
"""

import json

import pytest

from lvjiang.core.config import (
    load_user_config,
    save_app_config,
    save_reference_grid,
    save_settings,
)
from lvjiang.core.config.interface import reset_interface_store
from lvjiang.core.config.session import reset_session_store


@pytest.fixture
def session_env(tmp_path, monkeypatch):
    """隔离的 session 环境：monkeypatch SESSION_PATH 并重置单例"""
    from lvjiang import constants
    session_path = tmp_path / "session.json"
    monkeypatch.setattr(constants, "SESSION_PATH", session_path)
    reset_session_store()
    reset_interface_store()
    yield session_path
    reset_session_store()
    reset_interface_store()


class TestLoadUserConfig:
    def test_advanced_recovery_settings_roundtrip_without_changing_running_snapshot(self, session_env, monkeypatch):
        monkeypatch.setattr("lvjiang.core.config.load_app_config", lambda: {})
        save_settings({"android_recovery": {"agent_attempts": 4, "adb_attempts": 2,
                                           "retry_interval": 1.5, "allow_adb_fallback": False,
                                           "auto_start_shizuku": True}})
        running = load_user_config().android_recovery
        assert (running.agent_attempts, running.adb_attempts, running.retry_interval) == (4, 2, 1.5)
        assert not running.allow_adb_fallback
        assert running.auto_start_shizuku is True
        # 同一节点整份重写（对话框每次保存都写全部字段）后仍可读回
        save_settings({"android_recovery": {"agent_attempts": 3, "adb_attempts": 3,
                                            "retry_interval": 2.0, "allow_adb_fallback": True,
                                            "auto_start_shizuku": True}})
        reloaded = load_user_config().android_recovery
        assert reloaded.agent_attempts == 3
        assert reloaded.auto_start_shizuku is True
        assert running.gesture_cancel_retry is False
        assert running.gesture_cancel_attempts == 3
        assert running.gesture_cancel_interval == "step_interval"
        # 启动时固定的快照不随后续落盘变化
        assert running.agent_attempts == 4

    def test_recovery_attempt_defaults_and_stream_attempts_roundtrip(self, session_env, monkeypatch):
        """建立流式传输次数与代理/ADB 重连次数都默认 5 次，且可保存并钳制。

        回归点：默认值被改小会让断连恢复窗口变短（自动恢复还没试完就进人工），
        新字段漏进 clamp 则会让越界值变成"永不放弃"的重试预算。
        """
        monkeypatch.setattr("lvjiang.core.config.load_app_config", lambda: {})
        policy = load_user_config().android_recovery
        assert (policy.stream_attempts, policy.agent_attempts,
                policy.adb_attempts) == (5, 5, 5)

        save_settings({"android_recovery": {"stream_attempts": 9}})
        assert load_user_config().android_recovery.stream_attempts == 9

        save_settings({"android_recovery": {"stream_attempts": 99}})
        assert load_user_config().android_recovery.stream_attempts == 10

    def test_defaults_without_files(self, session_env, monkeypatch):
        """无任何配置文件时使用代码默认值"""
        monkeypatch.setattr(
            "lvjiang.core.config.load_app_config", lambda: {})
        config = load_user_config()
        assert config.theme == "light"
        assert config.android_capture_method == "scrcpy"
        assert config.android_input_method == "adb"
        assert config.desktop_background_input is True
        assert config.desktop_window_title == ""
        assert config.input_sim.click_random_offset == 3
        assert config.delay_params == {}
        assert config.android_apps == {}
        assert config.hotkeys.start == "F9"
        assert config.hotkeys.stop == "F10"
        assert config.hotkeys.pause == "F11"
        assert config.hotkeys.record == "F12"
        assert config.font_sizes.user_overview == 0
        assert config.font_sizes.user_info == 0

    def test_hotkeys_only_allow_f8_through_f12(self, session_env, monkeypatch):
        """F1~F7 归菜单与插件，全局热键越界一律按动作回退默认。"""
        monkeypatch.setattr(
            "lvjiang.core.config.load_app_config", lambda: {})
        session_env.write_text(json.dumps({
            "settings": {"hotkeys": {
                "start": "F1", "pause": "F6", "stop": "F10", "record": "F7",
            }}
        }), encoding="utf-8")
        reset_session_store()

        config = load_user_config()

        assert config.hotkeys.start == "F9"
        assert config.hotkeys.pause == "F11"
        assert config.hotkeys.stop == "F10"
        assert config.hotkeys.record == "F12"

    def test_duplicate_hotkeys_fall_back_as_a_complete_set(
            self, session_env, monkeypatch):
        """手工配置的重复键不能在监听字典中覆盖其他动作。"""
        monkeypatch.setattr(
            "lvjiang.core.config.load_app_config", lambda: {})
        session_env.write_text(json.dumps({
            "settings": {"hotkeys": {
                "start": "F9", "pause": "F9", "stop": "F11", "record": "F12",
            }}
        }), encoding="utf-8")
        reset_session_store()

        config = load_user_config()

        assert config.hotkeys.start == "F9"
        assert config.hotkeys.pause == "F11"
        assert config.hotkeys.stop == "F10"
        assert config.hotkeys.record == "F12"

    def test_session_settings_override(self, session_env, monkeypatch):
        """session.json 的 settings 节点覆盖基础配置"""
        monkeypatch.setattr(
            "lvjiang.core.config.load_app_config", lambda: {})
        session_env.write_text(json.dumps({
            "settings": {
                "android_capture_method": "screencap",
                "android_input_method": "device_gesture",
                "desktop_window_title": "手机投屏",
                "theme": "dark",
                "font_sizes": {"user_overview": 13, "user_info": 15},
            }
        }), encoding="utf-8")
        reset_session_store()
        config = load_user_config()
        assert config.android_capture_method == "screencap"
        assert config.android_input_method == "device_gesture"
        assert config.desktop_window_title == "手机投屏"
        assert config.theme == "dark"
        assert config.desktop_background_input is True  # 未配置项保持默认
        assert config.font_sizes.user_overview == 13
        assert config.font_sizes.user_info == 15

    def test_theme_accepts_paper_and_falls_back_on_invalid(
            self, session_env, monkeypatch):
        """theme 支持 light / paper / dark，非法值回退为 light。"""
        monkeypatch.setattr(
            "lvjiang.core.config.load_app_config", lambda: {})
        session_env.write_text(json.dumps({
            "settings": {"theme": "paper"}
        }), encoding="utf-8")
        reset_session_store()
        assert load_user_config().theme == "paper"

        session_env.write_text(json.dumps({
            "settings": {"theme": "unknown"}
        }), encoding="utf-8")
        reset_session_store()
        assert load_user_config().theme == "light"

    def test_user_config_accepts_every_registered_theme(
            self, session_env, monkeypatch):
        """配置层合法主题集合与 theme.THEMES 保持一致，防止增删主题后漂移。"""
        from lvjiang.ui.widgets.theme import THEMES

        monkeypatch.setattr(
            "lvjiang.core.config.load_app_config", lambda: {})
        for theme_key in THEMES:
            session_env.write_text(json.dumps({
                "settings": {"theme": theme_key}
            }), encoding="utf-8")
            reset_session_store()
            assert load_user_config().theme == theme_key

    def test_invalid_font_sizes_fall_back_to_system_default(
            self, session_env, monkeypatch):
        monkeypatch.setattr(
            "lvjiang.core.config.load_app_config", lambda: {})
        session_env.write_text(json.dumps({
            "settings": {
                "font_sizes": {"user_overview": 7, "user_info": 99},
            }
        }), encoding="utf-8")
        reset_session_store()

        config = load_user_config()

        assert config.font_sizes.user_overview == 0
        assert config.font_sizes.user_info == 0

    def test_app_yaml_input_sim_override(self, session_env, monkeypatch):
        """app.yaml 的 input_simulation 节点覆盖输入模拟默认值"""
        monkeypatch.setattr(
            "lvjiang.core.config.load_app_config", lambda: {
                "input_simulation": {
                    "click_random_offset": 9,
                    "before_click_wait": [0.5, 0.9],
                },
            })
        config = load_user_config()
        assert config.input_sim.click_random_offset == 9
        assert config.input_sim.before_click_wait == (0.5, 0.9)
        assert config.input_sim.region_jitter_ratio == 0.25  # 未配置项保持默认

    def test_app_yaml_delay_params_override(self, session_env, monkeypatch):
        """app.yaml 的 delay_params 节点加载为 DelayParam 字典"""
        monkeypatch.setattr(
            "lvjiang.core.config.load_app_config", lambda: {
                "delay_params": {
                    "step_interval": {"label": "步骤间等待", "range": [1.0, 1.2]},
                    "my_wait": {"label": "自定义等待", "range": [1.5, 2.5]},
                },
            })
        config = load_user_config()
        assert config.delay_params["step_interval"].range == (1.0, 1.2)
        assert config.delay_params["my_wait"].label == "自定义等待"
        assert config.delay_params["my_wait"].range == (1.5, 2.5)

    def test_old_app_yaml_key_is_diagnosed_not_loaded(self, session_env, monkeypatch):
        messages = []
        monkeypatch.setattr("lvjiang.core.config.logger.warning", messages.append)
        monkeypatch.setattr(
            "lvjiang.core.config.load_app_config", lambda: {
                "android_apps": {
                    "game": {
                        "package": "com.example.game",
                        "activity": ".MainActivity",
                        "orientation": "landscape",
                    },
                },
            })

        config = load_user_config()

        assert "game" not in config.android_apps
        assert any("顶层 android_apps" in message for message in messages)

    def test_app_registry_supports_android_and_windows_bindings(
            self, session_env, monkeypatch):
        monkeypatch.setattr(
            "lvjiang.core.config.load_app_config", lambda: {
                "apps": {
                    "game": {
                        "android": {
                            "package": "com.example.game",
                            "activity": ".MainActivity",
                            "orientation": "landscape",
                        },
                        "windows": {
                            "executable": r"C:\\Games\\game.exe",
                            "window_title": "Example Game",
                        },
                    },
                },
            })

        app = load_user_config().android_apps["game"]

        assert app.package == "com.example.game"
        assert app.executable == r"C:\\Games\\game.exe"
        assert app.window_title == "Example Game"
        assert app.platform == "both"


class TestSaveSessionNodes:
    def test_save_settings_preserves_other_fields(self, session_env):
        """save_settings 只更新 settings 节点，保留其他字段"""
        session_env.write_text(json.dumps({"actives": {"user": "张三"}, "ui_state": {"a": 1}}),
                               encoding="utf-8")
        reset_session_store()
        save_settings({"android_capture_method": "screencap"})
        data = json.loads(session_env.read_text(encoding="utf-8"))
        assert data["settings"] == {"android_capture_method": "screencap"}
        assert data["actives"] == {"user": "张三"}
        assert data["ui_state"] == {"a": 1}

    def test_save_reference_grid_creates_file(self, session_env):
        """网格写入界面状态，保存时保留同页窗口大小。"""
        grid = {"rows": 2, "cols": 3, "gap": 1, "height": 80, "width": 90}
        from lvjiang.core.config import load_reference_grid, update_ui_page_state
        update_ui_page_state("reference_manager", {"size": [900, 600]})
        save_reference_grid(grid)
        data = json.loads(session_env.with_name("interface.json").read_text(encoding="utf-8"))
        assert data["ui_state"]["reference_manager"] == {"size": [900, 600], "grid": grid}
        assert load_reference_grid() == grid
        assert not session_env.exists()

class TestSaveAppConfig:
    INPUT_SIM = {"before_click_wait": [0.1, 0.3], "click_random_offset": 5,
                 "region_jitter_ratio": 0.2, "after_click_wait": [0.1, 0.2],
                 "mouse_move_duration": [0.3, 0.6]}
    DELAY_PARAMS = {"my_wait": {"label": "自定义", "range": [1.0, 2.0]}}

    def test_save_writes_via_resolver(self, session_env, monkeypatch):
        """save_app_config 经 core.config 写入，且可被重新加载"""
        captured = {}

        def fake_save_merged(self, rel, data):
            captured["rel"] = rel
            captured["data"] = data

        monkeypatch.setattr(
            "lvjiang.core.config.load_app_config", lambda: {
                "input_simulation": self.INPUT_SIM,
                "delay_params": self.DELAY_PARAMS,
            })
        monkeypatch.setattr(
            "lvjiang.core.config.resolver.get_root_resolver",
            lambda: type("R", (), {"save_merged": fake_save_merged})())

        save_app_config(self.INPUT_SIM, self.DELAY_PARAMS)
        assert captured["rel"] == "app.yaml"
        assert captured["data"]["input_simulation"] == self.INPUT_SIM
        assert captured["data"]["delay_params"] == self.DELAY_PARAMS

        # 重新加载验证 round-trip
        config = load_user_config()
        assert config.input_sim.click_random_offset == 5
        assert config.input_sim.region_jitter_ratio == 0.2
        assert config.delay_params["my_wait"].range == (1.0, 2.0)
