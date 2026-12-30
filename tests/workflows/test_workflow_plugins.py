"""工作流 `#% plugins` 插件依赖声明、UI 置灰提示、引擎/CLI 拦停与静态门禁测试。"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QBrush, QColor
from PyQt6.QtWidgets import QComboBox, QPushButton, QWidget

from lvjiang.runtime.task_cli import EXIT_ENVIRONMENT, CliError, RunRequest, execute
from lvjiang.ui.execution.feedback import ExecutionFeedback
from lvjiang.ui.execution.hotkeys import hotkey_label
from lvjiang.ui.main.plugin_runtime import PluginRuntime
from lvjiang.ui.main.run_control import RunControlMixin
from lvjiang.ui.main.run_selectors import _RunSelectorsMixin
from lvjiang.ui.widgets.button_styles import (
    _EXECUTION_BUTTON_COLORS,
    _EXECUTION_BUTTON_COLORS_DARK,
)
from lvjiang.ui.widgets.theme import get_theme_manager
from lvjiang.workflows.discovery import (
    format_missing_plugins_reason,
    missing_plugins,
    missing_plugins_for_script,
)
from lvjiang.workflows.engine.core import WorkflowEngine
from lvjiang.workflows.errors import WorkflowUserError
from lvjiang.workflows.metadata import (
    WorkflowMetadataError,
    build_flow_config,
    parse_metadata,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


# ─── 1. 元数据解析与校验 ─────────────────────────────────────


def test_parse_plugins_metadata_valid_and_deduped():
    meta = parse_metadata("#% id: demo\n#% plugins: [yysls, yysls_story, yysls]\n")
    assert meta["plugins"] == ["yysls", "yysls_story"]


@pytest.mark.parametrize(
    "raw",
    [
        "#% plugins: []\n",
        "#% plugins: yysls\n",
        "#% plugins: ['']\n",
        "#% plugins: ['123bad']\n",
        "#% plugins: ['bad plugin']\n",
    ],
)
def test_parse_plugins_metadata_rejects_invalid(raw: str):
    with pytest.raises(WorkflowMetadataError):
        parse_metadata(raw)


def test_build_flow_config_preserves_plugins(tmp_path: Path):
    wf = tmp_path / "dep.wf"
    wf.write_text("#% name: 测试依赖\n#% plugins: [yysls]\nsleep(1)\n", encoding="utf-8")
    cfg = build_flow_config(wf)
    assert cfg["plugins"] == ["yysls"]


# ─── 2. 缺插件判定、引擎与 CLI 拦停 ───────────────────────────


def test_missing_plugins_checks_registered_apps():
    with patch("lvjiang.workflows.discovery.get_loaded_plugin_ids", return_value=("yysls",)):
        assert missing_plugins(["yysls"]) == []
        assert missing_plugins(["yysls", "yysls_story"]) == ["yysls_story"]
        assert missing_plugins_for_script({"plugins": ["yysls_story"]}) == ["yysls_story"]


def test_engine_blocks_execution_when_plugin_missing(tmp_path: Path):
    wf = tmp_path / "need_plugin.wf"
    wf.write_text(
        "#% id: need_plugin\n"
        "#% name: 需要插件\n"
        "#% runnable: true\n"
        "#% plugins: [yysls]\n"
        "sleep(1)\n",
        encoding="utf-8",
    )
    engine = WorkflowEngine(capture=None, ocr=None, input_ctrl=None, layout=None)

    with patch("lvjiang.workflows.discovery.get_loaded_plugin_ids", return_value=()):
        with pytest.raises(WorkflowUserError) as exc_info:
            engine._load_and_validate(wf, enforce_run_env=True)
        assert "该任务依赖插件：yysls" in str(exc_info.value)

        # validate_only (enforce_run_env=False) 仍允许离线语法预检
        engine._load_and_validate(wf, enforce_run_env=False)

    with patch("lvjiang.workflows.discovery.get_loaded_plugin_ids", return_value=("yysls",)):
        engine._load_and_validate(wf, enforce_run_env=True)


def test_cli_blocks_execution_when_plugin_missing(tmp_path: Path):
    wf = tmp_path / "cli_need_plugin.wf"
    wf.write_text(
        "#% id: cli_need_plugin\n"
        "#% name: CLI 依赖插件测试\n"
        "#% runnable: true\n"
        "#% env: [android]\n"
        "#% plugins: [yysls, yysls_story]\n"
        "sleep(1)\n",
        encoding="utf-8",
    )
    with patch("lvjiang.workflows.discovery.get_loaded_plugin_ids", return_value=("yysls",)):
        with pytest.raises(CliError) as exc_info:
            execute(RunRequest(script_file=str(wf), dry_run=True))
    assert exc_info.value.code == EXIT_ENVIRONMENT
    assert "该任务依赖插件：yysls_story" in str(exc_info.value)


# ─── 3. UI 下拉置灰可选、开始按钮置灰与下方提示 ────────────────


def test_ui_combo_greys_out_selectable_item_and_blocks_start(qtbot):
    root = QWidget()
    qtbot.addWidget(root)

    group_combo = QComboBox(root)
    group_combo.addItem("全部分组", None)
    workflow_combo = QComboBox(root)
    btn_run = QPushButton(root)
    btn_pause = QPushButton(root)
    feedback = ExecutionFeedback(root)
    logs: list[str] = []

    configs = [
        {"id": "plain_task", "name": "普通任务", "group": "", "plugins": [], "env": ["desktop"]},
        {"id": "plugin_task", "name": "插件任务", "group": "", "plugins": ["yysls"], "env": ["desktop"]},
    ]

    host = SimpleNamespace(
        _root_widget=root,
        _user_config=SimpleNamespace(
            hotkeys=SimpleNamespace(start="F9", stop="F10", pause="F11")
        ),
        _running=False,
        is_running=False,
        _run_state="idle",
        _current_run_context=None,
        _submission_router=None,
        _backend="desktop",
        _backend_ready=lambda: True,
        _plan_allows_backend=lambda: True,
        _current_execution_target=lambda: SimpleNamespace(kind="windows"),
        _selected_run_env=lambda: "desktop",
        start_denied_label=lambda: "",
        _hotkey_label=hotkey_label,
        workflow_group_combo=group_combo,
        workflow_combo=workflow_combo,
        _workflow_configs=configs,
        btn_run_workflow=btn_run,
        btn_pause_resume=btn_pause,
        _daily_start_feedback=feedback,
        automation_state_changed=SimpleNamespace(emit=lambda _state: None),
        _emit_concurrency_changed=lambda: None,
        _sync_projected_context_locks=lambda: None,
        findChildren=lambda _kind: [],
        _save_displayed_params=lambda: None,
        _user_manager=SimpleNamespace(get_active_user_name=lambda: "u1"),
        append_log=logs.append,
    )
    host.plugin_runtime = PluginRuntime(host)
    host._get_selected_flow_config = lambda: _RunSelectorsMixin._get_selected_flow_config(host)
    host._refresh_pause_button = lambda: RunControlMixin._refresh_pause_button(host)
    host._daily_start_reason = lambda: RunControlMixin._daily_start_reason(host)

    palette = (
        _EXECUTION_BUTTON_COLORS_DARK
        if get_theme_manager().tokens.is_dark
        else _EXECUTION_BUTTON_COLORS
    )
    with patch("lvjiang.workflows.discovery.get_loaded_plugin_ids", return_value=()):
        _RunSelectorsMixin._fill_workflow_combo(host, "plugin_task")

        # 1) 缺插件项在下拉中置灰，但仍然可选且当前已被选中
        assert workflow_combo.currentData() == "plugin_task"
        plain_fg = workflow_combo.itemData(0, Qt.ItemDataRole.ForegroundRole)
        plugin_fg = workflow_combo.itemData(1, Qt.ItemDataRole.ForegroundRole)
        assert plain_fg is None
        assert isinstance(plugin_fg, QBrush)
        assert plugin_fg.color() == QColor(get_theme_manager().tokens.text_disabled)
        assert "该任务依赖插件：yysls" in (
            workflow_combo.itemData(1, Qt.ItemDataRole.ToolTipRole) or ""
        )

        # 2) 开始执行按钮置为灰色（variant="disabled"），下方反馈区显示依赖提示
        RunControlMixin._refresh_run_button(host)
        assert palette["disabled"][0] in btn_run.styleSheet()
        assert feedback.text() == format_missing_plugins_reason(["yysls"])

        # 3) 即使触发点击，也阻止执行并记录错误
        RunControlMixin._on_run_workflow(host)
        assert any("该任务依赖插件：yysls" in line for line in logs)

        # 4) 切回普通任务后（对应真实下拉切换触发 _refresh_daily_start_feedback），恢复正常可运行态
        workflow_combo.setCurrentIndex(0)
        RunControlMixin._refresh_daily_start_feedback(host)
        assert palette["run"][0] in btn_run.styleSheet()
        assert feedback.text() == ""

# ─── 4. CI 静态门禁：依赖声明完整性 & Android 裁剪对齐 ────────


def _collect_wf_builtin_calls(wf_path: Path, seen: set[Path] | None = None) -> set[str]:
    """递归收集 `.wf` 及其 `import` 链中调用的所有标识符。"""
    if seen is None:
        seen = set()
    resolved = wf_path.resolve()
    if resolved in seen or not resolved.is_file():
        return set()
    seen.add(resolved)
    text = resolved.read_text(encoding="utf-8-sig")
    calls = set(re.findall(r"\b([a-zA-Z_]\w*)\s*\(", text))
    wf_root = REPO_ROOT / "config" / "system" / "workflows"
    for imp in re.findall(r'^\s*import\s+"([^"]+)"', text, flags=re.MULTILINE):
        cand = (resolved.parent / imp).resolve()
        if not cand.is_file():
            cand = (wf_root / imp).resolve()
        calls |= _collect_wf_builtin_calls(cand, seen)
    return calls


def _collect_plugin_registered_builtins() -> dict[str, set[str]]:
    """扫描 `plugins/yysls-plugins` 中各插件通过 `register_builtin` 注册的函数名。"""
    plugins_dir = REPO_ROOT / "plugins" / "yysls-plugins"
    if not plugins_dir.is_dir():
        return {}
    result: dict[str, set[str]] = {}
    for toml_path in plugins_dir.glob("*/plugin.toml"):
        plugin_id = toml_path.parent.name
        names: set[str] = set()
        for py in toml_path.parent.rglob("*.py"):
            content = py.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(
                r'(?:@builtin|register_builtin)\(\s*["\']([a-zA-Z_]\w*)["\']',
                content,
            ):
                names.add(m.group(1))
            result[plugin_id] = names
    return result


def test_system_workflows_declare_required_plugins():
    """所有调用了插件内置函数的可运行系统脚本必须声明 `#% plugins`。"""
    plugin_builtins = _collect_plugin_registered_builtins()
    if not plugin_builtins:
        pytest.skip("plugins/yysls-plugins 未检出")

    wf_root = REPO_ROOT / "config" / "system" / "workflows"
    violations: list[str] = []
    for wf in sorted(wf_root.rglob("*.wf")):
        meta = parse_metadata(wf.read_text(encoding="utf-8-sig"))
        if not (meta.get("runnable") or meta.get("batchable")):
            continue
        declared = set(meta.get("plugins") or ())
        calls = _collect_wf_builtin_calls(wf)
        for pid, bnames in plugin_builtins.items():
            used = sorted(calls & bnames)
            if used and pid not in declared:
                rel = wf.relative_to(REPO_ROOT).as_posix()
                violations.append(f"{rel} 调用了 {pid} 内置函数 {used}，但未声明 #% plugins: [{pid}]")
    assert not violations, "\n".join(violations)


def test_android_workflows_plugins_are_packaged_in_gradle():
    """所有声明 `env: [android]` 的脚本所依赖的插件必须打包进 Android APK。"""
    gradle_path = REPO_ROOT / "android" / "app" / "build.gradle.kts"
    if not gradle_path.is_file():
        pytest.skip("android/app/build.gradle.kts 不存在")
    gradle_text = gradle_path.read_text(encoding="utf-8")
    m = re.search(r"androidSubmoduleApps\s*=\s*listOf\(([^)]*)\)", gradle_text)
    assert m is not None, "未能从 build.gradle.kts 解析 androidSubmoduleApps"
    packaged = set(re.findall(r'"([^"]+)"', m.group(1)))
    builtin_apps_dir = REPO_ROOT / "src" / "lvjiang" / "apps"
    if builtin_apps_dir.is_dir():
        for child in builtin_apps_dir.iterdir():
            if child.is_dir() and (child / "__init__.py").is_file():
                packaged.add(child.name)

    wf_root = REPO_ROOT / "config" / "system" / "workflows"
    violations: list[str] = []
    for wf in sorted(wf_root.rglob("*.wf")):
        meta = parse_metadata(wf.read_text(encoding="utf-8-sig"))
        if not (meta.get("runnable") or meta.get("batchable")):
            continue
        envs = meta.get("env") or []
        if "android" not in envs:
            continue
        for pid in meta.get("plugins") or ():
            if pid not in packaged:
                rel = wf.relative_to(REPO_ROOT).as_posix()
                violations.append(
                    f"{rel} 声明了 env: [android] 且依赖插件 {pid}，但 {pid} 不在 Android 打包清单 {sorted(packaged)} 中"
                )
    assert not violations, "\n".join(violations)
