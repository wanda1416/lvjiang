"""框架测试用的最小假插件。

框架（core / ui / workflows）测试验证的是「插件通过 plugin.toml / Registrar 声明
→ PluginHost 消费」这套机制，不应该借某个真实插件当载体：那样一旦插件改名、拆出
或没随包分发，框架测试就跟着坏，而且测试代码本身就在让框架「认识」插件。这里
提供一个与任何真实插件都无关的假插件 ``demo_app``：

- :func:`use_plugin_host`：把全局默认宿主替换为独立 ``PluginHost``；
- :func:`register_fake_plugin`：向指定 ``PluginHost`` 提交一个最小插件贡献；
- :func:`write_fake_app_package`：在磁盘上生成一个带 ``plugin.toml`` 的插件包目录，
  供子进程或 ``-reg name@path`` 路径加载。

真实插件自己的注册行为（它声明了哪些路径、通道、工作流）在各插件自己的测试目录
里验证，例如 ``tests/apps/yysls``。
"""
from __future__ import annotations

import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

from lvjiang.runtime import plugins
from lvjiang.runtime.plugins import (
    PLUGIN_API_VERSION,
    LoadedPlugin,
    PluginContext,
    PluginHost,
    PluginUIContext,
)
from lvjiang.runtime.plugins.registrar import PluginContributionBuffer

#: 假插件的插件 ID；刻意不与任何真实插件重名。
FAKE_APP_ID = "demo_app"
FAKE_APP_NAME = "示例插件"


def use_plugin_host(monkeypatch: pytest.MonkeyPatch, host: PluginHost) -> PluginHost:
    """用独立的 ``PluginHost`` 替换全局默认宿主。"""
    monkeypatch.setattr(plugins, "_DEFAULT_HOST", host)
    return host


def register_fake_plugin(
    host: PluginHost,
    *,
    plugin_id: str = FAKE_APP_ID,
    name: str = FAKE_APP_NAME,
    configure_core: Callable[[PluginContext], None] | None = None,
    configure_ui: Callable[[PluginUIContext], None] | None = None,
) -> PluginHost:
    """向 ``host`` 提交一个假插件的 core / ui 贡献。"""
    buf = PluginContributionBuffer(plugin_id=plugin_id)
    if configure_core is not None:
        configure_core(PluginContext(plugin_id, buf, host.capabilities))
    if configure_ui is not None:
        configure_ui(PluginUIContext(plugin_id, buf, host.capabilities))
    host.commit_buffer(
        buf,
        LoadedPlugin(
            id=plugin_id,
            name=name,
            version="1.0.0",
            source="test",
            api_version=PLUGIN_API_VERSION,
        ),
    )
    return host


def write_fake_app_package(
    root: Path,
    name: str = FAKE_APP_ID,
    *,
    toml_body: str = "",
    init_body: str = "",
    extra_files: dict[str, str] | None = None,
) -> Path:
    """在 ``root/name`` 写一个带 ``plugin.toml`` 的最小假插件包。"""
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    header = (
        "schema_version = 2\n"
        f"id = {name!r}\n"
        f"name = {name!r}\n"
        'version = "1.0.0"\n'
        "plugin_api = 2\n"
    )
    body = textwrap.dedent(toml_body).strip()
    manifest_text = header + ("\n" + body + "\n" if body else "")
    (directory / "plugin.toml").write_text(manifest_text, encoding="utf-8")
    init_source = textwrap.dedent(init_body).strip()
    (directory / "__init__.py").write_text(
        (init_source + "\n") if init_source else '"""Fake test plugin."""\n',
        encoding="utf-8",
    )
    for rel_path, content in (extra_files or {}).items():
        target = directory / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    return directory


@pytest.fixture
def fake_app(monkeypatch: pytest.MonkeyPatch):
    """在独立 ``PluginHost`` 中注册单个假插件的快捷夹具。"""
    host = use_plugin_host(monkeypatch, PluginHost())

    def register(
        *,
        plugin_id: str = FAKE_APP_ID,
        name: str = FAKE_APP_NAME,
        configure_core: Callable[[PluginContext], None] | None = None,
        configure_ui: Callable[[PluginUIContext], None] | None = None,
    ) -> PluginHost:
        return register_fake_plugin(
            host,
            plugin_id=plugin_id,
            name=name,
            configure_core=configure_core,
            configure_ui=configure_ui,
        )

    return register
