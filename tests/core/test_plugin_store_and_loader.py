"""阶段 2 测试：受管插件本地存储、不可变升级/pending_gc、远端下载解密、授权门禁与 _vendor 挂载。"""
from __future__ import annotations

import base64
import io
import json
import os
import sys
import zipfile

import pytest

from lvjiang.core.config.protected_remote import ProtectedAccess
from lvjiang.runtime.plugins.bundle import digest, encrypt_plugin_archive
from lvjiang.runtime.plugins.host import PluginHost
from lvjiang.runtime.plugins.loader import load_core_plugins, plan_plugins
from lvjiang.runtime.plugins.store import (
    active_managed_plugin_dir,
    cleanup_pending_gc,
    download_and_install_plugin,
    fetch_remote_catalog,
    get_managed_record,
    install_plugin_zip,
    list_managed_plugin_ids,
    uninstall_managed_plugin,
)


def _make_zip(
    plugin_id: str,
    *,
    version: str = "1.0.0",
    tier: str = "public",
    required_features: list[str] | None = None,
    vendor_dir: str = "",
    extra_files: dict[str, bytes] | None = None,
) -> bytes:
    feats = required_features or []
    feats_toml = ", ".join(f'"{f}"' for f in feats)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{plugin_id}/__init__.py", b"")
        zf.writestr(
            f"{plugin_id}/plugin.toml",
            (
                f'schema_version = 1\n'
                f'id = "{plugin_id}"\n'
                f'name = "测试插件"\n'
                f'version = "{version}"\n'
                f'plugin_api = 2\n'
                f'min_host_version = "0.15.28"\n'
                f'tier = "{tier}"\n'
                f'required_features = [{feats_toml}]\n'
                f'abi = "py3-none-any"\n'
                f'vendor_dir = "{vendor_dir}"\n'
                f'environments = ["desktop"]\n'
                f'[entrypoints]\n'
                f'core = "lvjiang.apps.{plugin_id}.plugin:register_core"\n'
            ).encode("utf-8"),
        )
        extras = extra_files or {}
        default_plugin_py = f"{plugin_id}/plugin.py"
        if default_plugin_py not in extras:
            zf.writestr(
                default_plugin_py,
                b"def register_core(ctx):\n    pass\n",
            )
        for rel, data in extras.items():
            zf.writestr(rel, data)
    return buf.getvalue()


def test_managed_store_immutable_install_upgrade_gc_and_uninstall(tmp_path):
    v1_zip = _make_zip("sample_pub", version="1.0.0", tier="public")
    rec1 = install_plugin_zip(v1_zip, root=tmp_path)
    assert rec1.version == "1.0.0"
    assert rec1.directory.is_dir()
    assert active_managed_plugin_dir("sample_pub", root=tmp_path) == rec1.directory
    assert list_managed_plugin_ids(root=tmp_path) == ("sample_pub",)

    # 升级到 1.1.0：写入新版本目录，旧目录进入 pending_gc 不立即删
    v2_zip = _make_zip("sample_pub", version="1.1.0", tier="public")
    rec2 = install_plugin_zip(v2_zip, root=tmp_path)
    assert rec2.version == "1.1.0"
    assert rec2.directory != rec1.directory
    assert rec1.directory.exists()
    assert active_managed_plugin_dir("sample_pub", root=tmp_path) == rec2.directory

    # 启动前 cleanup_pending_gc 清理旧目录
    cleaned = cleanup_pending_gc(root=tmp_path)
    assert cleaned == 1
    assert not rec1.directory.exists()
    assert rec2.directory.exists()

    # 卸载
    assert uninstall_managed_plugin("sample_pub", root=tmp_path) is True
    assert get_managed_record("sample_pub", root=tmp_path) is None
    assert list_managed_plugin_ids(root=tmp_path) == ()


