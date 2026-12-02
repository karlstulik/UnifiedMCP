from __future__ import annotations

import asyncio
import logging
import os
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from typing import Any

import httpx2
import mcp.types as types
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from unified_mcp.config_store import ConfigStore
from unified_mcp.models import (
    PromptSummary,
    ResourceSummary,
    ServerConfig,
    ServerCreateRequest,
    ServerStateResponse,
    ServerStatus,
    ServerUpdateRequest,
    ToolSummary,
    TransportType,
)

logger = logging.getLogger(__name__)

NAMESPACE_SEP = "__"


def make_unified_name(server_id: str, item_name: str) -> str:
    return f"{server_id}{NAMESPACE_SEP}{item_name}"


def split_unified_name(unified_name: str) -> tuple[str, str]:
    if NAMESPACE_SEP not in unified_name:
        raise ValueError(
            f"Invalid unified name '{unified_name}'. Expected '<server_id>{NAMESPACE_SEP}<name>'."
        )
    server_id, item_name = unified_name.split(NAMESPACE_SEP, 1)
    if not server_id or not item_name:
        raise ValueError(f"Invalid unified name '{unified_name}'.")
    return server_id, item_name


class _ManagedConnection:
    """Runs a single downstream MCP client session inside one dedicated asyncio Task.

    Keeping transport + ClientSession enter/exit in the same Task prevents anyio
    cancel-scope errors when servers are connected/disconnected from HTTP handlers.
    """

    def __init__(self, config: ServerConfig) -> None:
        self.config = config
        self.status: ServerStatus = "disconnected"
        self.error: str | None = None
        self.last_connected_at: str | None = None
        self.session: ClientSession | None = None
        self.tools: list[types.Tool] = []
        self.resources: list[types.Resource] = []
        self.prompts: list[types.Prompt] = []

        self._stop_event = asyncio.Event()
        self._ready_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self, timeout: float = 20.0) -> None:
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        self._ready_event.clear()
        self.status = "connecting"
        self.error = None
        self._task = asyncio.create_task(self._run(), name=f"mcp-conn-{self.config.id}")
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            self.status = "error"
            self.error = f"Timed out after {timeout:.0f}s while connecting to '{self.config.id}'."
            await self.stop()

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            if not self._task.done():
                try:
                    await asyncio.wait_for(self._task, timeout=5.0)
                except asyncio.TimeoutError:
                    self._task.cancel()
                    try:
                        await self._task
                    except (asyncio.CancelledError, Exception):
                        pass
                except Exception:
                    pass
            self._task = None
        self.session = None
        self.tools = []
        self.resources = []
        self.prompts = []
        if self.status != "error":
            self.status = "disconnected"

    async def refresh_capabilities(self) -> None:
        if not self.session or self.status != "connected":
            return
        await self._discover(self.session)

    async def _discover(self, session: ClientSession) -> None:
        try:
            tools_res = await session.list_tools()
            self.tools = list(tools_res.tools)
        except Exception as exc:
            logger.debug("Server '%s' list_tools failed/unsupported: %s", self.config.id, exc)
            self.tools = []

        try:
            resources_res = await session.list_resources()
            self.resources = list(resources_res.resources)
        except Exception as exc:
            logger.debug("Server '%s' list_resources failed/unsupported: %s", self.config.id, exc)
            self.resources = []

        try:
            prompts_res = await session.list_prompts()
            self.prompts = list(prompts_res.prompts)
        except Exception as exc:
            logger.debug("Server '%s' list_prompts failed/unsupported: %s", self.config.id, exc)
            self.prompts = []

    async def _run(self) -> None:
        try:
            async with AsyncExitStack() as stack:
                if self.config.transport == TransportType.STDIO:
                    merged_env = os.environ.copy()
                    if self.config.env:
                        merged_env.update(self.config.env)
                    params = StdioServerParameters(
                        command=self.config.command or "",
                        args=self.config.args,
                        env=merged_env,
                        cwd=self.config.cwd or None,
                    )
                    read_stream, write_stream = await stack.enter_async_context(
                        stdio_client(params)
                    )
                elif self.config.transport == TransportType.STREAMABLE_HTTP:
                    http_client = None
                    if self.config.headers:
                        http_client = await stack.enter_async_context(
                            httpx2.AsyncClient(headers=self.config.headers)
                        )
                    read_stream, write_stream = await stack.enter_async_context(
                        streamable_http_client(
                            self.config.url or "",
                            http_client=http_client,
                        )
                    )
                elif self.config.transport == TransportType.SSE:
                    read_stream, write_stream = await stack.enter_async_context(
                        sse_client(
                            url=self.config.url or "",
                            headers=self.config.headers or None,
                        )
                    )
                else:
                    raise ValueError(f"Unsupported transport: {self.config.transport}")

                session = await stack.enter_async_context(
                    ClientSession(read_stream, write_stream)
                )
                await session.initialize()
                self.session = session
                await self._discover(session)

                self.status = "connected"
                self.error = None
                self.last_connected_at = datetime.now(timezone.utc).isoformat()
                self._ready_event.set()

                await self._stop_event.wait()
        except asyncio.CancelledError:
            self.status = "disconnected"
            raise
        except Exception as exc:
            logger.warning("Downstream MCP server '%s' failed: %s", self.config.id, exc)
            self.status = "error"
            self.error = str(exc)
            self.session = None
            self.tools = []
            self.resources = []
            self.prompts = []
        finally:
            self.session = None
            self._ready_event.set()


