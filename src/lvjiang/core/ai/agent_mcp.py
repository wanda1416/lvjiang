"""Local MCP protocol & plugin provider registry (pure stdlib).

实际传输实现（``LocalMCPServer`` 及其 ``mcp`` / ``uvicorn`` / ``pydantic`` 依赖）
由会员插件 ``mcp_server`` 在加载时通过 ``register_mcp_server_factory`` 注册。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

LV1_REQUIRED_MESSAGE = "MCP 功能需要激活 Lv1，请在设置的「功能激活」中激活"
MCP_PLUGIN_REQUIRED_MESSAGE = (
    "MCP 服务插件未安装或未启用，请在「插件管理 -> 插件中心」中下载并启用「MCP 服务 (mcp_server)」插件"
)
DEFAULT_MCP_PORT = 18765


@dataclass(frozen=True)
class JsonSchema:
    """领域层附在 ``Annotated[T, JsonSchema({...})]`` 上的纯标准库 JSON Schema 声明。

    避免领域层在桌面启动路径上直接依赖 pydantic；仅在注册到 MCP 传输层插件时转为 ``Field``。
    """

    extra: dict[str, Any]


class MCPServerUnavailableError(RuntimeError):
    """宿主未加载 ``mcp_server`` 插件时抛出的明确提示错误。"""


class MCPServerProtocol(Protocol):
    """宿主与 ``mcp_server`` 插件之间的最小传输层协议。"""

    port: int
    token: str

    @property
    def running(self) -> bool: ...

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def connection_config(self) -> dict[str, Any]: ...

    def list_tool_schemas(self) -> list[dict[str, Any]]: ...

    def add_resource(self, uri: str, handler: Callable[..., Any]) -> None: ...


MCPServerFactory = Callable[..., MCPServerProtocol]

_mcp_server_factory: MCPServerFactory | None = None


def has_agent_access() -> bool:
    """Use the application's authoritative current entitlement."""
    from ..license import has_feature

    return has_feature("lv1")


def register_mcp_server_factory(factory: MCPServerFactory | None) -> None:
    """供 ``mcp_server`` 插件在 ``register_core`` 中注册传输层工厂。"""
    global _mcp_server_factory
    _mcp_server_factory = factory


def get_mcp_server_factory() -> MCPServerFactory | None:
    return _mcp_server_factory


def is_mcp_server_available() -> bool:
    return _mcp_server_factory is not None


def create_mcp_server(
    tools: dict[str, Callable[..., Any]],
    *,
    instructions: str,
    lv1_check: Callable[[], bool] | None = None,
    port: int = DEFAULT_MCP_PORT,
    token: str | None = None,
) -> MCPServerProtocol:
    """通过已注册的 ``mcp_server`` 插件构造本地 MCP 服务实例。"""
    factory = _mcp_server_factory
    if factory is None:
        raise MCPServerUnavailableError(MCP_PLUGIN_REQUIRED_MESSAGE)
    return factory(
        tools,
        instructions=instructions,
        lv1_check=lv1_check,
        port=port,
        token=token,
    )