def test_fetch_catalog_and_download_public_and_member_plugins(tmp_path):
    pub_zip = _make_zip("open_tool", version="1.0.0", tier="public")
    mem_zip = _make_zip("pro_tool", version="2.0.0", tier="member", required_features=["lv1"])
    aes_key = os.urandom(32)
    mem_enc = encrypt_plugin_archive(mem_zip, aes_key, os.urandom(12))

    pub_index = {
        "schema_version": 1,
        "catalog_revision": 1,
        "plugins": [{
            "id": "open_tool",
            "name": "公开工具",
            "summary": "免激活",
            "tier": "public",
            "environments": ["desktop"],
            "releases": [{
                "version": "1.0.0",
                "plugin_api": 2,
                "min_host_version": "0.15.28",
                "abi": "py3-none-any",
                "url": "https://example.invalid/open_tool.zip",
                "sha256": digest(pub_zip),
                "size_bytes": len(pub_zip),
            }],
        }],
    }
    mem_index = {
        "schema_version": 1,
        "catalog_revision": 3,
        "plugins": [{
            "id": "pro_tool",
            "name": "会员工具",
            "summary": "需 Lv1",
            "tier": "member",
            "required_level": 1,
            "required_features": ["lv1"],
            "environments": ["desktop"],
            "releases": [{
                "version": "2.0.0",
                "plugin_api": 2,
                "min_host_version": "0.15.28",
                "abi": "py3-none-any",
                "key_id": "plg_pro_tool_abcdef01",
                "url": "https://example.invalid/pro_tool.bin",
                "sha256": digest(mem_enc),
                "size_bytes": len(mem_enc),
            }],
        }],
    }

    blobs = {
        "https://example.invalid/public/index.json": json.dumps(pub_index).encode("utf-8"),
        "https://example.invalid/member/index.json": json.dumps(mem_index).encode("utf-8"),
        "https://example.invalid/open_tool.zip": pub_zip,
        "https://example.invalid/pro_tool.bin": mem_enc,
    }

    def fake_fetch(url: str, *, max_bytes: int, timeout: float) -> bytes:
        return blobs[url]

    offers = fetch_remote_catalog(
        fetch=fake_fetch,
        public_url="https://example.invalid/public/index.json",
        member_url="https://example.invalid/member/index.json",
        host_version="0.15.30",
        root=tmp_path,
    )
    assert [o.id for o in offers] == ["open_tool", "pro_tool"]

    # 公开插件免激活直接安装
    rec_pub = download_and_install_plugin(offers[0], root=tmp_path, fetch=fake_fetch)
    assert rec_pub.id == "open_tool" and rec_pub.tier == "public"

    # 会员插件未提供激活凭据时拒绝
    with pytest.raises(PermissionError, match="Lv1"):
        download_and_install_plugin(offers[1], root=tmp_path, fetch=fake_fetch, access=None)

    # 提供有效授权响应后解密安装
    access = ProtectedAccess(service="https://auth.invalid", code="TEST-CODE", serial="")

    def fake_grant(service: str, route: str, body: dict, *, timeout: float) -> dict:
        assert route == "/v1/key"
        assert body["key_id"] == "plg_pro_tool_abcdef01"
        return {
            "key": base64.b64encode(aes_key).decode("ascii"),
            "sha256": digest(mem_enc),
            "min_app_version": "0.15.28",
            "config_version": 3,
        }

    rec_mem = download_and_install_plugin(
        offers[1],
        root=tmp_path,
        fetch=fake_fetch,
        access=access,
        request_grant=fake_grant,
    )
    assert rec_mem.id == "pro_tool" and rec_mem.version == "2.0.0" and rec_mem.tier == "member"


