from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import subprocess
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx2
import mcp.types as types
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from unified_mcp.config_store import ConfigStore
from unified_mcp.models import (
    AIToolConfig,
    AIToolCreateRequest,
    AIToolUpdateRequest,
    LocalSoftwareConfig,
    LocalSoftwareCreateRequest,
    LocalSoftwareUpdateRequest,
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
    # Managed local computer software CRUD & execution
    # ------------------------------------------------------------------

    def list_software(self) -> list[LocalSoftwareConfig]:
        return self.store.list_software()

    def get_software(self, app_id: str) -> LocalSoftwareConfig:
        app = self.store.get_software(app_id)
        if not app:
            raise KeyError(f"Software '{app_id}' not found.")
        return app

    def create_software(self, req: LocalSoftwareCreateRequest) -> LocalSoftwareConfig:
        config = req.to_software_config()
        return self.store.add_software(config)

    def update_software(
        self, app_id: str, req: LocalSoftwareUpdateRequest
    ) -> LocalSoftwareConfig:
        existing = self.store.get_software(app_id)
        if not existing:
            raise KeyError(f"Software '{app_id}' not found.")
        data = existing.model_dump()
        for key, value in req.model_dump(exclude_unset=True).items():
            data[key] = value
        updated = LocalSoftwareConfig.model_validate(data)
        return self.store.update_software(app_id, updated)

    def set_software_enabled(self, app_id: str, enabled: bool) -> LocalSoftwareConfig:
        return self.update_software(app_id, LocalSoftwareUpdateRequest(enabled=enabled))

    def delete_software(self, app_id: str) -> None:
        self.store.delete_software(app_id)

    def _launch_detached(
        self,
        executable: str,
        args: list[str] | None = None,
        *,
        cwd: str | None = None,
        file_path: str | None = None,
        console: bool = False,
    ) -> tuple[int, list[str]]:
        extra = args or []
        cmd: list[str]
        if platform.system() == "Windows" and executable.lower().startswith("shell:"):
            cmd = ["explorer.exe", executable]
        elif platform.system() == "Darwin" and executable.endswith(".app"):
            cmd = ["open", "-a", executable]
            if file_path:
                cmd.append(file_path)
            if extra:
                cmd.extend(["--args", *extra])
        else:
            cmd = [executable, *extra]
            if file_path:
                cmd.append(file_path)

        popen_kwargs: dict[str, Any] = {
            "cwd": cwd or None,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if platform.system() == "Windows":
            if console:
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
            else:
                popen_kwargs["creationflags"] = (
                    subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                )
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **popen_kwargs)
        return proc.pid, cmd

    def launch_software(
        self,
        app_id: str,
        extra_args: list[str] | None = None,
        file_path: str | None = None,
    ) -> dict[str, Any]:
        app = self.get_software(app_id)
        if not app.enabled:
            raise RuntimeError(f"Software '{app.name}' ({app_id}) is disabled.")

        pid, cmd = self._launch_detached(
            app.executable,
            [*app.default_args, *(extra_args or [])],
            cwd=app.cwd,
            file_path=file_path,
        )
        return {
            "id": app.id,
            "name": app.name,
            "pid": pid,
            "command": cmd,
        }

    def check_software_running(self, app_id: str) -> dict[str, Any]:
        app = self.get_software(app_id)
        exe_name = Path(app.executable).name
        running = False
        try:
            if platform.system() == "Windows":
                res = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/NH"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                running = exe_name.lower() in res.stdout.lower()
            else:
                res = subprocess.run(
                    ["pgrep", "-f", exe_name],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                running = res.returncode == 0
        except Exception:
            running = False
        return {
            "id": app.id,
            "name": app.name,
            "executable": app.executable,
            "running": running,
        }

    def run_software_cli(
        self,
        app_id: str,
        args: list[str] | None = None,
        timeout_seconds: float = 60.0,
    ) -> dict[str, Any]:
        app = self.get_software(app_id)
        if not app.enabled:
            raise RuntimeError(f"Software '{app.name}' ({app_id}) is disabled.")
        cli = app.cli_executable or app.executable
        if cli.lower().startswith("shell:"):
            raise RuntimeError(f"Software '{app.name}' does not expose a CLI executable.")

        cmd = [cli, *(args or [])]
        res = subprocess.run(
            cmd,
            cwd=app.cwd or None,
            capture_output=True,
            text=True,
            timeout=min(max(timeout_seconds, 1.0), 300.0),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {
            "id": app.id,
            "command": cmd,
            "exit_code": res.returncode,
            "stdout": res.stdout[-16000:],
            "stderr": res.stderr[-8000:],
        }

    def run_blender_python(
        self,
        app_id: str,
        python_code: str,
        blend_file: str | None = None,
        timeout_seconds: float = 120.0,
    ) -> dict[str, Any]:
        app = self.get_software(app_id)
        if not app.enabled:
            raise RuntimeError(f"Software '{app.name}' ({app_id}) is disabled.")
        cli = app.cli_executable or app.executable
        args: list[str] = ["--background"]
        if blend_file:
            args.append(blend_file)
        args.extend(["--python-expr", python_code])
        cmd = [cli, *args]
        res = subprocess.run(
            cmd,
            cwd=app.cwd or None,
            capture_output=True,
            text=True,
            timeout=min(max(timeout_seconds, 1.0), 300.0),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {
            "id": app.id,
            "exit_code": res.returncode,
            "stdout": res.stdout[-16000:],
            "stderr": res.stderr[-8000:],
        }

    def _get_software_tools(self, client_id: str | None = None) -> list[types.Tool]:
        enabled_apps = [
            a
            for a in self.store.list_software()
            if a.enabled and self._is_software_allowed_for_client(a.id, client_id)
        ]
        if not enabled_apps:
            return []

        tools: list[types.Tool] = [
            types.Tool(
                name="software__list",
                description="List all enabled local computer software registered in this Unified MCP Server.",
                input_schema={"type": "object", "properties": {}},
            )
        ]
        for app in enabled_apps:
            tools.append(
                types.Tool(
                    name=f"software__launch_{app.id}",
                    description=f"[Local Software] Launch {app.name} on this computer.",
                    input_schema={
                        "type": "object",
                        "properties": {
                            "file_path": {
                                "type": "string",
                                "description": f"Optional file or folder path to open with {app.name}.",
                            },
                            "args": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": f"Optional extra command-line arguments for {app.name}.",
                            },
                        },
                    },
                )
            )
            tools.append(
                types.Tool(
                    name=f"software__status_{app.id}",
                    description=f"[Local Software] Check whether {app.name} is currently running.",
                    input_schema={"type": "object", "properties": {}},
                )
            )
            if app.cli_executable:
                tools.append(
                    types.Tool(
                        name=f"software__cli_{app.id}",
                        description=f"[Local Software] Execute {app.name}'s command-line tool ({Path(app.cli_executable).name}) with arguments.",
                        input_schema={
                            "type": "object",
                            "properties": {
                                "args": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Command-line arguments to pass.",
                                },
                                "timeout_seconds": {
                                    "type": "number",
                                    "description": "Timeout in seconds (default 60, max 300).",
                                },
                            },
                            "required": ["args"],
                        },
                    )
                )
                if "blender" in Path(app.cli_executable).stem.lower():
                    tools.append(
                        types.Tool(
                            name=f"software__blender_python_{app.id}",
                            description=(
                                f"[Local Software] Run a headless bpy Python script in {app.name} "
                                "(create/edit 3D geometry, materials, scenes, export GLB/OBJ/FBX, or render images)."
                            ),
                            input_schema={
                                "type": "object",
                                "properties": {
                                    "python_code": {
                                        "type": "string",
                                        "description": "Python script using Blender's `bpy` module.",
                                    },
                                    "blend_file": {
                                        "type": "string",
                                        "description": "Optional path to an existing .blend file to open before running the script.",
                                    },
                                    "timeout_seconds": {
                                        "type": "number",
                                        "description": "Timeout in seconds (default 120, max 300).",
                                    },
                                },
                                "required": ["python_code"],
                            },
                        )
                    )
        return tools

    # ------------------------------------------------------------------
    # Managed AI coding tools CRUD & access helpers
    # ------------------------------------------------------------------

    def list_ai_tools(self) -> list[AIToolConfig]:
        return self.store.list_ai_tools()

    def get_ai_tool(self, tool_id: str) -> AIToolConfig:
        tool = self.store.get_ai_tool(tool_id)
        if tool is None:
            raise KeyError(f"AI tool '{tool_id}' not found.")
        return tool

    def create_ai_tool(self, payload: AIToolCreateRequest) -> AIToolConfig:
        config = payload.to_ai_tool_config()
        return self.store.add_ai_tool(config)

    def update_ai_tool(self, tool_id: str, payload: AIToolUpdateRequest) -> AIToolConfig:
        existing = self.store.get_ai_tool(tool_id)
        if existing is None:
            raise KeyError(f"AI tool '{tool_id}' not found.")
        updates: dict[str, Any] = {}
        for field in (
            "name",
            "kind",
            "executable",
            "config_path",
            "config_format",
            "installed",
            "description",
            "enabled",
            "access_mode",
            "allowed_servers",
            "allowed_software",
        ):
            val = getattr(payload, field)
            if val is not None:
                if field in ("allowed_servers", "allowed_software"):
                    val = list(dict.fromkeys(val))
                updates[field] = val
        updated = existing.model_copy(update=updates)
        return self.store.update_ai_tool(tool_id, updated)

    def delete_ai_tool(self, tool_id: str) -> None:
        self.store.delete_ai_tool(tool_id)

    def launch_ai_tool(self, tool_id: str) -> dict[str, Any]:
        tool = self.get_ai_tool(tool_id)
        if not tool.executable:
            raise ValueError(f"AI tool '{tool.name}' ({tool_id}) does not have an executable configured.")

        pid, cmd = self._launch_detached(
            tool.executable,
            console=(tool.kind == "cli"),
        )
        return {
            "id": tool.id,
            "name": tool.name,
            "pid": pid,
            "command": cmd,
        }

    def _is_server_allowed_for_client(self, server_id: str, client_id: str | None) -> bool:
        if client_id is None:
            return True
        tool = self.store.get_ai_tool(client_id)
        if tool is None or not tool.enabled:
            return False
        if tool.access_mode == "all":
            return True
        return server_id in tool.allowed_servers

    def _is_software_allowed_for_client(self, app_id: str, client_id: str | None) -> bool:
        if client_id is None:
            return True
        tool = self.store.get_ai_tool(client_id)
        if tool is None or not tool.enabled:
            return False
        if tool.access_mode == "all":
            return True
        return app_id in tool.allowed_software

    # ------------------------------------------------------------------
    # Unified MCP aggregation & routing
    # ------------------------------------------------------------------

    def get_all_tools(self, client_id: str | None = None) -> list[types.Tool]:
        aggregated: list[types.Tool] = []
        for config in self.store.list_servers():
            if not config.enabled:
                continue
            if not self._is_server_allowed_for_client(config.id, client_id):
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
        aggregated.extend(self._get_software_tools(client_id=client_id))
        return aggregated

    async def call_tool(
        self,
        unified_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        client_id: str | None = None,
    ) -> types.CallToolResult:
        # Handle built-in local software tools
        if unified_name == "software__list":
            apps = [
                a.model_dump(mode="json")
                for a in self.store.list_software()
                if a.enabled and self._is_software_allowed_for_client(a.id, client_id)
            ]
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(apps, indent=2))],
                is_error=False,
            )
        if unified_name.startswith("software__launch_"):
            app_id = unified_name[len("software__launch_") :]
            if not self._is_software_allowed_for_client(app_id, client_id):
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=f"Software '{app_id}' is not enabled for this client.")],
                    is_error=True,
                )
            args_dict = arguments or {}
            try:
                info = self.launch_software(
                    app_id,
                    extra_args=args_dict.get("args"),
                    file_path=args_dict.get("file_path"),
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(info, indent=2))],
                    is_error=False,
                )
            except Exception as exc:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=str(exc))],
                    is_error=True,
                )
        if unified_name.startswith("software__status_"):
            app_id = unified_name[len("software__status_") :]
            if not self._is_software_allowed_for_client(app_id, client_id):
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=f"Software '{app_id}' is not enabled for this client.")],
                    is_error=True,
                )
            try:
                info = self.check_software_running(app_id)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(info, indent=2))],
                    is_error=False,
                )
            except Exception as exc:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=str(exc))],
                    is_error=True,
                )
        if unified_name.startswith("software__cli_"):
            app_id = unified_name[len("software__cli_") :]
            if not self._is_software_allowed_for_client(app_id, client_id):
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=f"Software '{app_id}' is not enabled for this client.")],
                    is_error=True,
                )
            args_dict = arguments or {}
            try:
                info = await asyncio.to_thread(
                    self.run_software_cli,
                    app_id,
                    args_dict.get("args") or [],
                    float(args_dict.get("timeout_seconds") or 60.0),
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(info, indent=2))],
                    is_error=info["exit_code"] != 0,
                )
            except Exception as exc:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=str(exc))],
                    is_error=True,
                )
        if unified_name.startswith("software__blender_python_"):
            app_id = unified_name[len("software__blender_python_") :]
            if not self._is_software_allowed_for_client(app_id, client_id):
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=f"Software '{app_id}' is not enabled for this client.")],
                    is_error=True,
                )
            args_dict = arguments or {}
            try:
                info = await asyncio.to_thread(
                    self.run_blender_python,
                    app_id,
                    str(args_dict.get("python_code") or ""),
                    args_dict.get("blend_file"),
                    float(args_dict.get("timeout_seconds") or 120.0),
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(info, indent=2))],
                    is_error=info["exit_code"] != 0,
                )
            except Exception as exc:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=str(exc))],
                    is_error=True,
                )

        try:
            server_id, tool_name = split_unified_name(unified_name)
        except ValueError as exc:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=str(exc))],
                is_error=True,
            )

        if not self._is_server_allowed_for_client(server_id, client_id):
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=f"Downstream MCP server '{server_id}' is not enabled for this client.",
                    )
                ],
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

    def get_all_resources(self, client_id: str | None = None) -> list[types.Resource]:
        aggregated: list[types.Resource] = []
        for config in self.store.list_servers():
            if not config.enabled:
                continue
            if not self._is_server_allowed_for_client(config.id, client_id):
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

    async def read_resource(
        self, uri: str, *, client_id: str | None = None
    ) -> types.ReadResourceResult:
        target_conn: _ManagedConnection | None = None
        for config in self.store.list_servers():
            if not config.enabled:
                continue
            if not self._is_server_allowed_for_client(config.id, client_id):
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

    def get_all_prompts(self, client_id: str | None = None) -> list[types.Prompt]:
        aggregated: list[types.Prompt] = []
        for config in self.store.list_servers():
            if not config.enabled:
                continue
            if not self._is_server_allowed_for_client(config.id, client_id):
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
        self,
        unified_name: str,
        arguments: dict[str, str] | None = None,
        *,
        client_id: str | None = None,
    ) -> types.GetPromptResult:
        server_id, prompt_name = split_unified_name(unified_name)
        if not self._is_server_allowed_for_client(server_id, client_id):
            raise ValueError(f"Downstream MCP server '{server_id}' is not enabled for this client.")
        conn = self._connections.get(server_id)
        if not conn or conn.status != "connected" or not conn.session:
            raise ValueError(f"Downstream MCP server '{server_id}' is not connected.")

        result = await conn.session.get_prompt(prompt_name, arguments or {})
        if isinstance(result, types.GetPromptResult):
            return result
        raise RuntimeError(f"Unexpected get_prompt response from '{server_id}'.")
