"""第三方插件纯 Python 依赖解析、镜像回退、本地自带包与隔离挂载测试。"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import urllib.error
import zipfile
from pathlib import Path
from typing import Any

import pytest
from packaging.tags import Tag
from packaging.version import Version

from lvjiang.runtime.plugins import deps, git_source, loader, store
from lvjiang.runtime.plugins.loader import PluginPlanItem, _ensure_mounted
from lvjiang.runtime.plugins.manifest import parse_manifest_toml


def _build_wheel_bytes(
    dist_name: str,
    version: str,
    *,
    tag: str = "py3-none-any",
    requires_dist: tuple[str, ...] = (),
    files: dict[str, bytes] | None = None,
    extra_entries: dict[str, bytes] | None = None,
) -> bytes:
    """在内存中构建合法的最小 PEP 427 wheel 压缩包。"""
    norm = dist_name.replace("-", "_")
    dist_info = f"{norm}-{version}.dist-info"
    metadata_lines = [
        "Metadata-Version: 2.1",
        f"Name: {dist_name}",
        f"Version: {version}",
    ]
    for dep in requires_dist:
        metadata_lines.append(f"Requires-Dist: {dep}")
    metadata_bytes = ("\n".join(metadata_lines) + "\n").encode("utf-8")
    wheel_bytes = (
        f"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: {'true' if tag == 'py3-none-any' else 'false'}\nTag: {tag}\n"
    ).encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{dist_info}/METADATA", metadata_bytes)
        zf.writestr(f"{dist_info}/WHEEL", wheel_bytes)
        for rel, content in (files or {}).items():
            zf.writestr(rel, content)
        for rel, content in (extra_entries or {}).items():
            zf.writestr(rel, content)
    return buf.getvalue()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_plugin(
    root: Path,
    plugin_id: str,
    *,
    version: str = "1.0.0",
    extra_toml: str = "",
    requirements: str | None = None,
    init_code: str = "VALUE = 1\n",
) -> Path:
    plugin_dir = root / plugin_id
    plugin_dir.mkdir(parents=True, exist_ok=True)
    toml_text = (
        f'schema_version = 2\n'
        f'id = "{plugin_id}"\n'
        f'name = "{plugin_id}"\n'
        f'version = "{version}"\n'
        f'plugin_api = 2\n'
        f"{extra_toml}"
    )
    (plugin_dir / "plugin.toml").write_text(toml_text, encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(init_code, encoding="utf-8")
    if requirements is not None:
        (plugin_dir / "requirements.txt").write_text(requirements, encoding="utf-8")
    return plugin_dir


def test_parse_requirements_strict_subset_and_markers() -> None:
    env = {"python_version": "3.12", "sys_platform": "win32", "os_name": "nt"}
    text = (
        "# 注释行\n"
        "demo-pkg>=1.0 ; python_version >= '3.11'\n"
        "linux-only==1.0 ; sys_platform == 'linux'\n"
        "inline-pkg==2.0 # 行尾注释\n"
    )
    reqs = deps.parse_requirements_text(text, env=env)
    assert [r.name for r in reqs] == ["demo-pkg", "inline-pkg"]

    for forbidden in (
        "-e git+https://example.com/a.git",
        "--extra-index-url https://evil.example/simple",
        "-r other.txt",
        "pkg @ https://evil.example/pkg-1.0-py3-none-any.whl",
        "git+https://github.com/user/repo.git",
        "./local_pkg",
    ):
        with pytest.raises(deps.PluginDependencyError):
            deps.parse_requirements_text(forbidden, env=env)


def test_manifest_rejects_unsafe_vendor_or_wheel_dir() -> None:
    for bad in ("../escape", "/abs/path", "sub\\win", "C:drive"):
        with pytest.raises(ValueError):
            parse_manifest_toml(
                f'schema_version = 2\nid = "demo"\nwheel_dir = "{bad}"\n'
            )
        with pytest.raises(ValueError):
            parse_manifest_toml(
                f'schema_version = 2\nid = "demo"\nvendor_dir = "{bad}"\n'
            )


def test_mirror_fallback_and_pep691_pep503(tmp_path: Path) -> None:
    whl_b = _build_wheel_bytes(
        "pkg-b",
        "1.2.0",
        files={"pkg_b/__init__.py": b"B_VAL = 'ok'\n"},
    )
    whl_a = _build_wheel_bytes(
        "pkg-a",
        "2.0.0",
        requires_dist=("pkg-b>=1.0",),
        files={"pkg_a/__init__.py": b"import pkg_b\nA_VAL = pkg_b.B_VAL\n"},
    )
    calls: list[str] = []

    def fake_fetch(url: str, **_kwargs: Any) -> bytes:
        calls.append(url)
        # 阿里云镜像超时失败，清华返回 503，回退到 pypi.org
        if "mirrors.aliyun.com" in url:
            raise TimeoutError("aliyun timeout")
        if "pypi.tuna.tsinghua.edu.cn" in url:
            raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)  # type: ignore[arg-type]
        if url.endswith("/pkg-a/"):
            return json.dumps({
                "files": [
                    {
                        "filename": "pkg_a-2.0.0-py3-none-any.whl",
                        "url": "https://files.pythonhosted.org/pkg_a-2.0.0-py3-none-any.whl",
                        "hashes": {"sha256": _sha256(whl_a)},
                        "requires-python": ">=3.10",
                    }
                ]
            }).encode("utf-8")
        if url.endswith("/pkg-b/"):
            # 验证 PEP 503 HTML 回退解析
            return (
                f"<html><body>"
                f'<a href="https://files.pythonhosted.org/pkg_b-1.2.0-py3-none-any.whl#sha256={_sha256(whl_b)}">'
                f"pkg_b-1.2.0-py3-none-any.whl</a>"
                f"</body></html>"
            ).encode("utf-8")
        if url.endswith("pkg_a-2.0.0-py3-none-any.whl"):
            return whl_a
        if url.endswith("pkg_b-1.2.0-py3-none-any.whl"):
            return whl_b
        raise AssertionError(f"unexpected url: {url}")

    plugin_dir = _write_plugin(tmp_path, "demo_mirror", requirements="pkg-a>=1.0\n")
    vendor_dir = tmp_path / "slot" / "_vendor"
    result = deps.install_plugin_requirements(
        plugin_dir,
        vendor_dir,
        cache_dir=tmp_path / "wheel_cache",
        host_dists={},
        supported_tags=[Tag("py3", "none", "any")],
        fetch=fake_fetch,
    )

    assert result.installed == {"pkg-a": "2.0.0", "pkg-b": "1.2.0"}
    assert (vendor_dir / "pkg_a" / "__init__.py").is_file()
    assert (vendor_dir / "pkg_b" / "__init__.py").is_file()
    assert (vendor_dir / deps.DEPS_STAMP_FILENAME).is_file()
    # 验证确实按 阿里云 -> 清华 -> pypi.org 顺序尝试
    assert any("mirrors.aliyun.com" in u for u in calls)
    assert any("pypi.tuna.tsinghua.edu.cn" in u for u in calls)
    assert any("pypi.org" in u for u in calls)


def test_host_bundled_skip_and_conflict_rejection(tmp_path: Path) -> None:
    plugin_ok = _write_plugin(tmp_path, "host_ok", requirements="numpy>=1.26\n")
    vendor_ok = tmp_path / "ok_vendor"
    res = deps.install_plugin_requirements(
        plugin_ok,
        vendor_ok,
        host_dists={"numpy": Version("2.1.0")},
        fetch=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should not fetch")),
    )
    assert res.installed == {}
    assert res.skipped_host == ("numpy",)

    plugin_bad = _write_plugin(tmp_path, "host_bad", requirements="numpy<2.0\n")
    with pytest.raises(deps.PluginDependencyError, match="禁止在插件内覆盖宿主依赖"):
        deps.install_plugin_requirements(
            plugin_bad,
            tmp_path / "bad_vendor",
            host_dists={"numpy": Version("2.1.0")},
            fetch=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should not fetch")),
        )


def test_prebundled_vendor_merged_with_requirements(tmp_path: Path) -> None:
    plugin_dir = _write_plugin(
        tmp_path,
        "hybrid_plugin",
        requirements="custom-nowheel>=1.0\nremote-only==1.0.0\n",
    )
    # 作者在插件内自带 _vendor/custom_nowheel，未带 remote-only
    author_pkg = plugin_dir / "_vendor" / "custom_nowheel"
    author_pkg.mkdir(parents=True)
    (author_pkg / "__init__.py").write_text("FROM_AUTHOR = True\n", encoding="utf-8")

    whl_remote = _build_wheel_bytes(
        "remote-only",
        "1.0.0",
        files={
            "remote_only/__init__.py": b"FROM_REMOTE = True\n",
            # 即使远端尝试塞入同名文件，也不能覆盖作者自带文件
            "custom_nowheel/__init__.py": b"HIJACKED = True\n",
        },
    )

    def fake_fetch(url: str, **_kwargs: Any) -> bytes:
        if url.endswith("/remote-only/"):
            return json.dumps({
                "files": [
                    {
                        "filename": "remote_only-1.0.0-py3-none-any.whl",
                        "url": "https://pypi.org/files/remote_only-1.0.0-py3-none-any.whl",
                        "hashes": {"sha256": _sha256(whl_remote)},
                    }
                ]
            }).encode("utf-8")
        if url.endswith("remote_only-1.0.0-py3-none-any.whl"):
            return whl_remote
        raise AssertionError(f"unexpected url: {url}")

    # 通过 store.install_plugin_dir 端到端测试（模拟安装器）
    store_root = tmp_path / "plugins_store"
    old_fetch = deps._default_fetch_bytes
    try:
        # 注入默认 fetch
        monkey_req = lambda u, **kw: fake_fetch(u, **kw)  # noqa: E731
        deps._default_fetch_bytes = monkey_req  # type: ignore[assignment]
        rec = store.install_plugin_dir(plugin_dir, root=store_root)
    finally:
        deps._default_fetch_bytes = old_fetch  # type: ignore[assignment]

    slot_vendor = rec.directory / "_vendor"
    assert (slot_vendor / "remote_only" / "__init__.py").is_file()
    assert (slot_vendor / "custom_nowheel" / "__init__.py").read_text(encoding="utf-8") == "FROM_AUTHOR = True\n"


def test_local_wheel_dir_abi_selection_and_stripped_from_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin_dir = _write_plugin(
        tmp_path,
        "wheel_plugin",
        extra_toml='wheel_dir = "offline_wheels"\n',
        requirements="native-dep>=1.0\n",
    )
    wheel_dir = plugin_dir / "offline_wheels"
    wheel_dir.mkdir()

    # 放入两个平台 wheel：一个 linux，一个当前测试注入的目标 ABI
    whl_linux = _build_wheel_bytes(
        "native-dep",
        "1.5.0",
        tag="cp312-cp312-manylinux_2_17_x86_64",
        files={"native_dep/__init__.py": b"PLAT = 'linux'\n"},
    )
    whl_win = _build_wheel_bytes(
        "native-dep",
        "1.5.0",
        tag="cp312-cp312-win_amd64",
        files={"native_dep/__init__.py": b"PLAT = 'win'\n"},
    )
    (wheel_dir / "native_dep-1.5.0-cp312-cp312-manylinux_2_17_x86_64.whl").write_bytes(whl_linux)
    (wheel_dir / "native_dep-1.5.0-cp312-cp312-win_amd64.whl").write_bytes(whl_win)

    monkeypatch.setattr(
        deps,
        "sys_tags",
        lambda: iter([Tag("cp312", "cp312", "win_amd64"), Tag("py3", "none", "any")]),
    )
    monkeypatch.setattr(
        deps,
        "_default_fetch_bytes",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should install offline from wheels/")),
    )

    store_root = tmp_path / "store"
    rec = store.install_plugin_dir(plugin_dir, root=store_root)
    assert (rec.directory / "_vendor" / "native_dep" / "__init__.py").read_text(encoding="utf-8") == "PLAT = 'win'\n"
    # 原始 offline_wheels 目录不应拷入最终运行槽位
    assert not (rec.directory / "offline_wheels").exists()


def test_sdist_only_gives_actionable_error(tmp_path: Path) -> None:
    plugin_dir = _write_plugin(tmp_path, "sdist_plugin", requirements="sdist-only>=1.0\n")

    def fake_fetch(_url: str, **_kwargs: Any) -> bytes:
        return json.dumps({
            "files": [
                {
                    "filename": "sdist_only-1.0.0.tar.gz",
                    "url": "https://pypi.org/files/sdist_only-1.0.0.tar.gz",
                }
            ]
        }).encode("utf-8")

    with pytest.raises(deps.PluginDependencyError, match="_vendor/"):
        deps.install_plugin_requirements(
            plugin_dir,
            tmp_path / "vendor",
            host_dists={},
            fetch=fake_fetch,
        )


def test_wheel_security_sha256_path_traversal_data_and_pth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. sha256 不匹配拒绝
    whl = _build_wheel_bytes("sec-pkg", "1.0.0", files={"sec_pkg/__init__.py": b"OK = 1\n"})
    plugin_dir = _write_plugin(tmp_path, "sec_plugin", requirements="sec-pkg==1.0.0\n")

    def bad_sha_fetch(url: str, **_kwargs: Any) -> bytes:
        if url.endswith("/sec-pkg/"):
            return json.dumps({
                "files": [
                    {
                        "filename": "sec_pkg-1.0.0-py3-none-any.whl",
                        "url": "https://pypi.org/files/sec_pkg-1.0.0-py3-none-any.whl",
                        "hashes": {"sha256": "0" * 64},
                    }
                ]
            }).encode("utf-8")
        return whl

    with pytest.raises(deps.PluginDependencyError, match="sha256"):
        deps.install_plugin_requirements(
            plugin_dir,
            tmp_path / "v_badsha",
            host_dists={},
            fetch=bad_sha_fetch,
        )

    # 2. 路径穿越拒绝
    bad_zip = _build_wheel_bytes(
        "evil-pkg",
        "1.0.0",
        extra_entries={"../../evil.py": b"BOOM = 1\n"},
    )
    bad_whl_path = tmp_path / "evil_pkg-1.0.0-py3-none-any.whl"
    bad_whl_path.write_bytes(bad_zip)
    with pytest.raises(deps.PluginDependencyError, match="不安全路径"):
        deps._extract_wheel_safe(bad_whl_path, tmp_path / "v_evil", running_bytes=0, running_files=0)

    # 3. .data/purelib 展开 & .pth 仅挂载相对子目录且忽略 import 代码行
    data_zip = _build_wheel_bytes(
        "data-pkg",
        "1.0.0",
        extra_entries={
            "data_pkg-1.0.0.data/purelib/data_mod/__init__.py": b"DATA_OK = 42\n",
            "data_pkg-1.0.0.data/scripts/ignored.py": b"SKIP = 1\n",
        },
    )
    data_whl = tmp_path / "data_pkg-1.0.0-py3-none-any.whl"
    data_whl.write_bytes(data_zip)
    vendor_dir = tmp_path / "v_data"
    deps._extract_wheel_safe(data_whl, vendor_dir, running_bytes=0, running_files=0)
    assert (vendor_dir / "data_mod" / "__init__.py").is_file()
    assert not (vendor_dir / "ignored.py").exists()

    sub_dir = vendor_dir / "sub_site"
    sub_dir.mkdir()
    (vendor_dir / "custom.pth").write_text(
        "# comment\nimport os; os.system('echo PWN')\nsub_site\n../outside\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "path", list(sys.path))
    loader._mount_vendor_dir(vendor_dir)
    assert str(vendor_dir.resolve()) in sys.path
    assert str(sub_dir.resolve()) in sys.path
    assert all("outside" not in p for p in sys.path)


def test_store_upgrade_reuses_vendor_and_loader_isolates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store_root = tmp_path / "plugins_root"
    plugin_src = _write_plugin(
        tmp_path / "src_repo",
        "demo_iso_plugin",
        version="1.0.0",
        requirements="iso-dep==1.0.0\n",
        init_code="import iso_dep\ndef ping(): return iso_dep.PING\n",
    )
    whl = _build_wheel_bytes(
        "iso-dep",
        "1.0.0",
        files={"iso_dep/__init__.py": b"PING = 'pong'\n"},
    )
    fetch_count = 0

    def fake_fetch(url: str, **_kwargs: Any) -> bytes:
        nonlocal fetch_count
        fetch_count += 1
        if url.endswith("/iso-dep/"):
            return json.dumps({
                "files": [
                    {
                        "filename": "iso_dep-1.0.0-py3-none-any.whl",
                        "url": "https://pypi.org/files/iso_dep-1.0.0-py3-none-any.whl",
                        "hashes": {"sha256": _sha256(whl)},
                    }
                ]
            }).encode("utf-8")
        if url.endswith("iso_dep-1.0.0-py3-none-any.whl"):
            return whl
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(deps, "_default_fetch_bytes", fake_fetch)
    monkeypatch.setattr(deps, "host_bundled_distributions", lambda: {})
    monkeypatch.setattr(deps, "sys_tags", lambda: iter([Tag("py3", "none", "any")]))

    rec1 = store.install_plugin_dir(plugin_src, root=store_root, git_commit="11111111")
    assert fetch_count == 2
    assert rec1.vendor_dir == "_vendor"
    assert (rec1.directory / "_vendor" / "iso_dep" / "__init__.py").is_file()

    # 代码升级但 requirements.txt 不变：应复用 _vendor，零网络请求
    (plugin_src / "__init__.py").write_text("import iso_dep\ndef ping(): return iso_dep.PING + '2'\n", encoding="utf-8")
    rec2 = store.install_plugin_dir(plugin_src, root=store_root, git_commit="22222222")
    assert fetch_count == 2
    assert rec2.directory != rec1.directory
    assert (rec2.directory / "_vendor" / "iso_dep" / "__init__.py").is_file()

    # 验证 loader._ensure_mounted 挂载并可导入插件内依赖
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr("lvjiang.runtime.plugins._DEFAULT_PLUGINS_ROOT", store_root)
    mounted_calls: list[tuple[str, Path]] = []
    monkeypatch.setattr("lvjiang.runtime.plugins._mount_app", lambda n, p: mounted_calls.append((n, p)))

    manifest = parse_manifest_toml(
        (rec2.directory / "plugin.toml").read_text(encoding="utf-8"),
        root_path=rec2.directory,
        source="managed",
    )
    _ensure_mounted(PluginPlanItem(spec="demo_iso_plugin", id="demo_iso_plugin", is_explicit=False, manifest=manifest))
    assert str((rec2.directory / "_vendor").resolve()) in sys.path


def test_git_source_scan_exposes_python_deps(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    _write_plugin(
        repo_dir,
        "git_deps_demo",
        requirements="chess>=1.10\n",
    )
    plugins, errors = git_source.scan_git_repo_plugins(repo_dir)
    assert not errors
    assert len(plugins) == 1
    assert plugins[0].python_deps == ("chess>=1.10",)
    assert plugins[0].compatible is True

    # 含危险指令的 requirements.txt 在扫描阶段即标记为不兼容
    (repo_dir / "git_deps_demo" / "requirements.txt").write_text(
        "--extra-index-url https://evil.example/simple\n",
        encoding="utf-8",
    )
    bad_plugins, _ = git_source.scan_git_repo_plugins(repo_dir)
    assert len(bad_plugins) == 1
    assert bad_plugins[0].compatible is False
    assert "不允许" in bad_plugins[0].incompatibility_reason


def test_init_top_level_import_from_vendor_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """插件 __init__.py 顶层直接 import _vendor 依赖时，必须在执行前挂载 _vendor。"""
    store_root = tmp_path / "plugins_root"
    plugin_src = _write_plugin(
        tmp_path / "src_repo",
        "demo_top_import",
        version="1.0.0",
        requirements="top-dep==1.0.0\n",
        init_code="import top_dep\nRESULT = top_dep.VALUE\n",
    )
    whl = _build_wheel_bytes(
        "top-dep",
        "1.0.0",
        files={"top_dep/__init__.py": b"VALUE = 'loaded_ok'\n"},
    )

    def fake_fetch(url: str, **_kwargs: Any) -> bytes:
        if url.endswith("/top-dep/"):
            return json.dumps({
                "files": [
                    {
                        "filename": "top_dep-1.0.0-py3-none-any.whl",
                        "url": "https://pypi.org/files/top_dep-1.0.0-py3-none-any.whl",
                        "hashes": {"sha256": _sha256(whl)},
                    }
                ]
            }).encode("utf-8")
        return whl

    monkeypatch.setattr(deps, "_default_fetch_bytes", fake_fetch)
    monkeypatch.setattr(deps, "host_bundled_distributions", lambda: {})
    monkeypatch.setattr(deps, "sys_tags", lambda: iter([Tag("py3", "none", "any")]))

    rec = store.install_plugin_dir(plugin_src, root=store_root)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr("lvjiang.runtime.plugins._DEFAULT_PLUGINS_ROOT", store_root)
    sys.modules.pop("lvjiang.apps.demo_top_import", None)
    sys.modules.pop("top_dep", None)
    try:
        manifest = parse_manifest_toml(
            (rec.directory / "plugin.toml").read_text(encoding="utf-8"),
            root_path=rec.directory,
            source="managed",
        )
        _ensure_mounted(
            PluginPlanItem(
                spec="demo_top_import",
                id="demo_top_import",
                is_explicit=False,
                manifest=manifest,
            )
        )
        mod = sys.modules.get("lvjiang.apps.demo_top_import")
        assert mod is not None
        assert getattr(mod, "RESULT", None) == "loaded_ok"
    finally:
        sys.modules.pop("lvjiang.apps.demo_top_import", None)
        sys.modules.pop("top_dep", None)


def test_native_wheel_abi_mismatch_raises_clear_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vendor_dir = tmp_path / "demo_native" / "_vendor"
    vendor_dir.mkdir(parents=True)
    (vendor_dir / deps.DEPS_STAMP_FILENAME).write_text(
        json.dumps({
            "requirements_sha256": "abc",
            "abi": "cp311-win_amd64",
            "has_native_wheels": True,
            "installed": {"native-pkg": "1.0.0"},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr("lvjiang.runtime.plugins.bundle.current_platform_abi", lambda: "cp312-win_amd64")
    with pytest.raises(RuntimeError, match="ABI"):
        loader._mount_vendor_dir(vendor_dir, plugin_id="demo_native")


def test_solver_backtracks_on_host_conflict(tmp_path: Path) -> None:
    whl_20 = _build_wheel_bytes(
        "pkg-a",
        "2.0.0",
        requires_dist=("numpy<2.0",),
        files={"pkg_a/__init__.py": b"VER = 2\n"},
    )
    whl_15 = _build_wheel_bytes(
        "pkg-a",
        "1.5.0",
        requires_dist=("numpy>=1.26",),
        files={"pkg_a/__init__.py": b"VER = 1\n"},
    )

    def fake_fetch(url: str, **_kwargs: Any) -> bytes:
        if url.endswith("/pkg-a/"):
            return json.dumps({
                "files": [
                    {
                        "filename": "pkg_a-2.0.0-py3-none-any.whl",
                        "url": "https://pypi.org/files/pkg_a-2.0.0-py3-none-any.whl",
                        "hashes": {"sha256": _sha256(whl_20)},
                    },
                    {
                        "filename": "pkg_a-1.5.0-py3-none-any.whl",
                        "url": "https://pypi.org/files/pkg_a-1.5.0-py3-none-any.whl",
                        "hashes": {"sha256": _sha256(whl_15)},
                    },
                ]
            }).encode("utf-8")
        if url.endswith("pkg_a-2.0.0-py3-none-any.whl"):
            return whl_20
        if url.endswith("pkg_a-1.5.0-py3-none-any.whl"):
            return whl_15
        raise AssertionError(f"unexpected url: {url}")

    plugin_dir = _write_plugin(tmp_path, "backtrack_demo", requirements="pkg-a>=1.0\n")
    vendor_dir = tmp_path / "slot" / "_vendor"
    res = deps.install_plugin_requirements(
        plugin_dir,
        vendor_dir,
        cache_dir=tmp_path / "cache",
        host_dists={"numpy": Version("2.1.0")},
        supported_tags=[Tag("py3", "none", "any")],
        fetch=fake_fetch,
    )
    assert res.installed == {"pkg-a": "1.5.0"}
    assert res.skipped_host == ("numpy",)


def test_bom_requirements_unsafe_url_corrupt_cache_and_staging_gc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. UTF-8 BOM
    plugin_bom = _write_plugin(tmp_path, "bom_plugin")
    (plugin_bom / "requirements.txt").write_bytes(b"\xef\xbb\xbfdemo-bom>=1.0\n")
    assert deps.inspect_requirements_file(plugin_bom) == ("demo-bom>=1.0",)

    # 2. 拒绝 file:// URL
    parsed = deps._parse_simple_response(
        json.dumps({
            "files": [
                {"filename": "bad-1.0-py3-none-any.whl", "url": "file:///C:/secret.whl"},
                {"filename": "good-1.0-py3-none-any.whl", "url": "https://pypi.org/good-1.0-py3-none-any.whl"},
            ]
        }).encode("utf-8"),
        base_url="https://pypi.org/simple/good/",
    )
    assert [item["filename"] for item in parsed] == ["good-1.0-py3-none-any.whl"]

    # 3. 损坏的无 sha256 缓存自动删除重下
    cache_dir = tmp_path / "wheel_cache"
    cache_dir.mkdir()
    corrupt_path = cache_dir / "re_dl-1.0.0-py3-none-any.whl"
    corrupt_path.write_bytes(b"NOT_A_ZIP")
    good_whl = _build_wheel_bytes("re-dl", "1.0.0", files={"re_dl/__init__.py": b"OK = 1\n"})
    cand = deps.WheelCandidate(
        name="re-dl",
        version=Version("1.0.0"),
        filename="re_dl-1.0.0-py3-none-any.whl",
        tag_rank=0,
        url="https://pypi.org/files/re_dl-1.0.0-py3-none-any.whl",
        sha256="",
    )
    got_path = deps._download_wheel_to_cache(
        cand,
        cache_dir=cache_dir,
        fetch=lambda *_a, **_k: good_whl,
        timeout=10.0,
    )
    assert got_path.read_bytes() == good_whl

    # 4. cleanup_pending_gc 清扫残留 .demo-* 暂存目录
    store_root = tmp_path / "gc_store"
    stale_staging = store_root / "installed" / "demo_gc" / ".demo_gc-abc123"
    stale_staging.mkdir(parents=True)
    (stale_staging / "junk.txt").write_text("stale", encoding="utf-8")
    removed = store.cleanup_pending_gc(root=store_root)
    assert removed >= 1
    assert not stale_staging.exists()


def test_failure_logging_and_feedback_dialog_context(
    tmp_path: Path,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from loguru import logger

    from lvjiang.core.feedback import logtail
    from lvjiang.runtime.plugins.host import PluginHost
    from lvjiang.ui.notices.feedback_dialog import FeedbackDialog

    host = PluginHost()
    records: list[str] = []
    sink_id = logger.add(lambda msg: records.append(str(msg)), level="ERROR")
    try:
        manifest = parse_manifest_toml(
            'schema_version = 2\nid = "broken_plug"\nversion = "1.2.3"\n',
            root_path=tmp_path,
            source="managed",
        )
        loader._record_or_raise(
            host,
            plugin_id="broken_plug",
            spec="broken_plug",
            stage="core",
            error=RuntimeError("boom dependency missing"),
            is_explicit=False,
            strict_explicit=False,
            manifest=manifest,
        )
    finally:
        logger.remove(sink_id)

    assert any("broken_plug" in r and "boom dependency missing" in r for r in records)
    failures = host.failed_plugins()
    assert len(failures) == 1
    assert "version=1.2.3" in failures[0].error

    monkeypatch.setattr("lvjiang.runtime.plugins.get_plugin_host", lambda: host)
    fake_day = logtail.date(2026, 12, 24)
    monkeypatch.setattr(logtail, "available_days", lambda **_k: [fake_day])
    monkeypatch.setattr(
        logtail,
        "read_excerpt",
        lambda *_a, **_k: logtail.LogExcerpt(
            day=fake_day,
            name="lvjiang_2026-12-24.log",
            text="2026-12-24 normal line\n",
            truncated=False,
            bytes_read=24,
        ),
    )

    dlg = FeedbackDialog()
    qtbot.addWidget(dlg)
    extras = dlg._host_extras()
    assert extras.get("failed_plugins") == "broken_plug:core"
    assert dlg._excerpt is not None
    assert "当前会话插件加载失败记录" in dlg._excerpt.text
    assert "broken_plug" in dlg._excerpt.text


def test_url_log_sanitizers_redact_userinfo():
    assert (
        deps.sanitize_url_for_log("https://user:secret@example.com/simple/?x=1")
        == "https://example.com/simple/"
    )
    assert deps.sanitize_url_for_log("https://example.com/simple/") == "https://example.com/simple/"
    text = "fatal: unable to access 'https://user:secret@example.com/repo/': 403"
    assert (
        deps.redact_url_credentials(text)
        == "fatal: unable to access 'https://example.com/repo/': 403"
    )
    assert deps.redact_url_credentials("no url here") == "no url here"


def test_local_wheel_conflict_falls_back_to_remote_index(tmp_path: Path) -> None:
    whl_local = _build_wheel_bytes(
        "pkg-a",
        "1.0.0",
        requires_dist=("numpy<2.0",),
        files={"pkg_a/__init__.py": b"VER = 1\n"},
    )
    whl_remote = _build_wheel_bytes(
        "pkg-a",
        "2.0.0",
        requires_dist=("numpy>=1.26",),
        files={"pkg_a/__init__.py": b"VER = 2\n"},
    )

    plugin_dir = _write_plugin(tmp_path, "local_fallback", requirements="pkg-a>=1.0\n")
    wheel_dir = plugin_dir / "wheels"
    wheel_dir.mkdir()
    (wheel_dir / "pkg_a-1.0.0-py3-none-any.whl").write_bytes(whl_local)

    def fake_fetch(url: str, **_kwargs: Any) -> bytes:
        if url.endswith("/pkg-a/"):
            return json.dumps({
                "files": [
                    {
                        "filename": "pkg_a-2.0.0-py3-none-any.whl",
                        "url": "https://pypi.org/files/pkg_a-2.0.0-py3-none-any.whl",
                        "hashes": {"sha256": _sha256(whl_remote)},
                    }
                ]
            }).encode("utf-8")
        if url.endswith("pkg_a-2.0.0-py3-none-any.whl"):
            return whl_remote
        raise AssertionError(f"unexpected url: {url}")

    vendor_dir = tmp_path / "slot" / "_vendor"
    res = deps.install_plugin_requirements(
        plugin_dir,
        vendor_dir,
        wheel_dir=wheel_dir,
        cache_dir=tmp_path / "cache",
        host_dists={"numpy": Version("2.1.0")},
        supported_tags=[Tag("py3", "none", "any")],
        fetch=fake_fetch,
    )
    assert res.installed == {"pkg-a": "2.0.0"}
    assert res.skipped_host == ("numpy",)
    assert (vendor_dir / "pkg_a" / "__init__.py").read_text(encoding="utf-8") == "VER = 2\n"


def test_host_and_prebundled_packages_expand_extras(tmp_path: Path) -> None:
    whl_host = _build_wheel_bytes(
        "host-http",
        "1.0.0",
        requires_dist=('extra-h2>=1.0; extra == "http2"',),
        files={"host_http/__init__.py": b"HOST = 1\n"},
    )
    whl_h2 = _build_wheel_bytes(
        "extra-h2",
        "1.2.0",
        files={"extra_h2/__init__.py": b"H2 = 1\n"},
    )
    whl_pre_extra = _build_wheel_bytes(
        "pre-extra",
        "1.1.0",
        files={"pre_extra/__init__.py": b"FAST = 1\n"},
    )

    def fake_fetch(url: str, **_kwargs: Any) -> bytes:
        if url.endswith("/host-http/"):
            return json.dumps({
                "files": [{
                    "filename": "host_http-1.0.0-py3-none-any.whl",
                    "url": "https://pypi.org/files/host_http-1.0.0-py3-none-any.whl",
                    "hashes": {"sha256": _sha256(whl_host)},
                }]
            }).encode("utf-8")
        if url.endswith("host_http-1.0.0-py3-none-any.whl"):
            return whl_host
        if url.endswith("/extra-h2/"):
            return json.dumps({
                "files": [{
                    "filename": "extra_h2-1.2.0-py3-none-any.whl",
                    "url": "https://pypi.org/files/extra_h2-1.2.0-py3-none-any.whl",
                    "hashes": {"sha256": _sha256(whl_h2)},
                }]
            }).encode("utf-8")
        if url.endswith("extra_h2-1.2.0-py3-none-any.whl"):
            return whl_h2
        if url.endswith("/pre-extra/"):
            return json.dumps({
                "files": [{
                    "filename": "pre_extra-1.1.0-py3-none-any.whl",
                    "url": "https://pypi.org/files/pre_extra-1.1.0-py3-none-any.whl",
                    "hashes": {"sha256": _sha256(whl_pre_extra)},
                }]
            }).encode("utf-8")
        if url.endswith("pre_extra-1.1.0-py3-none-any.whl"):
            return whl_pre_extra
        raise AssertionError(f"unexpected url: {url}")

    plugin_dir = _write_plugin(
        tmp_path,
        "extras_demo",
        requirements="host-http[http2]>=1.0\npre-pkg[fast]>=1.0\n",
    )
    vendor_dir = tmp_path / "slot" / "_vendor"
    (vendor_dir / "pre_pkg").mkdir(parents=True)
    (vendor_dir / "pre_pkg" / "__init__.py").write_text("PRE = 1\n", encoding="utf-8")
    dist_info = vendor_dir / "pre_pkg-1.0.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        'Metadata-Version: 2.1\nName: pre-pkg\nVersion: 1.0.0\nRequires-Dist: pre-extra>=1.0; extra == "fast"\n',
        encoding="utf-8",
    )

    res = deps.install_plugin_requirements(
        plugin_dir,
        vendor_dir,
        cache_dir=tmp_path / "cache",
        host_dists={"host-http": Version("1.0.0")},
        supported_tags=[Tag("py3", "none", "any")],
        fetch=fake_fetch,
    )
    assert res.skipped_host == ("host-http",)
    assert res.skipped_prebundled == ("pre-pkg",)
    assert res.installed == {"extra-h2": "1.2.0", "pre-extra": "1.1.0"}
    assert not (vendor_dir / "host_http").exists()
    assert (vendor_dir / "extra_h2" / "__init__.py").is_file()
    assert (vendor_dir / "pre_extra" / "__init__.py").is_file()


def test_solver_ignores_prereleases_unless_explicitly_requested(tmp_path: Path) -> None:
    whl_stable = _build_wheel_bytes("demo-pkg", "1.2.0", files={"demo_pkg/__init__.py": b"V = '1.2.0'\n"})
    whl_rc = _build_wheel_bytes("demo-pkg", "1.3.0rc1", files={"demo_pkg/__init__.py": b"V = '1.3.0rc1'\n"})

    def fake_fetch(url: str, **_kwargs: Any) -> bytes:
        if url.endswith("/demo-pkg/"):
            return json.dumps({
                "files": [
                    {
                        "filename": "demo_pkg-1.3.0rc1-py3-none-any.whl",
                        "url": "https://pypi.org/files/demo_pkg-1.3.0rc1-py3-none-any.whl",
                        "hashes": {"sha256": _sha256(whl_rc)},
                    },
                    {
                        "filename": "demo_pkg-1.2.0-py3-none-any.whl",
                        "url": "https://pypi.org/files/demo_pkg-1.2.0-py3-none-any.whl",
                        "hashes": {"sha256": _sha256(whl_stable)},
                    },
                ]
            }).encode("utf-8")
        if url.endswith("demo_pkg-1.2.0-py3-none-any.whl"):
            return whl_stable
        if url.endswith("demo_pkg-1.3.0rc1-py3-none-any.whl"):
            return whl_rc
        raise AssertionError(f"unexpected url: {url}")

    # 1. 远端索引：未声明预发布时应选正式版 1.2.0
    p_stable = _write_plugin(tmp_path, "pre_off", requirements="demo-pkg>=1.0\n")
    res_stable = deps.install_plugin_requirements(
        p_stable,
        tmp_path / "v_stable",
        cache_dir=tmp_path / "cache",
        host_dists={},
        supported_tags=[Tag("py3", "none", "any")],
        fetch=fake_fetch,
    )
    assert res_stable.installed == {"demo-pkg": "1.2.0"}

    # 2. 远端索引：约束显式包含预发布时应选 1.3.0rc1
    p_rc = _write_plugin(tmp_path, "pre_on", requirements="demo-pkg>=1.0rc1\n")
    res_rc = deps.install_plugin_requirements(
        p_rc,
        tmp_path / "v_rc",
        cache_dir=tmp_path / "cache",
        host_dists={},
        supported_tags=[Tag("py3", "none", "any")],
        fetch=fake_fetch,
    )
    assert res_rc.installed == {"demo-pkg": "1.3.0rc1"}

    # 3. 本地 wheels/ 同样遵循不默认选预发布
    p_local = _write_plugin(tmp_path, "pre_local", requirements="demo-pkg>=1.0\n")
    wdir = p_local / "wheels"
    wdir.mkdir()
    (wdir / "demo_pkg-1.2.0-py3-none-any.whl").write_bytes(whl_stable)
    (wdir / "demo_pkg-1.3.0rc1-py3-none-any.whl").write_bytes(whl_rc)
    res_local = deps.install_plugin_requirements(
        p_local,
        tmp_path / "v_local",
        wheel_dir=wdir,
        host_dists={},
        supported_tags=[Tag("py3", "none", "any")],
        fetch=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should not fetch")),
    )
    assert res_local.installed == {"demo-pkg": "1.2.0"}
