from __future__ import annotations

import contextvars
import logging
import weakref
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


class UnifiedMCPServer(Server[Any]):
    """Low-level MCP Server that advertises listChanged capabilities by default."""

    _DEFAULT_NOTIFICATIONS = NotificationOptions(
        tools_changed=True,
        resources_changed=True,
        prompts_changed=True,
    )

    def create_initialization_options(
        self,
        notification_options: NotificationOptions | None = None,
        experimental_capabilities: dict[str, dict[str, Any]] | None = None,
        extensions: dict[str, dict[str, Any]] | None = None,
    ) -> Any:
        return super().create_initialization_options(
            notification_options=notification_options or self._DEFAULT_NOTIFICATIONS,
            experimental_capabilities=experimental_capabilities,
            extensions=extensions,
        )

    def get_capabilities(
        self,
        notification_options: NotificationOptions | None = None,
        experimental_capabilities: dict[str, dict[str, Any]] | None = None,
        extensions: dict[str, dict[str, Any]] | None = None,
        *,
        protocol_version: str | None = None,
    ) -> types.ServerCapabilities:
        return super().get_capabilities(
            notification_options=notification_options or self._DEFAULT_NOTIFICATIONS,
            experimental_capabilities=experimental_capabilities,
            extensions=extensions,
            protocol_version=protocol_version,
        )


def create_unified_mcp_server(
    manager: MCPServerManager,
    *,
    client_id: str | None = None,
) -> Server[Any]:
    """Create a low-level MCP Server that proxies enabled downstream MCP servers and software."""

    active_sessions: weakref.WeakSet[Any] = weakref.WeakSet()

    def _track_session(ctx: Any) -> None:
        session = getattr(ctx, "session", None)
        if session is not None:
            active_sessions.add(session)

    async def _notify_sessions() -> None:
        for session in list(active_sessions):
            try:
                await session.send_tool_list_changed()
                await session.send_resource_list_changed()
                await session.send_prompt_list_changed()
            except Exception:
                active_sessions.discard(session)

    manager.register_catalog_listener(_notify_sessions)

    def _effective_client_id() -> str | None:
        return current_client_id.get() if client_id is None else client_id

    async def handle_list_tools(
        ctx: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        _track_session(ctx)
        return types.ListToolsResult(tools=manager.get_all_tools(client_id=_effective_client_id()))

    async def handle_call_tool(
        ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        _track_session(ctx)
        return await manager.call_tool(
            params.name, params.arguments, client_id=_effective_client_id()
        )

    async def handle_list_resources(
        ctx: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        _track_session(ctx)
        return types.ListResourcesResult(
            resources=manager.get_all_resources(client_id=_effective_client_id())
        )

    async def handle_read_resource(
        ctx: Any, params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        _track_session(ctx)
        return await manager.read_resource(str(params.uri), client_id=_effective_client_id())

    async def handle_list_prompts(
        ctx: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListPromptsResult:
        _track_session(ctx)
        return types.ListPromptsResult(
            prompts=manager.get_all_prompts(client_id=_effective_client_id())
        )

    async def handle_get_prompt(
        ctx: Any, params: types.GetPromptRequestParams
    ) -> types.GetPromptResult:
        _track_session(ctx)
        return await manager.get_prompt(
            params.name, params.arguments, client_id=_effective_client_id()
        )

    return UnifiedMCPServer(
        name="unified-mcp",
        version=__version__,
        instructions=(
            "Unified MCP Server aggregating tools, resources, and prompts from all "
            "enabled downstream MCP servers. Tools and prompts are namespaced as "
            "<server_id>__<name>.\n\n"
            "Router protocol (keep context small):\n"
            "1. Call unified__list_servers to see available servers and usage_hint guidance.\n"
            "2. Use unified__find_tools (or unified__describe_server without schemas) to locate "
            "tools; call unified__describe_tool only for the specific tool(s) you need. Never dump "
            "all schemas on large servers (e.g. PdfCraft with 200+ tools).\n"
            "3. Call native MCP tools (and native batch/command tools) via unified__call_tool or "
            "unified__call_tools. Do NOT write Python, shell, or CLI wrapper scripts when an MCP "
            "tool exists.\n"
            "4. SolidCraft: call solidcraft__skill_reference first, then use a few large "
            "solidcraft__batch calls (units mm, Z up; edit the parametric timeline via "
            "timeline.edit, do not rebuild from scratch; never call unfiltered list_commands; "
            "never write .py files to model).\n"
            "5. Never invoke unified__* meta-tools recursively via unified__call_tool."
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
