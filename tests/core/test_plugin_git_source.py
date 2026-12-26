"""第三方 Git 插件源（拉取、扫描、更新、安全边界与 UI 首次风险拦截）单测。"""
from __future__ import annotations

import io
import os
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from lvjiang.core.config import session as session_mod
from lvjiang.runtime.plugins import git_source
from lvjiang.runtime.plugins.git_source import (
    GitSourceError,
    GitSourceRecord,
    GitUnavailableError,
    add_or_refresh_git_source,
    check_git_source_update,
    install_plugin_from_git_source,
    is_git_available,
    is_git_plugin_update_available,
    list_git_remote_branches,
    list_git_sources,
    make_repo_id,
    normalize_git_source,
    remove_git_source,
    scan_git_repo_plugins,
    supports_https_fallback,
    switch_git_source_ref,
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


def _pkt_line(text: str) -> bytes:
    raw = text.encode("utf-8")
    return f"{len(raw) + 4:04x}".encode("ascii") + raw


def _build_info_refs_payload(refs: list[tuple[str, str]]) -> bytes:
    parts = [_pkt_line("# service=git-upload-pack\n"), b"0000"]
    for idx, (sha, ref_name) in enumerate(refs):
        suffix = "\x00multi_ack thin-pack side-band\n" if idx == 0 else "\n"
        parts.append(_pkt_line(f"{sha} {ref_name}{suffix}"))
    parts.append(b"0000")
    return b"".join(parts)


def _build_repo_zip(files: dict[str, str], *, wrapper_dir: str = "repo-main") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for rel_path, content in files.items():
            arc_name = f"{wrapper_dir}/{rel_path}" if wrapper_dir else rel_path
            zf.writestr(arc_name, content.encode("utf-8"))
    return buf.getvalue()


def test_normalize_git_source_and_https_fallback_detection():
    base_url = "https://github.com/wanda1416/yysls-chess"
    variants = (
        base_url,
        f"{base_url}/",
        f"{base_url}.git",
        f"{base_url}?tab=readme-ov-file#top",
    )
    ids = {make_repo_id(url) for url in variants}
    assert ids == {make_repo_id(base_url)}
    for url in variants:
        assert validate_git_url(url) == base_url
        assert normalize_git_source(url) == (base_url, "")
        assert supports_https_fallback(url) is True

    # 网页 /tree/<ref> 地址自动提取分支并去重
    assert normalize_git_source(f"{base_url}/tree/dev") == (base_url, "dev")
    assert normalize_git_source(f"{base_url}/tree/dev", "main") == (base_url, "main")
    assert make_repo_id(f"{base_url}/tree/dev") == make_repo_id(f"{base_url}.git", "dev")

    # GitLab 多级子组与 Gitee
    assert normalize_git_source("https://gitlab.com/org/sub/my-plugin/-/tree/feature/ui") == (
        "https://gitlab.com/org/sub/my-plugin",
        "feature/ui",
    )
    assert normalize_git_source("https://gitee.com/user/demo-plugin/tree/v1.0") == (
        "https://gitee.com/user/demo-plugin",
        "v1.0",
    )

    # 非公开托管 HTTPS / SSH / 带凭证地址不走匿名 HTTPS 回退
    assert supports_https_fallback("git@github.com:wanda1416/yysls-chess.git") is False
    assert supports_https_fallback("https://user:token@github.com/wanda1416/yysls-chess") is False
    assert supports_https_fallback("https://example.com/repo.git") is False


def test_git_unavailable_raises_clean_error(tmp_path: Path):
    with patch("lvjiang.runtime.plugins.git_source.shutil.which", return_value=None):
        assert is_git_available() is False
        with pytest.raises(GitUnavailableError):
            add_or_refresh_git_source("https://example.com/repo.git", "dev", root=tmp_path)
        with pytest.raises(GitUnavailableError):
            add_or_refresh_git_source("git@github.com:wanda1416/yysls-chess.git", "", root=tmp_path)


def test_https_fallback_without_git_full_lifecycle(tmp_path: Path):
    store_root = tmp_path / "store"
    sha1 = "1111111111111111111111111111111111111111"
    sha2 = "2222222222222222222222222222222222222222"

    zip1 = _build_repo_zip(
        {
            "plugin.toml": (
                'schema_version = 2\n'
                'id = "yysls_chess"\n'
                'name = "燕云自走棋"\n'
                'version = "0.1.0"\n'
                'plugin_api = 1\n'
            ),
            "__init__.py": 'PLUGIN_ID = "yysls_chess"\n',
        },
        wrapper_dir=f"yysls-chess-{sha1}",
    )
    zip2 = _build_repo_zip(
        {
            "plugin.toml": (
                'schema_version = 2\n'
                'id = "yysls_chess"\n'
                'name = "燕云自走棋"\n'
                'version = "0.1.0"\n'
                'plugin_api = 1\n'
            ),
            "__init__.py": 'PLUGIN_ID = "yysls_chess"\n',
            "extra.py": "UPDATED = True\n",
        },
        wrapper_dir=f"yysls-chess-{sha2}",
    )

    state = {"sha": sha1, "zip": zip1}
    seen_urls: list[str] = []

    def _fake_open_bytes(request, **_kwargs):
        url = request.full_url
        seen_urls.append(url)
        if url == "https://github.com/wanda1416/yysls-chess.git/info/refs?service=git-upload-pack":
            return _build_info_refs_payload([
                (state["sha"], "HEAD"),
                (state["sha"], "refs/heads/main"),
            ])
        if url == f"https://codeload.github.com/wanda1416/yysls-chess/zip/{state['sha']}":
            return state["zip"]
        raise AssertionError(f"未预期的请求 URL: {url}")

    with (
        patch("lvjiang.runtime.plugins.git_source.shutil.which", return_value=None),
        patch("lvjiang.runtime.plugins.git_source.open_bytes", side_effect=_fake_open_bytes),
    ):
        src = add_or_refresh_git_source("https://github.com/wanda1416/yysls-chess", root=store_root)
        assert src.url == "https://github.com/wanda1416/yysls-chess"
        assert src.last_commit == sha1
        assert [p.id for p in src.plugins] == ["yysls_chess"]

        zip_downloads_before = sum(1 for u in seen_urls if "codeload.github.com" in u)
        assert zip_downloads_before == 1

        # refresh=False 时命中 .commit 缓存，不再重复下载 zip
        rec1 = install_plugin_from_git_source(src.id, "yysls_chess", root=store_root, refresh=False)
        assert rec1.origin == "git"
        assert rec1.git_commit == sha1
        assert active_managed_plugin_dir("yysls_chess", root=store_root) == rec1.directory
        assert sum(1 for u in seen_urls if "codeload.github.com" in u) == 1

        # 远端推进提交后，轻量检查应发现更新，refresh=True 安装新槽位
        state["sha"] = sha2
        state["zip"] = zip2
        checked = check_git_source_update(src.id, root=store_root)
        assert checked.has_remote_update is True
        assert checked.remote_commit == sha2

        rec2 = install_plugin_from_git_source(src.id, "yysls_chess", root=store_root, refresh=True)
        assert rec2.git_commit == sha2
        assert rec2.active != rec1.active
        assert (rec2.directory / "extra.py").is_file()

        # 移除源会同时删除缓存目录与 .commit 标记文件，但保留已安装插件
        assert remove_git_source(src.id, root=store_root) is True
        assert not (store_root / "git_repos" / src.id).exists()
        assert not (store_root / "git_repos" / f"{src.id}.commit").exists()
        assert active_managed_plugin_dir("yysls_chess", root=store_root) == rec2.directory

    # 验证 GitLab 子组与 Gitee 归档地址构造
    gl = git_source._parse_https_host_repo("https://gitlab.com/org/sub/demo")
    ge = git_source._parse_https_host_repo("https://gitee.com/org/demo")
    assert gl is not None and gl.archive_zip_url("dev") == (
        "https://gitlab.com/api/v4/projects/org%2Fsub%2Fdemo/repository/archive.zip?sha=dev"
    )
    assert ge is not None and ge.archive_zip_url("dev") == (
        "https://gitee.com/org/demo/repository/archive/dev.zip"
    )


def test_https_fallback_rejects_zip_slip_and_bad_archive(tmp_path: Path):
    sha = "3333333333333333333333333333333333333333"
    slip_buf = io.BytesIO()
    with zipfile.ZipFile(slip_buf, "w") as zf:
        zf.writestr("../escape.txt", b"boom")

    def _make_fake(archive_bytes: bytes):
        def _fake(request, **_kwargs):
            if "info/refs" in request.full_url:
                return _build_info_refs_payload([(sha, "HEAD")])
            return archive_bytes

        return _fake

    with patch("lvjiang.runtime.plugins.git_source.shutil.which", return_value=None):
        with (
            patch("lvjiang.runtime.plugins.git_source.open_bytes", side_effect=_make_fake(slip_buf.getvalue())),
            pytest.raises(GitSourceError, match="越界"),
        ):
            add_or_refresh_git_source("https://github.com/wanda1416/yysls-chess", root=tmp_path / "s1")

        with (
            patch("lvjiang.runtime.plugins.git_source.open_bytes", side_effect=_make_fake(b"not-a-zip")),
            pytest.raises(GitSourceError, match="归档无效"),
        ):
            add_or_refresh_git_source("https://github.com/wanda1416/yysls-chess", root=tmp_path / "s2")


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
    sample_sources = (
        GitSourceRecord(id="gh1", url="https://github.com/wanda1416/yysls-chess", ref=""),
        GitSourceRecord(id="ssh1", url="git@github.com:wanda1416/private.git", ref=""),
    )
    monkeypatch.setattr(git_tab_mod, "list_git_sources", lambda: sample_sources)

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

    # 未安装 git 时，仍允许填写公开 HTTPS 仓库并检查更新；仅 SSH/私有源被禁用
    tab = dlg._third_party_tab
    assert tab._git_missing_label.isHidden() is False
    assert tab._recheck_git_btn.isHidden() is False
    assert tab._add_btn.isEnabled() is True
    assert tab._url_input.isEnabled() is True
    assert tab._check_all_btn.isEnabled() is True

    gh_actions = tab._sources_table.cellWidget(0, 4)
    ssh_actions = tab._sources_table.cellWidget(1, 4)
    assert gh_actions is not None and ssh_actions is not None
    gh_refresh = gh_actions.layout().itemAt(0).widget()
    ssh_refresh = ssh_actions.layout().itemAt(0).widget()
    assert gh_refresh.isEnabled() is True
    assert ssh_refresh.isEnabled() is False
    assert "Git" in ssh_refresh.toolTip()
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


def test_ui_plugin_install_vs_update_status_message(monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    from lvjiang.runtime.plugins.contracts import (
        InstalledPluginInfo,
        LoadedPlugin,
        PluginManifest,
    )
    from lvjiang.ui import plugins_dialog as dlg_mod
    from lvjiang.ui import plugins_git_tab as git_tab_mod

    app = QApplication.instance() or QApplication([])
    assert app is not None

    saved_disabled: set[str] = {"disabled_plug"}
    saved_preferred: dict[str, str] = {}

    m_en = PluginManifest(id="enabled_plug", name="已启用插件", version="0.1.0", source="managed")
    m_dis = PluginManifest(id="disabled_plug", name="已停用插件", version="0.1.0", source="managed")
    m_new = PluginManifest(id="new_plug", name="全新插件", version="0.1.0", source="managed")

    candidates = [
        InstalledPluginInfo(id="enabled_plug", name="已启用插件", version="0.1.0", source="managed", manifest=m_en),
        InstalledPluginInfo(id="disabled_plug", name="已停用插件", version="0.1.0", source="managed", manifest=m_dis),
    ]

    class _FakeHost:
        def loaded_plugins(self):
            return (
                LoadedPlugin(
                    id="enabled_plug",
                    name="已启用插件",
                    version="0.1.0",
                    source="managed",
                    api_version=2,
                    manifest=m_en,
                ),
            )

        def app_ids(self):
            return ("enabled_plug",)

        def skipped_plugins(self):
            return ()

        def failed_plugins(self):
            return ()

    monkeypatch.setattr(dlg_mod, "get_plugin_host", lambda: _FakeHost())
    monkeypatch.setattr(dlg_mod, "inspect_installed_plugin_candidates", lambda **kw: tuple(candidates))
    monkeypatch.setattr(dlg_mod, "load_disabled_plugins", lambda: tuple(sorted(saved_disabled)))
    monkeypatch.setattr(
        dlg_mod,
        "save_disabled_plugins",
        lambda ids: (saved_disabled.clear() or saved_disabled.update(ids) or tuple(sorted(saved_disabled))),
    )
    monkeypatch.setattr(dlg_mod, "load_preferred_plugin_sources", lambda: dict(saved_preferred))
    monkeypatch.setattr(
        dlg_mod,
        "save_preferred_plugin_sources",
        lambda m: (saved_preferred.clear() or saved_preferred.update(m) or dict(saved_preferred)),
    )
    monkeypatch.setattr(dlg_mod, "get_managed_record", lambda pid: None)
    monkeypatch.setattr(git_tab_mod, "is_git_available", lambda: True)
    monkeypatch.setattr(git_tab_mod, "list_git_sources", lambda: ())

    dlg = dlg_mod.PluginManagerDialog()
    tab = dlg._third_party_tab

    # 1. 新插件安装：提示默认未启用
    candidates.append(
        InstalledPluginInfo(id="new_plug", name="全新插件", version="0.1.0", source="managed", manifest=m_new)
    )
    tab._on_install_done("new_plug", "0.1.0", False)
    msg_new = tab._status_label.text()
    assert "默认未启用" in msg_new
    assert "已安装" in msg_new

    # 2. 已启用的老插件更新：提示已更新且已启用、重启生效，不提示去「已安装」勾选
    tab._on_install_done("enabled_plug", "0.2.0", True)
    msg_upd_enabled = tab._status_label.text()
    assert "已更新至" in msg_upd_enabled
    assert "已启用" in msg_upd_enabled
    assert "重启律匠后生效" in msg_upd_enabled
    assert "默认未启用" not in msg_upd_enabled
    assert "已安装" not in msg_upd_enabled

    # 3. 当前未启用的老插件更新：提示当前未启用，如需使用再去「已安装」勾选
    tab._on_install_done("disabled_plug", "0.2.0", True)
    msg_upd_disabled = tab._status_label.text()
    assert "已更新至" in msg_upd_disabled
    assert "当前未启用" in msg_upd_disabled
    assert "已安装" in msg_upd_disabled
    assert "默认未启用" not in msg_upd_disabled

    # 4. 插件中心更新已启用插件：同样提示已更新、重启生效
    dlg._managed_before_download["enabled_plug"] = True
    dlg._on_install_finished("enabled_plug", "0.3.0")
    msg_store_upd = dlg._store_status_label.text()
    assert "已更新至" in msg_store_upd
    assert "重启律匠后生效" in msg_store_upd
    assert "默认未启用" not in msg_store_upd

    dlg.close()

@requires_git
def test_switch_git_source_ref_full_flow(tmp_path: Path):
    from types import SimpleNamespace

    work, bare = _init_work_and_bare(tmp_path, "switch_plug", branch="dev")
    _git(bare, "symbolic-ref", "HEAD", "refs/heads/dev")
    _write_plugin(work / "demo_switch", "demo_switch", version="0.1.0")
    commit_dev = _commit_and_push(work, "dev 0.1.0", branch="dev")
    _git(work, "checkout", "-b", "main")
    _write_plugin(work / "demo_switch", "demo_switch", version="0.2.0")
    (work / "demo_switch" / "extra.py").write_text("MAIN = True\n", encoding="utf-8")
    commit_main = _commit_and_push(work, "main 0.2.0", branch="main")

    store_root = tmp_path / "store"
    src = add_or_refresh_git_source(str(bare), "dev", root=store_root, host_version="0.16.0")
    assert src.last_commit == commit_dev
    assert [(p.id, p.version) for p in src.plugins] == [("demo_switch", "0.1.0")]
    old_cache = store_root / "git_repos" / src.id
    assert old_cache.exists()

    assert list_git_remote_branches(str(bare), root=store_root) == ("dev", "main")

    rec1 = install_plugin_from_git_source(src.id, "demo_switch", root=store_root, refresh=False)
    assert rec1.git_ref == "dev"
    assert rec1.version == "0.1.0"

    switched = switch_git_source_ref(src.id, "main", root=store_root, host_version="0.16.0")
    assert switched.id == make_repo_id(str(bare), "main")
    assert switched.ref == "main"
    assert switched.last_commit == commit_main
    assert [(p.id, p.version) for p in switched.plugins] == [("demo_switch", "0.2.0")]
    assert [s.id for s in list_git_sources(root=store_root)] == [switched.id]
    assert not old_cache.exists()
    assert (store_root / "git_repos" / switched.id).exists()

    managed = get_managed_record("demo_switch", root=store_root)
    assert managed is not None
    assert managed.git_ref == "dev"
    assert managed.version == "0.1.0"
    assert is_git_plugin_update_available(
        managed, source_commit=commit_main, remote_version="0.2.0", source_ref="main",
    ) is True
    same_commit = SimpleNamespace(
        origin="git", git_commit=commit_main, git_ref="dev", version="0.2.0",
    )
    assert is_git_plugin_update_available(
        same_commit, source_commit=commit_main, remote_version="0.2.0", source_ref="main",
    ) is True
    assert is_git_plugin_update_available(
        same_commit, source_commit=commit_main, remote_version="0.2.0", source_ref="dev",
    ) is False

    rec2 = install_plugin_from_git_source(switched.id, "demo_switch", root=store_root, refresh=False)
    assert rec2.git_ref == "main"
    assert rec2.version == "0.2.0"
    assert rec2.git_commit == commit_main
    assert (rec2.directory / "extra.py").is_file()

    # 切回默认分支（远端 HEAD 指向 dev）
    switched_default = switch_git_source_ref(
        switched.id, "", root=store_root, host_version="0.16.0",
    )
    assert switched_default.id == make_repo_id(str(bare), "")
    assert switched_default.ref == ""
    assert switched_default.last_commit == commit_dev
    assert [(p.id, p.version) for p in switched_default.plugins] == [("demo_switch", "0.1.0")]
    assert not (store_root / "git_repos" / switched.id).exists()

    # 同分支切换为无操作
    assert switch_git_source_ref(switched_default.id, "", root=store_root) == switched_default


@requires_git
def test_switch_git_source_ref_conflict_and_failure_keep_state(tmp_path: Path):
    work, bare = _init_work_and_bare(tmp_path, "switch_fail", branch="dev")
    _git(bare, "symbolic-ref", "HEAD", "refs/heads/dev")
    _write_plugin(work / "demo_fail", "demo_fail")
    _commit_and_push(work, "dev", branch="dev")
    _git(work, "checkout", "-b", "feature")
    _git(work, "push", "-u", "origin", "feature")

    store_root = tmp_path / "store"
    src_dev = add_or_refresh_git_source(str(bare), "dev", root=store_root)
    src_feature = add_or_refresh_git_source(str(bare), "feature", root=store_root)
    old_cache = store_root / "git_repos" / src_dev.id
    assert old_cache.exists()

    with pytest.raises(GitSourceError, match="已作为独立仓库源添加"):
        switch_git_source_ref(src_dev.id, "feature", root=store_root)
    with pytest.raises(GitSourceError):
        switch_git_source_ref(src_dev.id, "missing-branch", root=store_root)
    with pytest.raises(ValueError):
        switch_git_source_ref(src_dev.id, "--force", root=store_root)

    assert {s.id for s in list_git_sources(root=store_root)} == {src_dev.id, src_feature.id}
    assert old_cache.exists()
    assert not (store_root / "git_repos" / make_repo_id(str(bare), "missing-branch")).exists()


def test_list_git_remote_branches_https_fallback_and_switch(tmp_path: Path):
    base = "https://github.com/wanda1416/yysls-chess"
    store_root = tmp_path / "store"
    sha_main = "1111111111111111111111111111111111111111"
    sha_dev = "2222222222222222222222222222222222222222"
    zip_main = _build_repo_zip(
        {
            "plugin.toml": (
                'schema_version = 2\n'
                'id = "yysls_chess"\n'
                'name = "燕云自走棋"\n'
                'version = "0.2.0"\n'
                'plugin_api = 1\n'
            ),
            "__init__.py": 'PLUGIN_ID = "yysls_chess"\n',
        },
        wrapper_dir=f"yysls-chess-{sha_main}",
    )
    zip_dev = _build_repo_zip(
        {
            "plugin.toml": (
                'schema_version = 2\n'
                'id = "yysls_chess"\n'
                'name = "燕云自走棋"\n'
                'version = "0.1.0"\n'
                'plugin_api = 1\n'
            ),
            "__init__.py": 'PLUGIN_ID = "yysls_chess"\n',
        },
        wrapper_dir=f"yysls-chess-{sha_dev}",
    )

    def _fake_open_bytes(request, **_kwargs):
        url = request.full_url
        if url == f"{base}.git/info/refs?service=git-upload-pack":
            return _build_info_refs_payload([
                (sha_main, "HEAD"),
                (sha_main, "refs/heads/main"),
                (sha_dev, "refs/heads/dev"),
                (sha_main, "refs/heads/feature/ui"),
                (sha_dev, "refs/tags/v1"),
            ])
        if url == f"https://codeload.github.com/wanda1416/yysls-chess/zip/{sha_main}":
            return zip_main
        if url == f"https://codeload.github.com/wanda1416/yysls-chess/zip/{sha_dev}":
            return zip_dev
        raise AssertionError(f"未预期的请求 URL: {url}")

    with (
        patch("lvjiang.runtime.plugins.git_source.shutil.which", return_value=None),
        patch("lvjiang.runtime.plugins.git_source.open_bytes", side_effect=_fake_open_bytes),
    ):
        assert list_git_remote_branches(base, root=store_root) == (
            "dev", "feature/ui", "main",
        )
        with pytest.raises(GitUnavailableError):
            list_git_remote_branches("git@github.com:wanda1416/private.git", root=store_root)

        src = add_or_refresh_git_source(base, "dev", root=store_root)
        assert src.last_commit == sha_dev
        old_cache = store_root / "git_repos" / src.id
        old_marker = store_root / "git_repos" / f"{src.id}.commit"
        assert old_cache.exists() and old_marker.exists()

        switched = switch_git_source_ref(src.id, "main", root=store_root)
        assert switched.id == make_repo_id(base, "main")
        assert switched.ref == "main"
        assert switched.last_commit == sha_main
        assert [p.version for p in switched.plugins] == ["0.2.0"]
        assert not old_cache.exists()
        assert not old_marker.exists()
        assert (store_root / "git_repos" / switched.id).exists()
        assert (store_root / "git_repos" / f"{switched.id}.commit").exists()


def test_switch_git_source_ref_cleans_new_cache_when_scan_fails(tmp_path: Path, monkeypatch):
    base = "https://github.com/wanda1416/yysls-chess"
    store_root = tmp_path / "store"
    sha_main = "1" * 40
    sha_dev = "2" * 40

    def _zip(version: str, sha: str) -> bytes:
        return _build_repo_zip(
            {
                "plugin.toml": (
                    'schema_version = 2\n'
                    'id = "yysls_chess"\n'
                    f'version = "{version}"\n'
                    'plugin_api = 1\n'
                ),
                "__init__.py": 'PLUGIN_ID = "yysls_chess"\n',
            },
            wrapper_dir=f"yysls-chess-{sha}",
        )

    zips = {
        f"https://codeload.github.com/wanda1416/yysls-chess/zip/{sha_main}": _zip("0.2.0", sha_main),
        f"https://codeload.github.com/wanda1416/yysls-chess/zip/{sha_dev}": _zip("0.1.0", sha_dev),
    }

    def _fake_open_bytes(request, **_kwargs):
        url = request.full_url
        if url == f"{base}.git/info/refs?service=git-upload-pack":
            return _build_info_refs_payload([
                (sha_main, "HEAD"),
                (sha_main, "refs/heads/main"),
                (sha_dev, "refs/heads/dev"),
            ])
        if url in zips:
            return zips[url]
        raise AssertionError(f"未预期的请求 URL: {url}")

    with (
        patch("lvjiang.runtime.plugins.git_source.shutil.which", return_value=None),
        patch("lvjiang.runtime.plugins.git_source.open_bytes", side_effect=_fake_open_bytes),
    ):
        src = add_or_refresh_git_source(base, "dev", root=store_root)
        old_cache = store_root / "git_repos" / src.id
        old_marker = store_root / "git_repos" / f"{src.id}.commit"
        assert old_cache.exists() and old_marker.exists()

        def _boom(*_args, **_kwargs):
            raise RuntimeError("scan boom")

        monkeypatch.setattr(git_source, "scan_git_repo_plugins", _boom)
        with pytest.raises(RuntimeError, match="scan boom"):
            switch_git_source_ref(src.id, "main", root=store_root)

    assert [s.id for s in list_git_sources(root=store_root)] == [src.id]
    assert old_cache.exists() and old_marker.exists()
    new_id = make_repo_id(base, "main")
    assert not (store_root / "git_repos" / new_id).exists()
    assert not (store_root / "git_repos" / f"{new_id}.commit").exists()


def test_run_git_error_redacts_url_credentials(tmp_path: Path, monkeypatch):
    completed = subprocess.CompletedProcess(
        ["git"],
        returncode=1,
        stdout="",
        stderr="fatal: unable to access 'https://user:secret@example.com/repo/': 403\n",
    )
    monkeypatch.setattr(git_source.shutil, "which", lambda _name: "git")
    monkeypatch.setattr(git_source.subprocess, "run", lambda *_args, **_kwargs: completed)
    with pytest.raises(GitSourceError) as excinfo:
        git_source._run_git(["ls-remote", "--", "https://example.com/repo"], root=tmp_path)
    assert "secret" not in str(excinfo.value)
    assert "https://example.com/repo/" in str(excinfo.value)


def test_ui_branch_dropdown_branch_list_and_switch(monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication, QMessageBox

    app = QApplication.instance() or QApplication([])
    assert app is not None
    from lvjiang.ui import plugins_git_tab as git_tab_mod

    src = GitSourceRecord(
        id="gh1",
        url="https://github.com/wanda1416/yysls-chess",
        ref="main",
        last_commit="a" * 40,
        remote_commit="a" * 40,
    )
    monkeypatch.setattr(git_tab_mod, "list_git_sources", lambda: (src,))
    monkeypatch.setattr(git_tab_mod, "is_git_available", lambda: True)

    tab = git_tab_mod.ThirdPartyPluginsTab(
        installed_lookup=lambda: {},
        managed_enabled_lookup=lambda _pid: False,
    )
    assert tab._sources_table.item(0, 0).text() == src.url
    combo = tab._sources_table.cellWidget(0, 1)
    assert isinstance(combo, git_tab_mod.AutoWidthComboBox)
    assert combo.currentData() == "main"

    tab._on_branches_loaded(src.url, ("dev", "main"), "")
    assert [combo.itemData(i) for i in range(combo.count())] == ["", "dev", "main"]
    assert combo.currentData() == "main"

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        tab, "_start_switch_source_ref", lambda s, r: calls.append((s.id, r)),
    )
    monkeypatch.setattr(
        git_tab_mod, "exec_styled_message_box",
        lambda _box: QMessageBox.StandardButton.Yes,
    )
    combo.setCurrentIndex(combo.findData("dev"))
    tab._on_branch_selected(src, combo)
    assert calls == [("gh1", "dev")]

    calls.clear()
    monkeypatch.setattr(
        git_tab_mod, "exec_styled_message_box",
        lambda _box: QMessageBox.StandardButton.Cancel,
    )
    combo.setCurrentIndex(combo.findData("dev"))
    tab._on_branch_selected(src, combo)
    assert calls == []
    assert combo.currentData() == "main"

    new_record = GitSourceRecord(
        id="gh2",
        url=src.url,
        ref="dev",
        last_commit="b" * 40,
        remote_commit="b" * 40,
        scan_errors=("bad plugin.toml",),
    )
    monkeypatch.setattr(git_tab_mod, "list_git_sources", lambda: (new_record,))
    tab._on_source_switched("gh1", new_record)
    assert "dev" in tab._status_label.text()
    assert "bad plugin.toml" in tab._status_label.text()
    assert tab._branch_combos and next(iter(tab._branch_combos.values())).currentData() == "dev"
    tab.close()


def test_ui_branch_cache_refresh_busy_guard_and_lazy_load(monkeypatch):
    from types import SimpleNamespace

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication, QPushButton

    app = QApplication.instance() or QApplication([])
    assert app is not None
    from lvjiang.ui import plugins_git_tab as git_tab_mod

    src = GitSourceRecord(
        id="gh1",
        url="https://github.com/wanda1416/yysls-chess",
        ref="main",
        last_commit="a" * 40,
        remote_commit="a" * 40,
    )
    monkeypatch.setattr(git_tab_mod, "list_git_sources", lambda: (src,))
    monkeypatch.setattr(git_tab_mod, "is_git_available", lambda: True)
    monkeypatch.setattr(git_tab_mod, "get_managed_record", lambda _pid: None)

    tab = git_tab_mod.ThirdPartyPluginsTab(
        installed_lookup=lambda: {},
        managed_enabled_lookup=lambda _pid: False,
    )
    combo = tab._sources_table.cellWidget(0, 1)
    assert isinstance(combo, git_tab_mod.AutoWidthComboBox)

    requested: list[str] = []
    monkeypatch.setattr(tab, "_request_source_branches", lambda u: requested.append(u))
    combo.showPopup()
    assert requested == [src.url]
    assert combo._branches_loaded is False

    tab._branch_cache[src.url] = ("main",)
    tab._branch_errors[src.url] = "old error"
    tab._on_source_synced(src)
    assert src.url not in tab._branch_cache
    assert src.url not in tab._branch_errors

    class _FakeThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(git_tab_mod, "threading", SimpleNamespace(Thread=_FakeThread))
    tab._start_install_plugin(src.id, "demo", refresh=False)
    assert tab._busy_plugin_sources == {"demo": src.id}
    combo = tab._sources_table.cellWidget(0, 1)
    assert not combo.isEnabled()
    actions = tab._sources_table.cellWidget(0, 4)
    assert all(not btn.isEnabled() for btn in actions.findChildren(QPushButton))

    combo.set_branches(("dev", "main"))
    combo.setCurrentIndex(combo.findData("dev"))
    switched: list[tuple[str, str]] = []
    monkeypatch.setattr(
        tab, "_start_switch_source_ref", lambda s, r: switched.append((s.id, r)),
    )
    tab._on_branch_selected(src, combo)
    assert switched == []
    assert combo.currentData() == "main"

    checked: list[str] = []
    monkeypatch.setattr(
        git_tab_mod, "check_git_source_update", lambda sid: checked.append(sid),
    )
    tab._on_check_all_updates()
    assert checked == []
    assert tab._checking_all is False

    tab._on_install_done("demo", "0.1.0", False)
    assert tab._busy_plugin_sources == {}
    combo = tab._sources_table.cellWidget(0, 1)
    assert combo.isEnabled()
    tab.close()


def test_ui_request_source_branches_dedupes_and_caches(qtbot, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    assert app is not None
    from lvjiang.ui import plugins_git_tab as git_tab_mod

    src = GitSourceRecord(
        id="gh1",
        url="https://github.com/wanda1416/yysls-chess",
        ref="main",
        last_commit="a" * 40,
        remote_commit="a" * 40,
    )
    monkeypatch.setattr(git_tab_mod, "list_git_sources", lambda: (src,))
    monkeypatch.setattr(git_tab_mod, "is_git_available", lambda: True)
    calls: list[str] = []
    monkeypatch.setattr(
        git_tab_mod,
        "list_git_remote_branches",
        lambda url: (calls.append(url), ("dev", "main"))[1],
    )
    tab = git_tab_mod.ThirdPartyPluginsTab(
        installed_lookup=lambda: {},
        managed_enabled_lookup=lambda _pid: False,
    )
    with qtbot.waitSignal(tab._branches_loaded, timeout=3000) as blocker:
        tab._request_source_branches(src.url)
        tab._request_source_branches(src.url)
    assert calls == [src.url]
    qtbot.waitUntil(lambda: src.url in tab._branch_cache, timeout=3000)
    assert blocker.args == [src.url, ("dev", "main"), ""]
    assert tab._branch_cache[src.url] == ("dev", "main")
    tab.close()


def test_ui_busy_isolation_check_updates_and_modal_destruction_safety(qtbot, monkeypatch):
    from types import SimpleNamespace

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication, QMessageBox, QPushButton

    app = QApplication.instance() or QApplication([])
    assert app is not None
    from lvjiang.ui import plugins_git_tab as git_tab_mod

    src_a = GitSourceRecord(
        id=make_repo_id("https://github.com/user/repo-a", "main"),
        url="https://github.com/user/repo-a",
        ref="main",
        last_commit="a" * 40,
        remote_commit="a" * 40,
    )
    src_b = GitSourceRecord(
        id=make_repo_id("https://github.com/user/repo-b", "main"),
        url="https://github.com/user/repo-b",
        ref="main",
        last_commit="b" * 40,
        remote_commit="b" * 40,
    )
    monkeypatch.setattr(git_tab_mod, "list_git_sources", lambda: (src_a, src_b))
    monkeypatch.setattr(git_tab_mod, "is_git_available", lambda: True)

    started_threads: list[str] = []

    class _FakeThread:
        def __init__(self, *args, name="", **kwargs):
            self._name = name

        def start(self):
            started_threads.append(self._name)

    monkeypatch.setattr(git_tab_mod, "threading", SimpleNamespace(Thread=_FakeThread))
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        git_tab_mod.QMessageBox,
        "warning",
        lambda _parent, title, text: warnings.append((title, text)),
    )

    tab = git_tab_mod.ThirdPartyPluginsTab(
        installed_lookup=lambda: {},
        managed_enabled_lookup=lambda _pid: False,
    )
    qtbot.addWidget(tab)

    # 1. 源 A 切换分支期间，目标 (url, dev) 也被锁定，重复添加同 URL+dev 被拦截
    tab._start_switch_source_ref(src_a, "dev")
    target_dev_id = make_repo_id(src_a.url, "dev")
    assert src_a.id in tab._busy_sources
    assert target_dev_id in tab._busy_sources
    count_before = len(started_threads)
    tab._start_sync_source(src_a.url, "dev")
    assert len(started_threads) == count_before

    # 2. 另一个源 B 同步失败不得清空源 A 的忙标记
    tab._busy_sources.add(src_b.id)
    tab._on_source_failed(src_b.id, f"{src_b.url}@main", "boom")
    assert src_a.id in tab._busy_sources
    assert target_dev_id in tab._busy_sources
    assert src_b.id not in tab._busy_sources
    assert len(warnings) == 1

    # 释放源 A 切换忙态
    tab._on_source_switch_failed(src_a.id, "switch fail")
    assert src_a.id not in tab._busy_sources
    assert target_dev_id not in tab._busy_sources
    warnings.clear()

    # 3. 检查更新期间源进入忙态（分支下拉与操作按钮禁用），完成后恢复
    tab._on_check_all_updates()
    assert src_a.id in tab._checking_source_ids
    assert src_b.id in tab._checking_source_ids
    combo_a = tab._sources_table.cellWidget(0, 1)
    actions_a = tab._sources_table.cellWidget(0, 4)
    assert not combo_a.isEnabled()
    assert all(not btn.isEnabled() for btn in actions_a.findChildren(QPushButton))
    tab._on_updates_checked(2, 0, "")
    assert not tab._checking_source_ids
    combo_a = tab._sources_table.cellWidget(0, 1)
    assert combo_a.isEnabled()

    # 4. 分支确认框模态期间到达的刷表与失败告警延后派发，取消时不触发已销毁 combo 的 RuntimeError
    def _fake_modal_exec(_box):
        tab._on_updates_checked(2, 0, "")
        tab._on_source_failed(src_b.id, f"{src_b.url}@main", "modal err")
        QApplication.processEvents()
        return QMessageBox.StandardButton.Cancel

    monkeypatch.setattr(git_tab_mod, "exec_styled_message_box", _fake_modal_exec)
    combo_a.set_branches(("dev", "main"))
    combo_a.setCurrentIndex(combo_a.findData("dev"))
    tab._on_branch_selected(src_a, combo_a)
    # 模态期间未嵌套弹窗
    assert warnings == []
    qtbot.waitUntil(lambda: len(warnings) == 1, timeout=3000)
    assert tab._sources_table.cellWidget(0, 1).currentData() == "main"


def test_check_git_source_update_does_not_resurrect_removed_or_switched_source(tmp_path: Path, monkeypatch):
    store_root = tmp_path / "store"
    rec = GitSourceRecord(
        id=make_repo_id("https://github.com/user/demo", "main"),
        url="https://github.com/user/demo",
        ref="main",
        last_commit="1" * 40,
        remote_commit="1" * 40,
    )
    git_source._upsert_git_source(rec, root=store_root)

    def _ls_and_remove(*_args, **_kwargs):
        remove_git_source(rec.id, root=store_root)
        return "2" * 40

    monkeypatch.setattr(git_source, "ls_remote_commit", _ls_and_remove)
    updated = check_git_source_update(rec.id, root=store_root)
    assert updated.remote_commit == "2" * 40
    assert list_git_sources(root=store_root) == ()


def test_cross_repo_same_plugin_id_does_not_claim_update_in_git_tab(qtbot, tmp_path: Path, monkeypatch):
    from PyQt6.QtWidgets import QPushButton

    from lvjiang.runtime.plugins.git_source import (
        GitDiscoveredPlugin,
        is_git_plugin_update_available,
    )
    from lvjiang.runtime.plugins.store import ManagedPluginRecord
    from lvjiang.ui import plugins_git_tab as git_tab_mod

    src_a = GitSourceRecord(
        id=make_repo_id("https://github.com/user-a/plugins", "main"),
        url="https://github.com/user-a/plugins",
        ref="main",
        last_commit="a" * 40,
        remote_commit="a" * 40,
        plugins=(
            GitDiscoveredPlugin(
                id="demo_p", name="Demo", version="1.0.0", summary="", subpath="demo_p"
            ),
        ),
    )
    src_b = GitSourceRecord(
        id=make_repo_id("https://github.com/user-b/plugins", "main"),
        url="https://github.com/user-b/plugins",
        ref="main",
        last_commit="b" * 40,
        remote_commit="b" * 40,
        plugins=(
            GitDiscoveredPlugin(
                id="demo_p", name="Demo", version="1.0.0", summary="", subpath="demo_p"
            ),
        ),
    )
    managed_a = ManagedPluginRecord(
        id="demo_p",
        active="1.0.0-aaa",
        version="1.0.0",
        abi="py3-none-any",
        tier="public",
        sha256="aaa",
        installed_at="",
        directory=tmp_path,
        origin="git",
        git_url=src_a.url,
        git_ref="main",
        git_commit="a" * 40,
    )
    assert is_git_plugin_update_available(
        managed_a, source_commit="b" * 40, remote_version="1.0.0", source_ref="main", source_url=src_b.url
    ) is False

    monkeypatch.setattr(git_tab_mod, "list_git_sources", lambda: (src_a, src_b))
    monkeypatch.setattr(git_tab_mod, "is_git_available", lambda: True)
    monkeypatch.setattr(git_tab_mod, "get_managed_record", lambda pid: managed_a if pid == "demo_p" else None)

    tab = git_tab_mod.ThirdPartyPluginsTab(
        installed_lookup=lambda: {},
        managed_enabled_lookup=lambda _pid: True,
    )
    qtbot.addWidget(tab)

    assert "已安装" in tab._plugins_table.item(0, 4).text()
    assert "其他 Git 仓库" in tab._plugins_table.item(1, 4).text()
    btns_b = [b.text() for b in tab._plugins_table.cellWidget(1, 5).findChildren(QPushButton)]
    assert btns_b == ["安装"]
