from __future__ import annotations

import contextvars
import logging
from typing import Any

import mcp.types as types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.stdio import stdio_server

from unified_mcp import __version__
from unified_mcp.manager import MCPServerManager

logger = logging.getLogger(__name__)

current_client_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "unified_mcp_client_id", default=None
)


def create_unified_mcp_server(
    manager: MCPServerManager,
    *,
    client_id: str | None = None,
) -> Server[Any]:
    """Create a low-level MCP Server that proxies enabled downstream MCP servers and software."""

    def _effective_client_id() -> str | None:
        return current_client_id.get() if client_id is None else client_id

    async def handle_list_tools(
        ctx: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=manager.get_all_tools(client_id=_effective_client_id()))

    async def handle_call_tool(
        ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        return await manager.call_tool(
            params.name, params.arguments, client_id=_effective_client_id()
        )

    async def handle_list_resources(
        ctx: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        return types.ListResourcesResult(
            resources=manager.get_all_resources(client_id=_effective_client_id())
        )

    async def handle_read_resource(
        ctx: Any, params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        return await manager.read_resource(str(params.uri), client_id=_effective_client_id())

    async def handle_list_prompts(
        ctx: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListPromptsResult:
        return types.ListPromptsResult(
            prompts=manager.get_all_prompts(client_id=_effective_client_id())
        )

    async def handle_get_prompt(
        ctx: Any, params: types.GetPromptRequestParams
    ) -> types.GetPromptResult:
        return await manager.get_prompt(
            params.name, params.arguments, client_id=_effective_client_id()
        )

    return Server(
        name="unified-mcp",
        version=__version__,
        instructions=(
            "Unified MCP Server aggregating tools, resources, and prompts from all "
            "enabled downstream MCP servers. Tools and prompts are namespaced as "
            "<server_id>__<name>."
        ),
        on_list_tools=handle_list_tools,
        on_call_tool=handle_call_tool,
        on_list_resources=handle_list_resources,
        on_read_resource=handle_read_resource,
        on_list_prompts=handle_list_prompts,
        on_get_prompt=handle_get_prompt,
    )


async def run_stdio(server: Server[Any]) -> None:
    """Serve the unified MCP server over standard input/output."""
    init_options = server.create_initialization_options(
        notification_options=NotificationOptions(
            tools_changed=True,
            resources_changed=True,
            prompts_changed=True,
        )
    )
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, init_options)
