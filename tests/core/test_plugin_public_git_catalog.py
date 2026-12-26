"""测试插件中心预置官方公开 Git 仓库源（app.yaml plugins.public_git_repos）。"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from lvjiang.runtime.plugins.git_source import is_git_available, list_git_sources
from lvjiang.runtime.plugins.store import (
    download_and_install_plugin,
    fetch_remote_catalog,
    is_offer_update_available,
    official_public_git_repos,
)


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _write_plugin(repo: Path, plugin_id: str, name: str, version: str, body: str = "VALUE = 1\n") -> None:
    pdir = repo / plugin_id
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "plugin.toml").write_text(
        f'schema_version = 2\nid = "{plugin_id}"\nname = "{name}"\n'
        f'version = "{version}"\nplugin_api = 2\ntier = "public"\n'
        f'abi = "py3-none-any"\nenvironments = ["desktop"]\n',
        encoding="utf-8",
    )
    (pdir / "__init__.py").write_text(body, encoding="utf-8")


def test_official_public_git_repos_reads_app_yaml_preset() -> None:
    repos = official_public_git_repos()
    assert repos
    assert repos[0] == ("https://github.com/wanda1416/yysls-plugins.git", "")


@pytest.mark.skipif(not is_git_available(), reason="需要系统 git CLI")
def test_fetch_and_install_from_public_git_repo_main_branch_only(tmp_path: Path) -> None:
    remote = tmp_path / "remote_plugins"
    remote.mkdir()
    _git(["init", "-b", "main"], remote)
    _git(["config", "user.email", "test@example.com"], remote)
    _git(["config", "user.name", "Tester"], remote)

    _write_plugin(remote, "demo_public", "演示公开插件", "1.0.0", "VALUE = 1\n")
    _git(["add", "."], remote)
    _git(["commit", "-m", "initial main"], remote)

    # 在 dev 分支新增未发布插件，默认只读主分支时不应暴露给线上用户
    _git(["checkout", "-b", "dev"], remote)
    _write_plugin(remote, "demo_dev_only", "仅开发分支插件", "0.1.0")
    _git(["add", "."], remote)
    _git(["commit", "-m", "dev wip"], remote)
    _git(["checkout", "main"], remote)

    store_root = tmp_path / "store"
    remote_url = remote.resolve().as_uri()
    offers = fetch_remote_catalog(
        public_url="",
        member_url="",
        public_git_repos=((remote_url, ""),),
        root=store_root,
    )

    assert [o.id for o in offers] == ["demo_public"]
    offer = offers[0]
    assert offer.tier == "public"
    assert offer.version == "1.0.0"
    assert offer.git_url == remote_url
    assert offer.git_ref == ""
    assert offer.git_commit
    # 不污染第三方 Git 源列表
    assert list_git_sources(root=store_root) == ()

    # 通过插件中心安装，origin 应为 "store"
    rec = download_and_install_plugin(offer, root=store_root)
    assert rec.id == "demo_public"
    assert rec.origin == "store"
    assert rec.git_commit == offer.git_commit
    assert not is_offer_update_available(rec, offer)

    # 主分支推送新提交（即使版本号未变），插件中心应识别到可更新
    _write_plugin(remote, "demo_public", "演示公开插件", "1.0.0", "VALUE = 2\n")
    _git(["add", "."], remote)
    _git(["commit", "-m", "hotfix main"], remote)

    offers_after = fetch_remote_catalog(
        public_url="",
        member_url="",
        public_git_repos=((remote_url, ""),),
        root=store_root,
    )
    assert len(offers_after) == 1
    assert offers_after[0].git_commit != offer.git_commit
    assert is_offer_update_available(rec, offers_after[0])


def test_catalog_merge_prefers_higher_version_then_site_over_public_git(tmp_path: Path) -> None:
    """同名插件按版本号优先；版本号相同时 site 优先于公开 Git 仓库。"""
    import json
    from types import SimpleNamespace

    git_plugins = (
        SimpleNamespace(
            id="same_ver",
            name="同版本插件",
            summary="",
            version="1.0.3",
            abi="py3-none-any",
            requires=(),
            subpath="same_ver",
            compatible=True,
        ),
        SimpleNamespace(
            id="git_newer",
            name="Git 更新插件",
            summary="",
            version="1.0.4",
            abi="py3-none-any",
            requires=(),
            subpath="git_newer",
            compatible=True,
        ),
        SimpleNamespace(
            id="site_newer",
            name="Site 更新插件",
            summary="",
            version="1.0.2",
            abi="py3-none-any",
            requires=(),
            subpath="site_newer",
            compatible=True,
        ),
    )

    def _fake_git_fetcher(url: str, ref: str, **_kwargs):
        return (url, ref, "deadbeef" * 5, git_plugins)

    site_index = {
        "schema_version": 1,
        "tier": "public",
        "catalog_revision": 1,
        "plugins": [
            {
                "id": "same_ver",
                "name": "同版本插件",
                "tier": "public",
                "releases": [
                    {
                        "version": "1.0.3",
                        "plugin_api": 2,
                        "abi": "py3-none-any",
                        "url": "https://example.com/same_ver-1.0.3.zip",
                        "sha256": "0" * 64,
                    }
                ],
            },
            {
                "id": "git_newer",
                "name": "Git 更新插件",
                "tier": "public",
                "releases": [
                    {
                        "version": "1.0.3",
                        "plugin_api": 2,
                        "abi": "py3-none-any",
                        "url": "https://example.com/git_newer-1.0.3.zip",
                        "sha256": "1" * 64,
                    }
                ],
            },
            {
                "id": "site_newer",
                "name": "Site 更新插件",
                "tier": "public",
                "releases": [
                    {
                        "version": "1.0.3",
                        "plugin_api": 2,
                        "abi": "py3-none-any",
                        "url": "https://example.com/site_newer-1.0.3.zip",
                        "sha256": "2" * 64,
                    }
                ],
            },
        ],
    }

    def _fake_fetch(url: str, **_kwargs) -> bytes:
        del url
        return json.dumps(site_index).encode("utf-8")

    offers = fetch_remote_catalog(
        fetch=_fake_fetch,
        public_url="https://example.com/public/index.json",
        member_url="",
        public_git_repos=(("https://github.com/wanda1416/yysls-plugins.git", ""),),
        git_repo_fetcher=_fake_git_fetcher,
        root=tmp_path / "store",
    )
    by_id = {o.id: o for o in offers}

    # 相同版本号：site > public repo
    assert by_id["same_ver"].version == "1.0.3"
    assert by_id["same_ver"].git_url == ""
    assert by_id["same_ver"].url == "https://example.com/same_ver-1.0.3.zip"

    # public repo 版本号更高：public repo 胜出
    assert by_id["git_newer"].version == "1.0.4"
    assert by_id["git_newer"].git_url == "https://github.com/wanda1416/yysls-plugins.git"

    # site 版本号更高：site 胜出
    assert by_id["site_newer"].version == "1.0.3"
    assert by_id["site_newer"].git_url == ""
    assert by_id["site_newer"].url == "https://example.com/site_newer-1.0.3.zip"