def test_loader_entitlement_gate_and_vendor_sys_path_mount(tmp_path, monkeypatch):
    import lvjiang.runtime.plugins as plugins_pkg

    monkeypatch.setattr(plugins_pkg, "_DEFAULT_PLUGINS_ROOT", tmp_path)

    pkg_zip = _make_zip(
        "vendored_pro",
        version="1.0.0",
        tier="member",
        required_features=["lv1"],
        vendor_dir="_vendor",
        extra_files={
            "vendored_pro/_vendor/fake_vendor_mod.py": b"VALUE = 42\n",
            "vendored_pro/plugin.py": (
                b"def register_core(ctx):\n"
                b"    import fake_vendor_mod\n"
                b"    assert fake_vendor_mod.VALUE == 42\n"
            ),
        },
    )
    rec = install_plugin_zip(pkg_zip, root=tmp_path)
    expected_vendor = str(rec.directory / "_vendor")

    # 无 Lv1 授权时被跳过（cause="entitlement"），不导入代码
    host_denied = PluginHost()
    plan_denied = plan_plugins(
        ["vendored_pro"],
        host=host_denied,
        environment="desktop",
        check_entitlement=lambda feat: False,
    )
    assert plan_denied.items == ()
    skipped = host_denied.skipped_plugins()
    assert len(skipped) == 1 and skipped[0].cause == "entitlement"

    # 有 Lv1 授权时成功挂载并把 _vendor 追加到 sys.path 末尾
    host_ok = PluginHost()
    plan_ok = plan_plugins(
        ["vendored_pro"],
        host=host_ok,
        environment="desktop",
        check_entitlement=lambda feat: feat == "lv1",
    )
    assert [item.id for item in plan_ok.items] == ["vendored_pro"]
    try:
        load_core_plugins(plan_ok, host=host_ok)
        assert "vendored_pro" in host_ok.app_ids()
        assert expected_vendor in sys.path
        assert sys.path[0] != expected_vendor
    finally:
        if expected_vendor in sys.path:
            sys.path.remove(expected_vendor)
        for mod_name in list(sys.modules):
            if mod_name in {"fake_vendor_mod", "lvjiang.apps.vendored_pro", "lvjiang.apps.vendored_pro.plugin"}:
                sys.modules.pop(mod_name, None)


def test_rollback_clears_pending_gc_and_cleanup_skips_active_slot(tmp_path):
    from lvjiang.runtime.plugins.store import (
        cleanup_pending_gc,
        get_managed_record,
        load_store_state,
    )

    zip_v1 = _make_zip("roll_p", version="1.0.0")
    zip_v2 = _make_zip("roll_p", version="1.1.0")
    rec1 = install_plugin_zip(zip_v1, root=tmp_path)
    install_plugin_zip(zip_v2, root=tmp_path)
    rec3 = install_plugin_zip(zip_v1, root=tmp_path)

    state = load_store_state(tmp_path)
    assert f"roll_p/{rec1.active}" not in state.get("pending_gc", [])
    # 即使状态里残留了当前激活槽位，cleanup_pending_gc 也不得误删它
    state["pending_gc"].append(f"roll_p/{rec3.active}")
    (tmp_path / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    cleanup_pending_gc(root=tmp_path)
    assert rec3.directory.is_dir()
    current = get_managed_record("roll_p", root=tmp_path)
    assert current is not None and current.active == rec3.active


def test_is_offer_update_available_ignores_different_git_repo(tmp_path):
    from lvjiang.runtime.plugins.store import (
        ManagedPluginRecord,
        RemotePluginOffer,
        is_offer_update_available,
    )

    rec = ManagedPluginRecord(
        id="demo_p",
        active="1.0.0-aaa",
        version="1.0.0",
        abi="py3-none-any",
        tier="public",
        sha256="aaa",
        installed_at="",
        directory=tmp_path,
        origin="git",
        git_url="https://github.com/fork/plugins",
        git_ref="main",
        git_commit="111111111111",
    )
    other_repo_offer = RemotePluginOffer(
        id="demo_p",
        name="Demo",
        summary="",
        tier="public",
        version="1.0.0",
        abi="py3-none-any",
        url="https://github.com/official/plugins",
        sha256="",
        size_bytes=0,
        git_url="https://github.com/official/plugins",
        git_ref="main",
        git_commit="222222222222",
    )
    assert is_offer_update_available(rec, other_repo_offer) is False
