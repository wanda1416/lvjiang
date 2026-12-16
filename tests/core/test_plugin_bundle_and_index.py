"""插件分层分发协议（阶段 1）测试：清单扩展、安全校验、加密信封、版本选包与构建/发布脚本。"""
from __future__ import annotations

import importlib.util
import io
import os
import stat
import zipfile
from pathlib import Path

import pytest

from lvjiang.runtime.plugins.bundle import (
    decrypt_plugin_archive,
    digest,
    encrypt_plugin_archive,
    parse_plugin_index,
    select_plugin_release,
    validate_plugin_archive,
)
from lvjiang.runtime.plugins.manifest import (
    check_manifest_compatibility,
    parse_manifest_toml,
)

ROOT = Path(__file__).resolve().parents[2]


def _make_plugin_zip(
    plugin_id: str = "demo_plugin",
    *,
    tier: str = "member",
    version: str = "1.0.0",
    extra_files: dict[str, bytes] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{plugin_id}/__init__.py", b"")
        zf.writestr(
            f"{plugin_id}/plugin.toml",
            (
                f'schema_version = 1\n'
                f'id = "{plugin_id}"\n'
                f'name = "示例插件"\n'
                f'summary = "用于测试的插件"\n'
                f'version = "{version}"\n'
                f'plugin_api = 2\n'
                f'min_host_version = "0.15.28"\n'
                f'tier = "{tier}"\n'
                f'required_features = ["lv1"]\n'
                f'abi = "py3-none-any"\n'
                f'environments = ["desktop"]\n'
            ).encode("utf-8"),
        )
        for rel, content in (extra_files or {}).items():
            zf.writestr(rel, content)
    return buf.getvalue()


def test_manifest_parses_distribution_fields_and_max_host_version():
    manifest = parse_manifest_toml(
        'schema_version = 1\n'
        'id = "demo_plg"\n'
        'name = "演示"\n'
        'summary = "简介"\n'
        'version = "1.2.0"\n'
        'plugin_api = 2\n'
        'min_host_version = "0.15.20"\n'
        'max_host_version_exclusive = "0.16.0"\n'
        'tier = "member"\n'
        'required_features = ["lv1"]\n'
        'abi = "cp312-win_amd64"\n'
        'vendor_dir = "_vendor"\n'
    )
    assert manifest.tier == "member"
    assert manifest.required_features == ("lv1",)
    assert manifest.abi == "cp312-win_amd64"
    assert manifest.vendor_dir == "_vendor"
    assert manifest.summary == "简介"
    assert check_manifest_compatibility(manifest, host_version="0.15.28") is None
    assert check_manifest_compatibility(manifest, host_version="0.15.19") is not None
    assert check_manifest_compatibility(manifest, host_version="0.16.0") is not None

    with pytest.raises(ValueError, match="tier"):
        parse_manifest_toml('schema_version = 1\nid = "bad"\ntier = "vip"\n')


def test_validate_and_encrypt_decrypt_plugin_archive():
    raw_zip = _make_plugin_zip("demo_plugin", tier="member")
    manifest = validate_plugin_archive(raw_zip, expected_plugin_id="demo_plugin")
    assert manifest.id == "demo_plugin"
    assert manifest.tier == "member"

    key = os.urandom(32)
    nonce = os.urandom(12)
    encrypted = encrypt_plugin_archive(raw_zip, key, nonce)
    assert decrypt_plugin_archive(encrypted, key, expected_plugin_id="demo_plugin") == raw_zip

    # 篡改密文必须拒绝
    tampered = bytearray(encrypted)
    tampered[-1] ^= 0xFF
    with pytest.raises(ValueError, match="认证失败"):
        decrypt_plugin_archive(bytes(tampered), key)

    # 路径穿越与符号链接必须拒绝
    bad_zip = _make_plugin_zip("demo_plugin", extra_files={"../escape.py": b"x"})
    with pytest.raises(ValueError, match="不安全路径"):
        validate_plugin_archive(bad_zip)

    link_buf = io.BytesIO()
    with zipfile.ZipFile(link_buf, "w") as zf:
        zf.writestr("demo_plugin/__init__.py", b"")
        zf.writestr("demo_plugin/plugin.toml", b'schema_version = 1\nid = "demo_plugin"\n')
        info = zipfile.ZipInfo("demo_plugin/link.py")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, b"/etc/passwd")
    with pytest.raises(ValueError, match="符号链接"):
        validate_plugin_archive(link_buf.getvalue())


