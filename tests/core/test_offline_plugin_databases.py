"""同步只携带已装配插件声明的数据库，不由通用层推断业务文件。"""
import sqlite3
import zipfile
from contextlib import closing

from lvjiang.runtime import offline_bundle
from lvjiang.runtime.plugins import PluginHost
from tests.fake_plugin import register_fake_plugin, use_plugin_host


def test_database_selection_uses_plugin_declarations(tmp_path, monkeypatch):
    host = use_plugin_host(monkeypatch, PluginHost())
    register_fake_plugin(
        host,
        plugin_id="sample",
        configure_core=lambda ctx: ctx.offline.add_database_files("sample.db"),
    )
    config = tmp_path / "config"
    (config / "system/layouts").mkdir(parents=True)
    (config / "system/layouts/android.yaml").write_text(
        "name: Android\n", encoding="utf-8")
    (config / "session/users").mkdir(parents=True)
    (config / "session/users/tester.json").write_text("{}", encoding="utf-8")
    for name in ("profile.db", "sample.db", "unregistered.db"):
        with closing(sqlite3.connect(config / "session" / name)) as database:
            database.execute("CREATE TABLE sample (value INTEGER)")
            database.commit()
    archive = tmp_path / "snapshot.zip"
    offline_bundle.build_offline_bundle(tmp_path, archive, username="tester", layout="android")
    with zipfile.ZipFile(archive) as package:
        assert "config/session/sample.db" in package.namelist()
        assert "config/session/unregistered.db" not in package.namelist()
        # profile.db 属于账号云端的总览数据，永远不进离线包。
        assert "config/session/profile.db" not in package.namelist()
    # 未装配插件时不携带其声明的数据库。
    use_plugin_host(monkeypatch, PluginHost())
    offline_bundle.build_offline_bundle(tmp_path, archive, username="tester", layout="android")
    with zipfile.ZipFile(archive) as package:
        assert "config/session/sample.db" not in package.namelist()
