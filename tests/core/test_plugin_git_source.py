"""第三方 Git 插件源（拉取、扫描、更新、安全边界与 UI 首次风险拦截）单测。"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from lvjiang.core.config import session as session_mod
from lvjiang.runtime.plugins import git_source
from lvjiang.runtime.plugins.git_source import (
    GitUnavailableError,
    add_or_refresh_git_source,
    check_git_source_update,
    install_plugin_from_git_source,
    is_git_available,
    is_git_plugin_update_available,
    list_git_sources,
    remove_git_source,
    scan_git_repo_plugins,
    validate_git_ref,
    validate_git_url,
)
from lvjiang.runtime.plugins.store import (
    active_managed_plugin_dir,
    get_managed_record,
    install_plugin_dir,
    load_store_state,
    uninstall_managed_plugin,
)

requires_git = pytest.mark.skipif(not is_git_available(), reason="系统未安装 git")


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_work_and_bare(tmp_path: Path, name: str, branch: str = "dev") -> tuple[Path, Path]:
    bare = tmp_path / f"{name}.git"
    work = tmp_path / f"{name}_work"
    bare.mkdir()
    work.mkdir()
    _git(bare, "init", "--bare")
    _git(work, "init", "-b", branch)
    _git(work, "config", "user.name", "Tester")
    _git(work, "config", "user.email", "tester@example.com")
    _git(work, "remote", "add", "origin", str(bare))
    return work, bare


def _commit_and_push(work: Path, msg: str, branch: str = "dev") -> str:
    _git(work, "add", "-A")
    _git(work, "commit", "-m", msg)
    _git(work, "push", "-u", "origin", branch)
    return _git(work, "rev-parse", "HEAD")


def _write_plugin(directory: Path, pid: str, *, version: str = "0.1.0", extra_toml: str = "") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "__init__.py").write_text(f'PLUGIN_ID = "{pid}"\nVERSION = "{version}"\n', encoding="utf-8")
    toml_text = (
        f'schema_version = 2\n'
        f'id = "{pid}"\n'
        f'name = "插件 {pid}"\n'
        f'version = "{version}"\n'
        f'plugin_api = 1\n'
        f'{extra_toml}'
    )
    (directory / "plugin.toml").write_text(toml_text, encoding="utf-8")


def test_validate_git_url_and_ref_blocks_option_injection():
    with pytest.raises(ValueError, match="不能以 '-' 开头"):
        validate_git_url("--upload-pack=evil")
    with pytest.raises(ValueError, match="不能为空"):
        validate_git_url("   ")
    with pytest.raises(ValueError, match="不能以 '-' 开头"):
        validate_git_ref("--force")
    with pytest.raises(ValueError, match="非法"):
        validate_git_ref("dev..main")
    assert validate_git_url("git@github.com:wanda1416/lvjiang-premium.git") == (
        "git@github.com:wanda1416/lvjiang-premium.git"
    )
    assert validate_git_ref("dev") == "dev"
    assert validate_git_ref("") == ""


def test_git_unavailable_raises_clean_error(tmp_path: Path):
    with patch("lvjiang.runtime.plugins.git_source.shutil.which", return_value=None):
        assert is_git_available() is False
        with pytest.raises(GitUnavailableError):
            add_or_refresh_git_source("https://example.com/repo.git", "dev", root=tmp_path)


@requires_git
def test_root_plugin_repo_install_update_and_uninstall(tmp_path: Path):
    store_root = tmp_path / "store"
    work, bare = _init_work_and_bare(tmp_path, "root_plug", branch="dev")
    _write_plugin(work, "demo_root_plug", version="0.1.0")
    commit1 = _commit_and_push(work, "init plugin", branch="dev")

    src = add_or_refresh_git_source(str(bare), "dev", root=store_root)
    assert src.last_commit == commit1
    assert len(src.plugins) == 1
    assert src.plugins[0].id == "demo_root_plug"
    assert src.plugins[0].subpath == "."

    rec1 = install_plugin_from_git_source(src.id, "demo_root_plug", root=store_root, refresh=False)
    assert rec1.origin == "git"
    assert rec1.git_commit == commit1
    assert rec1.git_ref == "dev"
    assert rec1.git_subpath == "."
    assert active_managed_plugin_dir("demo_root_plug", root=store_root) == rec1.directory
    assert not (rec1.directory / ".git").exists()

    # 同版本号在 dev 分支推新 commit，应能通过 ls-remote 检测到更新
    (work / "extra.py").write_text("VALUE = 2\n", encoding="utf-8")
    commit2 = _commit_and_push(work, "update code on dev", branch="dev")
    assert commit2 != commit1

    checked = check_git_source_update(src.id, root=store_root)
    assert checked.has_remote_update is True
    assert checked.remote_commit == commit2
    assert is_git_plugin_update_available(
        get_managed_record("demo_root_plug", root=store_root),
        source_commit=checked.remote_commit,
        remote_version="0.1.0",
    )

    rec2 = install_plugin_from_git_source(src.id, "demo_root_plug", root=store_root, refresh=True)
    assert rec2.git_commit == commit2
    assert rec2.active != rec1.active
    assert (rec2.directory / "extra.py").is_file()
    state = load_store_state(store_root)
    assert f"demo_root_plug/{rec1.active}" in state["pending_gc"]

    # 移除源不影响已安装插件；卸载则清理已安装指针
    assert remove_git_source(src.id, root=store_root) is True
    assert list_git_sources(root=store_root) == ()
    assert active_managed_plugin_dir("demo_root_plug", root=store_root) == rec2.directory

    assert uninstall_managed_plugin("demo_root_plug", root=store_root) is True
    assert active_managed_plugin_dir("demo_root_plug", root=store_root) is None


@requires_git
def test_multi_plugin_repo_root_subdirs_and_plugins_subdir(tmp_path: Path):
    store_root = tmp_path / "store"
    work, bare = _init_work_and_bare(tmp_path, "multi_plug", branch="main")
    _write_plugin(work / "alpha_plug", "alpha_plug", version="1.0.0")
    _write_plugin(work / "plugins" / "beta_plug", "beta_plug", version="2.0.0")
    _write_plugin(
        work / "future_plug",
        "future_plug",
        version="0.1.0",
        extra_toml='min_host_version = "99.0.0"\n',
    )
    # 缺 __init__.py 的无效插件应记录告警而不中断扫描
    broken = work / "broken_plug"
    broken.mkdir()
    (broken / "plugin.toml").write_text('schema_version = 2\nid = "broken_plug"\n', encoding="utf-8")

    _commit_and_push(work, "add multi plugins", branch="main")

    src = add_or_refresh_git_source(str(bare), "main", root=store_root, host_version="0.16.0")
    by_id = {p.id: p for p in src.plugins}
    assert set(by_id) == {"alpha_plug", "beta_plug", "future_plug"}
    assert by_id["alpha_plug"].subpath == "alpha_plug"
    assert by_id["alpha_plug"].compatible is True
    assert by_id["beta_plug"].subpath == "plugins/beta_plug"
    assert by_id["beta_plug"].compatible is True
    assert by_id["future_plug"].compatible is False
    assert "99.0.0" in by_id["future_plug"].incompatibility_reason
    assert any("broken_plug" in err for err in src.scan_errors)

    rec = install_plugin_from_git_source(
        src.id,
        "beta_plug",
        root=store_root,
        refresh=False,
        host_version="0.16.0",
    )
    assert rec.id == "beta_plug"
    assert rec.git_subpath == "plugins/beta_plug"


def test_install_plugin_dir_rejects_builtin_override(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("lvjiang.runtime.plugins.builtin_app_ids", lambda: ("demo_builtin",))
    fake_builtin = tmp_path / "demo_builtin"
    _write_plugin(fake_builtin, "demo_builtin", version="9.9.9")
    with pytest.raises(ValueError, match="内置插件"):
        install_plugin_dir(fake_builtin, root=tmp_path / "store")

def test_install_plugin_dir_rejects_symlink_escape(tmp_path: Path):
    plug_dir = tmp_path / "sym_plug"
    _write_plugin(plug_dir, "sym_plug", version="0.1.0")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    link = plug_dir / "leak.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("当前环境无权创建符号链接")
    with pytest.raises(ValueError, match="符号链接"):
        install_plugin_dir(plug_dir, root=tmp_path / "store")


def test_scan_git_repo_plugins_empty_dir(tmp_path: Path):
    plugins, errors = scan_git_repo_plugins(tmp_path)
    assert plugins == ()
    assert errors == ()


def test_ui_third_party_tab_risk_gate_and_git_unavailable(tmp_path: Path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication, QMessageBox

    app = QApplication.instance() or QApplication([])
    assert app is not None

    accepted_state = {"value": False}
    monkeypatch.setattr(session_mod, "is_third_party_plugin_risk_accepted", lambda: accepted_state["value"])

    def _set_accepted(val: bool = True) -> bool:
        accepted_state["value"] = bool(val)
        return accepted_state["value"]

    monkeypatch.setattr(session_mod, "set_third_party_plugin_risk_accepted", _set_accepted)

    from lvjiang.ui import plugins_dialog as dlg_mod
    from lvjiang.ui import plugins_git_tab as git_tab_mod

    monkeypatch.setattr(dlg_mod, "is_third_party_plugin_risk_accepted", lambda: accepted_state["value"])
    monkeypatch.setattr(dlg_mod, "set_third_party_plugin_risk_accepted", _set_accepted)
    monkeypatch.setattr(git_tab_mod, "is_git_available", lambda: False)
    monkeypatch.setattr(git_tab_mod, "list_git_sources", lambda: ())

    dlg = dlg_mod.PluginManagerDialog()
    assert dlg._tabs.count() == 3
    assert dlg._tabs.tabText(2) == "第三方插件"

    # 第一次点开被拦截，点取消回到原页签
    with patch.object(dlg_mod, "exec_styled_message_box", return_value=QMessageBox.StandardButton.Cancel):
        dlg._tabs.setCurrentIndex(2)
        assert dlg._tabs.currentIndex() == 0
        assert accepted_state["value"] is False

    # 点确认后记录状态并进入「第三方插件」页签
    with patch.object(dlg_mod, "exec_styled_message_box", return_value=QMessageBox.StandardButton.Yes):
        dlg._tabs.setCurrentIndex(2)
        assert dlg._tabs.currentIndex() == 2
        assert accepted_state["value"] is True

    # 未安装 git 时，第三方插件页签不可用
    assert dlg._third_party_tab._add_btn.isEnabled() is False
    assert dlg._third_party_tab._url_input.isEnabled() is False
    assert dlg._third_party_tab._git_missing_label.isHidden() is False
    dlg.close()


def test_is_running_as_admin_returns_bool():
    assert isinstance(git_source.is_running_as_admin(), bool)


def test_discover_all_manifests_and_preferred_source(tmp_path: Path, monkeypatch):
    from lvjiang.runtime import plugins as plugins_pkg
    from lvjiang.runtime.plugins.manifest import (
        discover_all_manifests,
        discover_manifest,
    )

    plugins_root = tmp_path / "plugins"
    monkeypatch.setattr(plugins_pkg, "_DEFAULT_PLUGINS_ROOT", plugins_root)

    _write_plugin(plugins_root / "dual_quiz", "dual_quiz", version="0.1.0")
    src_managed = tmp_path / "staging_quiz"
    _write_plugin(src_managed, "dual_quiz", version="0.2.0")
    install_plugin_dir(src_managed, root=plugins_root, origin="store")

    all_m = discover_all_manifests("dual_quiz")
    assert [(m.source, m.version) for m in all_m] == [
        ("external_dir", "0.1.0"),
        ("managed", "0.2.0"),
    ]
    assert discover_manifest("dual_quiz", preferred_source="external_dir").version == "0.1.0"
    assert discover_manifest("dual_quiz", preferred_source="managed").version == "0.2.0"


def test_ui_dual_source_display_duplicate_block_and_download_no_autostart(monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication, QMessageBox

    from lvjiang.runtime.plugins.contracts import (
        InstalledPluginInfo,
        LoadedPlugin,
        PluginManifest,
    )
    from lvjiang.ui import plugins_dialog as dlg_mod
    from lvjiang.ui import plugins_git_tab as git_tab_mod

    app = QApplication.instance() or QApplication([])
    assert app is not None

    saved_disabled: set[str] = set()
    saved_preferred: dict[str, str] = {}

    m_ext = PluginManifest(id="yysls_quiz", name="答题助手", version="0.1.0", source="external_dir")
    m_mgr = PluginManifest(id="yysls_quiz", name="答题助手", version="0.2.0", source="managed")
    m_new = PluginManifest(id="brand_new", name="全新插件", version="1.0.0", source="managed")

    candidates = [
        InstalledPluginInfo(id="yysls_quiz", name="答题助手", version="0.1.0", source="external_dir", manifest=m_ext),
        InstalledPluginInfo(id="yysls_quiz", name="答题助手", version="0.2.0", source="managed", manifest=m_mgr),
    ]

    class _FakeHost:
        def loaded_plugins(self):
            return (LoadedPlugin(id="yysls_quiz", name="答题助手", version="0.1.0", source="external_dir", api_version=2, manifest=m_ext),)

        def app_ids(self):
            return ("yysls_quiz",)

        def skipped_plugins(self):
            return ()

        def failed_plugins(self):
            return ()

    monkeypatch.setattr(dlg_mod, "get_plugin_host", lambda: _FakeHost())
    monkeypatch.setattr(dlg_mod, "inspect_installed_plugin_candidates", lambda **kw: tuple(candidates))
    monkeypatch.setattr(dlg_mod, "load_disabled_plugins", lambda: tuple(sorted(saved_disabled)))
    monkeypatch.setattr(dlg_mod, "save_disabled_plugins", lambda ids: (saved_disabled.clear() or saved_disabled.update(ids) or tuple(sorted(saved_disabled))))
    monkeypatch.setattr(dlg_mod, "load_preferred_plugin_sources", lambda: dict(saved_preferred))
    monkeypatch.setattr(dlg_mod, "save_preferred_plugin_sources", lambda m: (saved_preferred.clear() or saved_preferred.update(m) or dict(saved_preferred)))
    monkeypatch.setattr(dlg_mod, "get_managed_record", lambda pid: None)
    monkeypatch.setattr(git_tab_mod, "is_git_available", lambda: True)
    monkeypatch.setattr(git_tab_mod, "list_git_sources", lambda: ())

    dlg = dlg_mod.PluginManagerDialog()

    # 1. 两个来源同时展示，默认只勾选当前运行的 external_dir
    assert dlg._table.rowCount() == 2
    assert dlg._checkboxes[("yysls_quiz", "external_dir")].isChecked() is True
    assert dlg._checkboxes[("yysls_quiz", "managed")].isChecked() is False

    # 2. 同时勾选同 ID 两个来源 -> 界面告警且保存被拦截、不弹重启
    restart_calls: list[int] = []
    monkeypatch.setattr(dlg, "_prompt_restart", lambda: restart_calls.append(1))
    dlg._checkboxes[("yysls_quiz", "managed")].setChecked(True)
    assert "yysls_quiz" in dlg._duplicate_checked_ids()
    assert dlg._notice_label.isHidden() is False

    with patch.object(QMessageBox, "warning") as warn_mock:
        assert dlg._on_save() is False
        assert warn_mock.called
        assert restart_calls == []

    # 3. 取消外置目录，仅勾选受管版本 -> 保存成功，写入 preferred_sources，并提示重启
    dlg._checkboxes[("yysls_quiz", "external_dir")].setChecked(False)
    assert dlg._on_save() is True
    assert saved_preferred == {"yysls_quiz": "managed"}
    assert "yysls_quiz" not in saved_disabled
    assert len(restart_calls) == 1

    # 4. 下载全新插件 -> 自动加入停用列表、默认不勾选、绝不询问重启
    candidates.append(
        InstalledPluginInfo(id="brand_new", name="全新插件", version="1.0.0", source="managed", manifest=m_new)
    )
    dlg._on_install_finished("brand_new", "1.0.0")
    assert "brand_new" in saved_disabled
    assert dlg._checkboxes[("brand_new", "managed")].isChecked() is False
    assert len(restart_calls) == 1  # 未再次触发重启弹窗

    dlg.close()
