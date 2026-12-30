"""发行包只读预置种子（``data/plugins_seed``）与构建期预安装脚本测试。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

from lvjiang.runtime.plugins.store import (
    active_managed_plugin_dir,
    get_managed_record,
    install_plugin_dir,
    load_store_state,
    seed_managed_plugins,
    uninstall_managed_plugin,
)


def _write_fake_plugin(root: Path, folder: str, plugin_id: str, version: str = "1.0.0") -> Path:
    plugin_dir = root / folder
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "__init__.py").write_text(f'VERSION = "{version}"\n', encoding="utf-8")
    (plugin_dir / "plugin.toml").write_text(
        "\n".join([
            "schema_version = 2",
            f'id = "{plugin_id}"',
            f'name = "{plugin_id}"',
            f'version = "{version}"',
            "plugin_api = 2",
            "",
        ]),
        encoding="utf-8",
    )
    return plugin_dir


def _load_preinstall_module():
    script = Path(__file__).resolve().parents[2] / "packaging" / "preinstall_plugins.py"
    spec = importlib.util.spec_from_file_location("lvjiang_preinstall_plugins", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_seed_managed_plugins_fresh_preserves_hot_update_and_respects_uninstall(tmp_path):
    src_v1 = tmp_path / "src_v1"
    p_alpha_v1 = _write_fake_plugin(src_v1, "alpha_plug", "alpha_plug", "1.0.0")
    p_beta_v1 = _write_fake_plugin(src_v1, "beta_plug", "beta_plug", "1.0.0")

    seed_v1 = tmp_path / "seed_v1"
    install_plugin_dir(
        p_alpha_v1,
        root=seed_v1,
        origin="git",
        git_url="https://github.com/example/yysls-plugins.git",
        git_subpath="alpha_plug",
        git_commit="1111111111111111111111111111111111111111",
    )
    install_plugin_dir(
        p_beta_v1,
        root=seed_v1,
        origin="git",
        git_url="https://github.com/example/yysls-plugins.git",
        git_subpath="beta_plug",
        git_commit="1111111111111111111111111111111111111111",
    )

    store_root = tmp_path / "user_plugins"

    # 1. 首次启动：两个种子插件全部初始化进受管存储，且保留 git 来源元数据
    seeded = seed_managed_plugins(seed_v1, store_root=store_root)
    assert seeded == ("alpha_plug", "beta_plug")
    rec_alpha = get_managed_record("alpha_plug", root=store_root)
    assert rec_alpha is not None
    assert rec_alpha.version == "1.0.0"
    assert rec_alpha.origin == "git"
    assert rec_alpha.git_url == "https://github.com/example/yysls-plugins.git"
    assert rec_alpha.git_commit == "1111111111111111111111111111111111111111"
    assert active_managed_plugin_dir("alpha_plug", root=store_root) is not None

    # 2. 幂等重跑：无变化
    assert seed_managed_plugins(seed_v1, store_root=store_root) == ()

    # 3. 用户通过插件中心把 alpha_plug 热更新到 1.2.0，并主动卸载 beta_plug
    src_v12 = tmp_path / "src_v12"
    p_alpha_v12 = _write_fake_plugin(src_v12, "alpha_plug", "alpha_plug", "1.2.0")
    install_plugin_dir(
        p_alpha_v12,
        root=store_root,
        origin="git",
        git_url="https://github.com/example/yysls-plugins.git",
        git_subpath="alpha_plug",
        git_commit="2222222222222222222222222222222222222222",
    )
    assert uninstall_managed_plugin("beta_plug", root=store_root) is True

    # 再次启动遇到旧种子 v1：不得覆盖热更新的 1.2.0，也不得把已卸载的 beta_plug 强行装回来
    assert seed_managed_plugins(seed_v1, store_root=store_root) == ()
    rec_alpha_after = get_managed_record("alpha_plug", root=store_root)
    assert rec_alpha_after is not None and rec_alpha_after.version == "1.2.0"
    assert get_managed_record("beta_plug", root=store_root) is None

    # 4. 新版安装包携带 alpha_plug 1.1.0（仍低于 1.2.0）和 beta_plug 1.1.0（高于已卸载的 1.0.0）
    src_v11 = tmp_path / "src_v11"
    p_alpha_v11 = _write_fake_plugin(src_v11, "alpha_plug", "alpha_plug", "1.1.0")
    p_beta_v11 = _write_fake_plugin(src_v11, "beta_plug", "beta_plug", "1.1.0")
    seed_v11 = tmp_path / "seed_v11"
    install_plugin_dir(p_alpha_v11, root=seed_v11, origin="git", git_url="https://github.com/example/yysls-plugins.git")
    install_plugin_dir(p_beta_v11, root=seed_v11, origin="git", git_url="https://github.com/example/yysls-plugins.git")

    seeded_upgrade = seed_managed_plugins(seed_v11, store_root=store_root)
    assert seeded_upgrade == ("beta_plug",)
    assert get_managed_record("alpha_plug", root=store_root).version == "1.2.0"
    assert get_managed_record("beta_plug", root=store_root).version == "1.1.0"
    state = load_store_state(store_root)
    assert state["seeded_versions"]["alpha_plug"] == "1.1.0"
    assert state["seeded_versions"]["beta_plug"] == "1.1.0"


def test_seed_managed_plugins_missing_dir_is_noop(tmp_path):
    assert seed_managed_plugins(tmp_path / "no_such_seed", store_root=tmp_path / "store") == ()


def test_preinstall_script_filters_include_and_writes_git_metadata(tmp_path):
    mod = _load_preinstall_module()
    source_repo = tmp_path / "yysls-plugins"
    _write_fake_plugin(source_repo, "alpha_plug", "alpha_plug", "1.0.0")
    _write_fake_plugin(source_repo, "beta_plug", "beta_plug", "1.0.0")
    _write_fake_plugin(source_repo, "optional_plug", "optional_plug", "1.0.0")
    (source_repo / "tests").mkdir(parents=True)
    (source_repo / "tests" / "__init__.py").write_text("", encoding="utf-8")

    output_seed = tmp_path / "dist" / "data" / "plugins_seed"
    rc = mod.main([
        "--source", str(source_repo),
        "--output", str(output_seed),
        "--git-url", "https://github.com/wanda1416/yysls-plugins.git",
        "--git-commit", "abcdef1234567890abcdef1234567890abcdef12",
        "--include", "alpha_plug,beta_plug",
    ])
    assert rc == 0

    rec_alpha = get_managed_record("alpha_plug", root=output_seed)
    rec_beta = get_managed_record("beta_plug", root=output_seed)
    assert rec_alpha is not None
    assert rec_beta is not None
    assert get_managed_record("optional_plug", root=output_seed) is None
    assert rec_alpha.origin == "git"
    assert rec_alpha.git_url == "https://github.com/wanda1416/yysls-plugins.git"
    assert rec_alpha.git_subpath == "alpha_plug"
    assert rec_alpha.git_commit == "abcdef1234567890abcdef1234567890abcdef12"
