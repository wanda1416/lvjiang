"""测试进程不得修改工作区真实 config，且默认 SessionStore 必须隔离。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from lvjiang.core.config.session import get_session_store


def _run_guard_script(config_root: Path, target: Path, operation: str):
    script = f"""
from pathlib import Path
from tests.config_write_guard import install_project_config_write_guard
root = Path({str(config_root)!r})
target = Path({str(target)!r})
root.mkdir(parents=True, exist_ok=True)
target.parent.mkdir(parents=True, exist_ok=True)
install_project_config_write_guard(root)
{operation}
"""
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).parents[2],
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )


def test_default_session_store_uses_per_test_tmp_path(tmp_path):
    store = get_session_store()
    store.set_node("proof", {"isolated": True})

    assert store.path.is_relative_to(tmp_path)
    assert store.path.exists()


def test_guard_blocks_direct_write_before_file_changes(tmp_path):
    protected = tmp_path / "workspace" / "config"
    target = protected / "session" / "session.json"

    result = _run_guard_script(
        protected, target, 'target.write_text("forbidden", encoding="utf-8")')

    assert result.returncode != 0
    assert "测试禁止修改项目真实配置目录" in result.stderr
    assert not target.exists()


def test_guard_blocks_atomic_replace_destination(tmp_path):
    protected = tmp_path / "workspace" / "config"
    target = protected / "session" / "session.json"
    source = tmp_path / "replacement.json"
    source.write_text("replacement", encoding="utf-8")

    result = _run_guard_script(
        protected,
        target,
        f'Path({str(source)!r}).replace(target)',
    )

    assert result.returncode != 0
    assert "event=os.rename" in result.stderr
    assert source.exists()
    assert not target.exists()


def test_guard_allows_writes_outside_protected_config(tmp_path):
    protected = tmp_path / "workspace" / "config"
    target = tmp_path / "isolated" / "session.json"

    result = _run_guard_script(
        protected, target, 'target.write_text("allowed", encoding="utf-8")')

    assert result.returncode == 0, result.stderr
    assert target.read_text(encoding="utf-8") == "allowed"


@pytest.mark.skipif(
    os.rmdir not in os.supports_dir_fd or not Path("/proc/self/fd").is_dir(),
    reason="当前平台不支持基于 /proc/self/fd 的 rmdir(dir_fd=...) 解析",
)
def test_guard_resolves_relative_mutation_against_dir_fd(tmp_path):
    """临时目录下同名 config 不能被误判为项目 config。"""
    protected = tmp_path / "workspace" / "config"
    protected.mkdir(parents=True)
    outside = tmp_path / "pytest-cleanup"
    target = outside / "config"
    target.mkdir(parents=True)

    repo_root = Path(__file__).parents[2]
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": (
            f"{repo_root}{os.pathsep}{os.environ['PYTHONPATH']}"
            if os.environ.get("PYTHONPATH")
            else str(repo_root)
        ),
    }
    script = f"""
import os
from pathlib import Path
from tests.config_write_guard import install_project_config_write_guard
protected = Path({str(protected)!r})
outside = Path({str(outside)!r})
install_project_config_write_guard(protected)
fd = os.open(outside, os.O_RDONLY)
try:
    os.rmdir("config", dir_fd=fd)
finally:
    os.close(fd)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=protected.parent,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert not target.exists()


def test_guard_blocks_sqlite_connect_and_file_uri(tmp_path):
    protected = tmp_path / "workspace" / "config"
    target = protected / "session" / "task_history" / "task_history.db"

    res_plain = _run_guard_script(
        protected,
        target,
        "import sqlite3; sqlite3.connect(target).close()",
    )
    assert res_plain.returncode != 0
    assert "测试禁止修改项目真实配置目录" in res_plain.stderr
    assert not target.exists()

    uri = target.as_uri() + "?mode=rwc"
    res_uri = _run_guard_script(
        protected,
        target,
        f"import sqlite3; sqlite3.connect({uri!r}, uri=True).close()",
    )
    assert res_uri.returncode != 0
    assert "测试禁止修改项目真实配置目录" in res_uri.stderr
    assert not target.exists()


def test_constants_derived_paths_cascade_and_rollback(tmp_path, monkeypatch):
    """修改上级路径常量时下级路径自动级联，且 monkeypatch undo 后不钉死旧值。"""
    from lvjiang import constants
    from lvjiang.core.layout import screenshots
    from lvjiang.core.profile import repository, schema

    # 当前 pytest 默认已隔离：所有 session 派生路径都在 tmp_path 内，绝不指向真实 config/session
    real_config = Path(__file__).parents[2] / "config"
    for candidate in (
        constants.SESSION_CONFIG_DIR,
        constants.SESSION_PATH,
        constants.USERS_DIR,
        constants.AVATARS_DIR,
        schema._PROFILE_PATH,
        repository._DB_PATH,
        screenshots.SCREENSHOTS_DIR,
    ):
        assert not candidate.resolve(strict=False).is_relative_to(real_config.resolve(strict=False))

    # 嵌套 monkeypatch 级联验证
    custom_session = tmp_path / "nested_session"
    with pytest.MonkeyPatch.context() as inner:
        inner.setattr(constants, "SESSION_CONFIG_DIR", custom_session)
        assert constants.SESSION_PATH == custom_session / "session.json"
        assert constants.BATCH_CONFIG_PATH == custom_session / "batch.json"
        assert constants.WORKFLOW_CONFIG_PATH == custom_session / "workflow.json"
        assert constants.USERS_DIR == custom_session / "users"
        assert constants.AVATARS_DIR == custom_session / "avatars"
        assert screenshots.SCREENSHOTS_DIR == custom_session / "screenshots"

    # undo 后干净回到外层隔离目录，不钉死 custom_session
    assert constants.USERS_DIR == constants.SESSION_CONFIG_DIR / "users"
    assert constants.USERS_DIR != custom_session / "users"

    # 改 PROJECT_ROOT 时，未单独覆写的 DATA_DIR/CAPTURE_DIR/VIDEO_DIR/PICTURE_DIR 同步级联
    custom_root = tmp_path / "alt_root"
    with pytest.MonkeyPatch.context() as root_patch:
        root_patch.setattr(constants, "PROJECT_ROOT", custom_root)
        assert constants.DATA_DIR == custom_root / "data"
        assert constants.CAPTURE_DIR == custom_root / "data" / "capture"
        assert constants.VIDEO_DIR == custom_root / "data" / "capture" / "video"
        assert constants.PICTURE_DIR == custom_root / "data" / "capture" / "picture"
    assert constants.DATA_DIR != custom_root / "data"