class MCPServerManager:
    """Manages downstream MCP server configurations, live connections, and routing."""

    def __init__(self, store: ConfigStore) -> None:
        self.store = store
        self._connections: dict[str, _ManagedConnection] = {}
        self._lock = asyncio.Lock()

    async def start_all(self) -> None:
        configs = self.store.list_servers()
        enabled = [c for c in configs if c.enabled]
        if not enabled:
            return
        await asyncio.gather(
            *(self.connect_server(c.id) for c in enabled),
            return_exceptions=True,
        )

    async def stop_all(self) -> None:
        async with self._lock:
            conns = list(self._connections.values())
            self._connections.clear()
        await asyncio.gather(*(c.stop() for c in conns), return_exceptions=True)

    async def connect_server(self, server_id: str) -> ServerStateResponse:
        config = self.store.get_server(server_id)
        if not config:
            raise KeyError(f"Server '{server_id}' not found.")

        await self.disconnect_server(server_id)
        if not config.enabled:
            return self.get_server_state(server_id)

        conn = _ManagedConnection(config)
        async with self._lock:
            self._connections[server_id] = conn
        await conn.start()
        return self.get_server_state(server_id)

    async def disconnect_server(self, server_id: str) -> None:
        async with self._lock:
            conn = self._connections.pop(server_id, None)
        if conn:
            await conn.stop()

    async def reconnect_server(self, server_id: str) -> ServerStateResponse:
        return await self.connect_server(server_id)

    async def refresh_server(self, server_id: str) -> ServerStateResponse:
        config = self.store.get_server(server_id)
        if not config:
            raise KeyError(f"Server '{server_id}' not found.")
        conn = self._connections.get(server_id)
        if conn and conn.status == "connected":
            await conn.refresh_capabilities()
        elif config.enabled:
            return await self.connect_server(server_id)
        return self.get_server_state(server_id)

    async def create_server(self, req: ServerCreateRequest) -> ServerStateResponse:
        config = req.to_server_config()
        saved = self.store.add_server(config)
        if saved.enabled:
            await self.connect_server(saved.id)
        return self.get_server_state(saved.id)

    async def update_server(
        self, server_id: str, req: ServerUpdateRequest
    ) -> ServerStateResponse:
        existing = self.store.get_server(server_id)
        if not existing:
            raise KeyError(f"Server '{server_id}' not found.")

        data = existing.model_dump()
        updates = req.model_dump(exclude_unset=True)
        for key, value in updates.items():
            data[key] = value
        updated = ServerConfig.model_validate(data)
        self.store.update_server(server_id, updated)

        if updated.enabled:
            await self.connect_server(server_id)
        else:
            await self.disconnect_server(server_id)
        return self.get_server_state(server_id)

    async def set_enabled(self, server_id: str, enabled: bool) -> ServerStateResponse:
        return await self.update_server(server_id, ServerUpdateRequest(enabled=enabled))

    async def delete_server(self, server_id: str) -> None:
        await self.disconnect_server(server_id)
        self.store.delete_server(server_id)

    def get_server_state(self, server_id: str) -> ServerStateResponse:
        config = self.store.get_server(server_id)
        if not config:
            raise KeyError(f"Server '{server_id}' not found.")
        return self._build_state(config, self._connections.get(server_id))

    def list_server_states(self) -> list[ServerStateResponse]:
        configs = self.store.list_servers()
        return [self._build_state(c, self._connections.get(c.id)) for c in configs]

    def _build_state(
        self, config: ServerConfig, conn: _ManagedConnection | None
    ) -> ServerStateResponse:
        if not config.enabled:
            return ServerStateResponse(config=config, status="disabled")
        if not conn:
            return ServerStateResponse(config=config, status="disconnected")

        tools = [
            ToolSummary(
                name=t.name,
                unified_name=make_unified_name(config.id, t.name),
                description=t.description or "",
                input_schema=dict(t.input_schema) if t.input_schema else {},
            )
            for t in conn.tools
        ]
        resources = [
            ResourceSummary(
                uri=str(r.uri),
                name=r.name or "",
                description=r.description or "",
                mime_type=r.mime_type,
            )
            for r in conn.resources
        ]
        prompts = [
            PromptSummary(
                name=p.name,
                unified_name=make_unified_name(config.id, p.name),
                description=p.description or "",
                arguments=[a.model_dump() for a in (p.arguments or [])],
            )
            for p in conn.prompts
        ]
        return ServerStateResponse(
            config=config,
            status=conn.status,
            error=conn.error,
            last_connected_at=conn.last_connected_at,
            tools=tools,
            resources=resources,
            prompts=prompts,
        )

    # ------------------------------------------------------------------
    # Unified MCP aggregation & routing
    # ------------------------------------------------------------------

    def get_all_tools(self) -> list[types.Tool]:
        aggregated: list[types.Tool] = []
        for config in self.store.list_servers():
            if not config.enabled:
                continue
            conn = self._connections.get(config.id)
            if not conn or conn.status != "connected":
                continue
            for tool in conn.tools:
                desc_prefix = f"[{config.name}] "
                description = f"{desc_prefix}{tool.description}" if tool.description else desc_prefix.strip()
                aggregated.append(
                    types.Tool(
                        name=make_unified_name(config.id, tool.name),
                        title=tool.title,
                        description=description,
                        input_schema=tool.input_schema,
                        output_schema=tool.output_schema,
                        annotations=tool.annotations,
                    )
                )
        return aggregated

    async def call_tool(
        self, unified_name: str, arguments: dict[str, Any] | None = None
    ) -> types.CallToolResult:
        try:
            server_id, tool_name = split_unified_name(unified_name)
        except ValueError as exc:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=str(exc))],
                is_error=True,
            )

        conn = self._connections.get(server_id)
        if not conn or conn.status != "connected" or not conn.session:
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=f"Downstream MCP server '{server_id}' is not connected.",
                    )
                ],
                is_error=True,
            )

        result = await conn.session.call_tool(tool_name, arguments or {})
        if isinstance(result, types.CallToolResult):
            return result
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=str(result))],
            is_error=False,
        )

    def get_all_resources(self) -> list[types.Resource]:
        aggregated: list[types.Resource] = []
        for config in self.store.list_servers():
            if not config.enabled:
                continue
            conn = self._connections.get(config.id)
            if not conn or conn.status != "connected":
                continue
            for res in conn.resources:
                desc_prefix = f"[{config.name}] "
                description = f"{desc_prefix}{res.description}" if res.description else desc_prefix.strip()
                aggregated.append(
                    types.Resource(
                        uri=res.uri,
                        name=f"{config.id}/{res.name}" if res.name else config.id,
                        title=res.title,
                        description=description,
                        mime_type=res.mime_type,
                        size=res.size,
                    )
                )
        return aggregated

    async def read_resource(self, uri: str) -> types.ReadResourceResult:
        target_conn: _ManagedConnection | None = None
        for config in self.store.list_servers():
            if not config.enabled:
                continue
            conn = self._connections.get(config.id)
            if not conn or conn.status != "connected" or not conn.session:
                continue
            if any(str(r.uri) == str(uri) for r in conn.resources):
                target_conn = conn
                break

        if not target_conn or not target_conn.session:
            raise ValueError(f"No connected downstream MCP server owns resource URI '{uri}'.")

        result = await target_conn.session.read_resource(str(uri))
        if isinstance(result, types.ReadResourceResult):
            return result
        raise RuntimeError(f"Unexpected read_resource response from '{target_conn.config.id}'.")

    def get_all_prompts(self) -> list[types.Prompt]:
        aggregated: list[types.Prompt] = []
        for config in self.store.list_servers():
            if not config.enabled:
                continue
            conn = self._connections.get(config.id)
            if not conn or conn.status != "connected":
                continue
            for prompt in conn.prompts:
                desc_prefix = f"[{config.name}] "
                description = f"{desc_prefix}{prompt.description}" if prompt.description else desc_prefix.strip()
                aggregated.append(
                    types.Prompt(
                        name=make_unified_name(config.id, prompt.name),
                        title=prompt.title,
                        description=description,
                        arguments=prompt.arguments,
                    )
                )
        return aggregated

    async def get_prompt(
        self, unified_name: str, arguments: dict[str, str] | None = None
    ) -> types.GetPromptResult:
        server_id, prompt_name = split_unified_name(unified_name)
        conn = self._connections.get(server_id)
        if not conn or conn.status != "connected" or not conn.session:
            raise ValueError(f"Downstream MCP server '{server_id}' is not connected.")

        result = await conn.session.get_prompt(prompt_name, arguments or {})
        if isinstance(result, types.GetPromptResult):
            return result
        raise RuntimeError(f"Unexpected get_prompt response from '{server_id}'.")