def test_select_plugin_release_decouples_from_host_minor_releases():
    sha = digest(b"sample")
    index = parse_plugin_index(
        {
            "schema_version": 1,
            "catalog_revision": 2,
            "plugins": [
                {
                    "id": "flow_schedule",
                    "name": "任务调度",
                    "tier": "member",
                    "environments": ["desktop", "headless"],
                    "releases": [
                        {
                            "version": "1.0.0",
                            "plugin_api": 2,
                            "min_host_version": "0.15.28",
                            "max_host_version_exclusive": "",
                            "abi": "py3-none-any",
                            "key_id": "plg_flow_schedule_11111111",
                            "url": "https://example.invalid/1.bin",
                            "sha256": sha,
                            "size_bytes": 100,
                        },
                        {
                            "version": "1.1.0",
                            "plugin_api": 2,
                            "min_host_version": "0.16.0",
                            "max_host_version_exclusive": "",
                            "abi": "py3-none-any",
                            "key_id": "plg_flow_schedule_22222222",
                            "url": "https://example.invalid/2.bin",
                            "sha256": sha,
                            "size_bytes": 120,
                        },
                    ],
                }
            ],
        },
        expected_tier="member",
    )
    entry = index["plugins"][0]
    # 宿主从 0.15.28 升级到 0.15.40，无需重打插件仍命中 1.0.0
    assert select_plugin_release(entry, host_version="0.15.28")["version"] == "1.0.0"
    assert select_plugin_release(entry, host_version="0.15.40")["version"] == "1.0.0"
    # 宿主升到 0.16.2 自动选到 1.1.0
    assert select_plugin_release(entry, host_version="0.16.2")["version"] == "1.1.0"
    # 宿主低于 min_host_version 不兼容
    assert select_plugin_release(entry, host_version="0.15.20") is None


def test_build_and_publish_scripts_end_to_end(tmp_path):
    # 构造临时插件源码目录
    src_plugins = tmp_path / "plugins"
    demo = src_plugins / "demo_plugin"
    demo.mkdir(parents=True)
    (demo / "__init__.py").write_text("", encoding="utf-8")
    (demo / "plugin.toml").write_text(
        'schema_version = 1\n'
        'id = "demo_plugin"\n'
        'name = "演示插件"\n'
        'summary = "测试构建与发布"\n'
        'version = "1.0.0"\n'
        'plugin_api = 2\n'
        'min_host_version = "0.15.28"\n'
        'tier = "member"\n'
        'required_features = ["lv1"]\n'
        'abi = "py3-none-any"\n'
        'environments = ["desktop"]\n',
        encoding="utf-8",
    )

    # 加载并执行 build_plugin.py
    build_script = ROOT / "scripts/plugins/build_plugin.py"
    spec = importlib.util.spec_from_file_location("build_plugin", build_script)
    assert spec and spec.loader
    build_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build_mod)

    dist_dir = tmp_path / "dist"
    assert build_mod.main([
        "--plugins-dir", str(src_plugins),
        "--output", str(dist_dir),
        "--plugin", "demo_plugin",
    ]) == 0
    zip_path = dist_dir / "demo_plugin-1.0.0-py3-none-any.zip"
    meta_path = dist_dir / "demo_plugin-1.0.0-py3-none-any.meta.json"
    assert zip_path.is_file() and meta_path.is_file()

    # 若本机存在 admin 源码，同时验证 publish_plugin_artifact（公开与会员双通道）
    admin_src = ROOT / "admin/src"
    if admin_src.is_dir():
        import lvjiang

        admin_pkg = str(admin_src / "lvjiang")
        if admin_pkg not in lvjiang.__path__:
            lvjiang.__path__.append(admin_pkg)
        from lvjiang.admin.publishing.plugins import publish_plugin_artifact
        site_dir = tmp_path / "site"
        registered_keys: list[dict] = []

        class FakeCloud:
            def post(self, route: str, payload: dict) -> dict:
                assert route == "keys/register"
                registered_keys.append(payload)
                return {"ok": True}

        res_member = publish_plugin_artifact(
            zip_path,
            site_dir=site_dir,
            cloud=FakeCloud(),
            channel="member",
        )
        assert res_member.channel == "member"
        assert (site_dir / res_member.package_rel_path).is_file()
        assert (site_dir / "lvjiang/plugin/member/index.json").is_file()
        assert len(registered_keys) == 1
        assert registered_keys[0]["key_id"] == res_member.key_id

        # 仍声明 required_features 的 member 包不可直接发往 public 通道
        with pytest.raises(ValueError, match="required_features"):
            publish_plugin_artifact(
                zip_path,
                site_dir=site_dir,
                channel="public",
            )

        # 公开通道插件：plugin.toml 声明 tier = "public" 且无 required_features
        pub_demo = src_plugins / "public_demo"
        pub_demo.mkdir(parents=True)
        (pub_demo / "__init__.py").write_text("", encoding="utf-8")
        (pub_demo / "plugin.toml").write_text(
            'schema_version = 1\n'
            'id = "public_demo"\n'
            'name = "公开演示插件"\n'
            'summary = "测试公开通道构建与发布"\n'
            'version = "1.0.0"\n'
            'plugin_api = 2\n'
            'min_host_version = "0.15.28"\n'
            'tier = "public"\n'
            'required_features = []\n'
            'abi = "py3-none-any"\n'
            'environments = ["desktop"]\n',
            encoding="utf-8",
        )
        assert build_mod.main([
            "--plugins-dir", str(src_plugins),
            "--output", str(dist_dir),
            "--plugin", "public_demo",
        ]) == 0
        pub_zip_path = dist_dir / "public_demo-1.0.0-py3-none-any.zip"
        assert pub_zip_path.is_file()

        res_public = publish_plugin_artifact(
            pub_zip_path,
            site_dir=site_dir,
            channel="public",
        )
        assert res_public.channel == "public"
        assert (site_dir / res_public.package_rel_path).is_file()
        assert (site_dir / "lvjiang/plugin/public/index.json").is_file()
