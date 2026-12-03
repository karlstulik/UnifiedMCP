from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import subprocess
import sys
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx2
import mcp.types as types
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from unified_mcp.config_store import ConfigStore
from unified_mcp.recent_files import ProgramFileEntry, RecentFilesTracker, extract_cli_roots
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
DESCRIBE_SERVER_SCHEMA_LIMIT = 20
MAX_TOOL_RESULT_CHARS = 50_000
UNIFIED_USAGE_PROMPT_NAME = "unified__usage"
UNIFIED_USAGE_PROMPT_TEXT = (
    "UnifiedMCP Router Protocol (keep context and round-trips minimal):\n"
    "1. Call unified__list_servers to inspect connected servers, tool counts, and usage_hint.\n"
    "2. Use unified__find_tools (or unified__describe_server with include_schemas=false) to "
    "locate tools; call unified__describe_tool only for the specific tool(s) you need. Never "
    "dump all schemas on large servers (e.g. PdfCraft with 200+ tools).\n"
    "3. Execute native MCP tools (and native batch/command tools) via unified__call_tool or "
    "unified__call_tools. Do NOT write Python, shell, or CLI wrapper scripts when an MCP tool "
    "exists (Python/CLI is for CI/replay only).\n"
    "4. SolidCraft: call solidcraft__skill_reference first, then a few large solidcraft__batch "
    "calls (units mm, Z up; edit the parametric timeline via timeline.edit, do not rebuild from "
    "scratch; never call unfiltered list_commands; never write .py files to model).\n"
    "5. Never invoke unified__* meta-tools recursively via unified__call_tool."
)

_SERVER_USAGE_HINTS: dict[str, str] = {
    "solidcraft": (
        "Call solidcraft__skill_reference first, then use solidcraft__batch (units mm, Z up; "
        "edit timeline via timeline.edit, do not rebuild). Never write .py files to model."
    ),
    "pdfcraft": (
        "Large server (200+ tools): use unified__find_tools + unified__describe_tool for "
        "individual tools; do not dump all schemas."
    ),
    "cadcraft": (
        "Prefer native MCP batch/command tools via unified__call_tool; do not write Python/CLI wrappers."
    ),
    "anicraft": (
        "Prefer native MCP batch/command tools via unified__call_tool; do not write Python/CLI wrappers."
    ),
    "filmcraft": (
        "Prefer native MCP batch/command tools via unified__call_tool; do not write Python/CLI wrappers."
    ),
    "photocraft": (
        "Prefer native MCP batch/command tools via unified__call_tool; do not write Python/CLI wrappers."
    ),
    "vectorcraft": (
        "Prefer native MCP batch/command tools via unified__call_tool; do not write Python/CLI wrappers."
    ),
    "software": (
        "Local desktop/CLI fallback (e.g. Blender bpy) only when no native Craft MCP server exists."
    ),
}


def _get_server_usage_hint(server_id: str) -> str | None:
    """Return a concise built-in usage hint for known server families, if any."""
    sid = server_id.strip().lower()
    if sid in _SERVER_USAGE_HINTS:
        return _SERVER_USAGE_HINTS[sid]
    for key, hint in _SERVER_USAGE_HINTS.items():
        if sid.startswith(key):
            return hint
    return None


def _truncate_call_result(
    result: types.CallToolResult, *, max_chars: int = MAX_TOOL_RESULT_CHARS
) -> types.CallToolResult:
    """Truncate oversized text content in downstream tool results to protect agent context."""
    changed = False
    new_content: list[Any] = []
    for item in result.content:
        if getattr(item, "type", None) == "text":
            text = getattr(item, "text", "")
            if len(text) > max_chars:
                omitted = len(text) - max_chars
                truncated = (
                    text[:max_chars]
                    + f"\n... [truncated {omitted} chars; narrow your query or request specific fields]"
                )
                new_content.append(types.TextContent(type="text", text=truncated))
                changed = True
                continue
        new_content.append(item)
    if not changed:
        return result
    return types.CallToolResult(
        content=new_content,
        is_error=result.is_error,
        structured_content=getattr(result, "structured_content", None),
    )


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


def _format_exception_message(exc: BaseException) -> str:
    """Return a concise error message, unwrapping ExceptionGroup leaves."""
    if isinstance(exc, BaseExceptionGroup):
        messages: list[str] = []
        for sub in exc.exceptions:
            msg = _format_exception_message(sub)
            if msg and msg not in messages:
                messages.append(msg)
        if messages:
            return "; ".join(messages)
    return str(exc) or type(exc).__name__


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
                    errlog = (
                        sys.stderr
                        if sys.stderr is not None
                        else stack.enter_context(open(os.devnull, "w", encoding="utf-8"))
                    )
                    read_stream, write_stream = await stack.enter_async_context(
                        stdio_client(params, errlog=errlog)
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
            err_msg = _format_exception_message(exc)
            logger.warning("Downstream MCP server '%s' failed: %s", self.config.id, err_msg)
            self.status = "error"
            self.error = err_msg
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
        self.recent_files = RecentFilesTracker(self.store.path.with_name("created_files.json"))
        self._connections: dict[str, _ManagedConnection] = {}
        self._lock = asyncio.Lock()
        self._catalog_listeners: list[Callable[[], Awaitable[None]]] = []

    def register_catalog_listener(self, listener: Callable[[], Awaitable[None]]) -> None:
        self._catalog_listeners.append(listener)

    def _notify_catalog_changed(self) -> None:
        if not self._catalog_listeners:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._dispatch_catalog_changed())

    async def _dispatch_catalog_changed(self) -> None:
        for listener in list(self._catalog_listeners):
            try:
                await listener()
            except Exception as exc:
                logger.debug("Catalog listener notification failed: %s", exc)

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
        self._notify_catalog_changed()
        return self.get_server_state(server_id)

    async def disconnect_server(self, server_id: str) -> None:
        async with self._lock:
            conn = self._connections.pop(server_id, None)
        if conn:
            await conn.stop()
            self._notify_catalog_changed()

    async def reconnect_server(self, server_id: str) -> ServerStateResponse:
        return await self.connect_server(server_id)

    async def refresh_server(self, server_id: str) -> ServerStateResponse:
        config = self.store.get_server(server_id)
        if not config:
            raise KeyError(f"Server '{server_id}' not found.")
        conn = self._connections.get(server_id)
        if conn and conn.status == "connected":
            await conn.refresh_capabilities()
            self._notify_catalog_changed()
        elif config.enabled:
            return await self.connect_server(server_id)
        return self.get_server_state(server_id)

    async def refresh_client_catalog(self, client_id: str | None = None) -> None:
        """Refresh cached tools/resources/prompts from connected servers and notify MCP sessions."""
        tasks = []
        for config in self.store.list_servers():
            if not config.enabled:
                continue
            if client_id is not None and not self._is_server_allowed_for_client(config.id, client_id):
                continue
            conn = self._connections.get(config.id)
            if conn and conn.status == "connected":
                tasks.append(conn.refresh_capabilities())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._notify_catalog_changed()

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

    def _resolve_server_program(
        self, config: ServerConfig
    ) -> tuple[str, list[str], str | None]:
        """Resolve the actual GUI/desktop program to open for an MCP server when possible."""
        if config.command:
            cmd_path = Path(config.command)
            stem_lower = cmd_path.stem.lower()
            for suffix in ("-cli", "_cli"):
                if stem_lower.endswith(suffix):
                    base_stem = cmd_path.stem[: -len(suffix)]
                    candidate = cmd_path.with_name(f"{base_stem}{cmd_path.suffix}")
                    if candidate.is_file():
                        return str(candidate), [], config.cwd or str(candidate.parent)
                    if platform.system() == "Windows":
                        exe_candidate = cmd_path.with_name(f"{base_stem}.exe")
                        if exe_candidate.is_file():
                            return str(exe_candidate), [], config.cwd or str(exe_candidate.parent)

        config_name_norm = config.name.strip().lower()
        for app in self.store.list_software():
            if app.id == config.id or app.name.strip().lower() == config_name_norm:
                if Path(app.executable).exists():
                    return app.executable, list(app.default_args), app.cwd

        if config.transport != TransportType.STDIO or not config.command:
            raise ValueError(f"Server '{config.name}' ({config.id}) is not a local stdio command.")
        return config.command, list(config.args), config.cwd

    def launch_server(
        self, server_id: str, file_path: str | None = None
    ) -> dict[str, Any]:
        config = self.store.get_server(server_id)
        if not config:
            raise KeyError(f"Server '{server_id}' not found.")
        executable, args, cwd = self._resolve_server_program(config)
        pid, cmd = self._launch_detached(executable, args, cwd=cwd, file_path=file_path)
        return {
            "id": config.id,
            "name": config.name,
            "pid": pid,
            "command": cmd,
        }

    def list_all_program_files(self, limit: int = 20) -> dict[str, dict[str, list[ProgramFileEntry]]]:
        servers = {
            cfg.id: self.recent_files.list_files_for_server(cfg, limit=limit)
            for cfg in self.store.list_servers()
        }
        software = {
            cfg.id: self.recent_files.list_files_for_software(cfg, limit=limit)
            for cfg in self.store.list_software()
        }
        return {"servers": servers, "software": software}

    def open_program_file(self, item_type: str, item_id: str, file_path: str) -> dict[str, Any]:
        target = Path(file_path).resolve()
        if not target.is_file():
            raise ValueError(f"File not found: '{file_path}'.")
        if item_type == "server":
            try:
                result = self.launch_server(item_id, file_path=str(target))
                self.recent_files.record_file(item_id, target)
                return result
            except Exception:
                pass
        elif item_type == "software":
            try:
                result = self.launch_software(item_id, file_path=str(target))
                self.recent_files.record_file(item_id, target)
                return result
            except Exception:
                pass
        self.recent_files.record_file(item_id, target)
        if platform.system() == "Windows":
            os.startfile(str(target))  # type: ignore[attr-defined]
            return {"id": item_id, "name": target.name, "path": str(target)}
        opener = "open" if platform.system() == "Darwin" else "xdg-open"
        pid, cmd = self._launch_detached(opener, [str(target)])
        return {"id": item_id, "name": target.name, "pid": pid, "command": cmd}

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
        saved = self.store.add_software(config)
        self._notify_catalog_changed()
        return saved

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
        saved = self.store.update_software(app_id, updated)
        self._notify_catalog_changed()
        return saved

    def set_software_enabled(self, app_id: str, enabled: bool) -> LocalSoftwareConfig:
        return self.update_software(app_id, LocalSoftwareUpdateRequest(enabled=enabled))

    def delete_software(self, app_id: str) -> None:
        self.store.delete_software(app_id)
        self._notify_catalog_changed()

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
        elif platform.system() == "Windows" and executable.lower().endswith((".cmd", ".bat")):
            cmd = ["cmd.exe", "/c", executable, *extra]
            if file_path:
                cmd.append(file_path)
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
                popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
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
        if file_path:
            self.recent_files.record_file(app_id, str(file_path))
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

    def _get_software_tools(
        self, client_id: str | None = None, *, direct_only: bool = False
    ) -> list[types.Tool]:
        enabled_apps = [
            a
            for a in self.store.list_software()
            if a.enabled
            and self._is_software_allowed_for_client(a.id, client_id)
            and (not direct_only or a.expose_directly)
        ]
        if not enabled_apps:
            return []

        tools: list[types.Tool] = []
        if not direct_only:
            tools.append(
                types.Tool(
                    name="software__list",
                    description="List all enabled local computer software registered in this Unified MCP Server.",
                    input_schema={"type": "object", "properties": {}},
                )
            )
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
            "tool_exposure",
            "allowed_servers",
            "allowed_software",
        ):
            val = getattr(payload, field)
            if val is not None:
                if field in ("allowed_servers", "allowed_software"):
                    val = list(dict.fromkeys(val))
                updates[field] = val
        updated = existing.model_copy(update=updates)
        saved = self.store.update_ai_tool(tool_id, updated)
        self._notify_catalog_changed()
        return saved

    def delete_ai_tool(self, tool_id: str) -> None:
        self.store.delete_ai_tool(tool_id)
        self._notify_catalog_changed()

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

    def _is_allowed_for_client(
        self, item_id: str, client_id: str | None, *, is_software: bool = False
    ) -> bool:
        if client_id is None:
            return True
        tool = self.store.get_ai_tool(client_id)
        if tool is None or not tool.enabled:
            return False
        if tool.access_mode == "all":
            return True
        allowed = tool.allowed_software if is_software else tool.allowed_servers
        return item_id in allowed

    def _is_server_allowed_for_client(self, server_id: str, client_id: str | None) -> bool:
        return self._is_allowed_for_client(server_id, client_id, is_software=False)

    def _is_software_allowed_for_client(self, app_id: str, client_id: str | None) -> bool:
        return self._is_allowed_for_client(app_id, client_id, is_software=True)

    def _iter_connected_servers(
        self, client_id: str | None = None
    ) -> list[tuple[ServerConfig, _ManagedConnection]]:
        connected: list[tuple[ServerConfig, _ManagedConnection]] = []
        for config in self.store.list_servers():
            if not config.enabled or not self._is_server_allowed_for_client(config.id, client_id):
                continue
            conn = self._connections.get(config.id)
            if conn and conn.status == "connected":
                connected.append((config, conn))
        return connected

    @staticmethod
    def _text_result(text: str, *, is_error: bool = False) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            is_error=is_error,
        )

    @classmethod
    def _json_result(cls, payload: Any, *, is_error: bool = False) -> types.CallToolResult:
        return cls._text_result(json.dumps(payload, separators=(",", ":")), is_error=is_error)

    # ------------------------------------------------------------------
    # Unified MCP aggregation & routing
    # ------------------------------------------------------------------

    def _is_router_mode(self, client_id: str | None) -> bool:
        if client_id is None:
            return False
        tool = self.store.get_ai_tool(client_id)
        return tool is not None and tool.enabled and tool.tool_exposure == "router"

    def _get_router_server_index(self, client_id: str | None = None) -> str:
        """Build a concise inline summary of accessible servers for router meta-tool descriptions."""
        parts = [
            f"{config.id} ({config.name}: {len(conn.tools)} tools)"
            for config, conn in self._iter_connected_servers(client_id)
        ]
        if any(
            a.enabled and self._is_software_allowed_for_client(a.id, client_id)
            for a in self.store.list_software()
        ):
            parts.append("software (Local Software)")
        if not parts:
            return "No servers currently connected."
        return "Available servers: " + ", ".join(parts) + "."

    def _get_router_meta_tools(self, client_id: str | None = None) -> list[types.Tool]:
        server_index = self._get_router_server_index(client_id)
        return [
            types.Tool(
                name="unified__list_servers",
                description=(
                    "List all connected downstream MCP servers and enabled local software "
                    "accessible to this client, along with tool counts."
                ),
                input_schema={"type": "object", "properties": {}},
            ),
            types.Tool(
                name="unified__describe_server",
                description=(
                    "List tool names and descriptions for a specific downstream MCP server or "
                    "'software'. Schemas are omitted by default (include_schemas=false) because "
                    "some servers (e.g. PdfCraft) expose 200+ tools; prefer unified__find_tools "
                    f"then unified__describe_tool for a single tool. {server_index}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "server_id": {
                            "type": "string",
                            "description": "Downstream server id (or 'software' for local software tools).",
                        },
                        "include_schemas": {
                            "type": "boolean",
                            "description": (
                                f"Include full input/output JSON schemas (default false; "
                                f"capped at {DESCRIBE_SERVER_SCHEMA_LIMIT} tools)."
                            ),
                        },
                    },
                    "required": ["server_id"],
                },
            ),
            types.Tool(
                name="unified__find_tools",
                description=(
                    "Search available tools across connected downstream MCP servers and local "
                    f"software by keyword, server_id, or pagination. {server_index}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Case-insensitive substring to match tool name or description.",
                        },
                        "server_id": {
                            "type": "string",
                            "description": "Optional server id (or 'software' for local software tools).",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of matching tools to return (default 50, max 200).",
                        },
                        "offset": {
                            "type": "integer",
                            "description": "Pagination offset (default 0).",
                        },
                    },
                },
            ),
            types.Tool(
                name="unified__describe_tool",
                description=(
                    "Get the full input/output schema and description for a specific tool "
                    "discovered via unified__find_tools."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "tool_name": {
                            "type": "string",
                            "description": "Unified tool name (<server_id>__<tool>) or bare tool name when server_id is given.",
                        },
                        "server_id": {
                            "type": "string",
                            "description": "Optional downstream server id (or 'software').",
                        },
                    },
                    "required": ["tool_name"],
                },
            ),
            types.Tool(
                name="unified__call_tool",
                description=(
                    f"Execute any allowed downstream MCP tool or local software tool. {server_index}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "tool_name": {
                            "type": "string",
                            "description": "Unified tool name (<server_id>__<tool>) or bare tool name when server_id is given.",
                        },
                        "server_id": {
                            "type": "string",
                            "description": "Optional downstream server id (or 'software').",
                        },
                        "arguments": {
                            "type": "object",
                            "description": "Arguments object to pass to the target tool.",
                        },
                    },
                    "required": ["tool_name"],
                },
            ),
            types.Tool(
                name="unified__call_tools",
                description=(
                    "Execute multiple independent downstream MCP or local software tool calls in "
                    f"one round-trip. {server_index}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "calls": {
                            "type": "array",
                            "description": "List of tool calls to execute concurrently.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "tool_name": {
                                        "type": "string",
                                        "description": "Unified tool name (<server_id>__<tool>) or bare tool name when server_id is given.",
                                    },
                                    "server_id": {
                                        "type": "string",
                                        "description": "Optional downstream server id (or 'software').",
                                    },
                                    "arguments": {
                                        "type": "object",
                                        "description": "Arguments object to pass to the target tool.",
                                    },
                                },
                                "required": ["tool_name"],
                            },
                        },
                    },
                    "required": ["calls"],
                },
            ),
        ]

    def _get_flat_tools(
        self, client_id: str | None = None, *, direct_only: bool = False
    ) -> list[types.Tool]:
        aggregated: list[types.Tool] = []
        for config, conn in self._iter_connected_servers(client_id):
            if direct_only and not config.expose_directly:
                continue
            for tool in conn.tools:
                desc_prefix = f"[{config.name}] "
                description = (
                    f"{desc_prefix}{tool.description}" if tool.description else desc_prefix.strip()
                )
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
        aggregated.extend(self._get_software_tools(client_id=client_id, direct_only=direct_only))
        return aggregated

    def get_all_tools(self, client_id: str | None = None) -> list[types.Tool]:
        if self._is_router_mode(client_id):
            if client_id is not None:
                tool = self.store.get_ai_tool(client_id)
                if tool is None or not tool.enabled:
                    return []
            return self._get_router_meta_tools(client_id=client_id) + self._get_flat_tools(
                client_id=client_id, direct_only=True
            )
        return self._get_flat_tools(client_id=client_id)

    @staticmethod
    def _resolve_router_tool_name(tool_name: str, server_id: str | None = None) -> str:
        cleaned_tool = tool_name.strip()
        if server_id and server_id.strip():
            sid = server_id.strip()
            if not cleaned_tool.startswith(f"{sid}{NAMESPACE_SEP}"):
                return make_unified_name(sid, cleaned_tool)
        return cleaned_tool

    async def _call_router_meta_tool(
        self,
        unified_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        client_id: str | None = None,
    ) -> types.CallToolResult:
        args = arguments or {}

        if unified_name == "unified__list_servers":
            servers = []
            for config, conn in self._iter_connected_servers(client_id):
                item: dict[str, Any] = {
                    "id": config.id,
                    "name": config.name,
                    "description": config.description,
                    "expose_directly": config.expose_directly,
                    "tool_count": len(conn.tools),
                    "resource_count": len(conn.resources),
                    "prompt_count": len(conn.prompts),
                }
                hint = _get_server_usage_hint(config.id)
                if hint:
                    item["usage_hint"] = hint
                servers.append(item)
            software = []
            sw_hint = _get_server_usage_hint("software")
            for app in self.store.list_software():
                if app.enabled and self._is_software_allowed_for_client(app.id, client_id):
                    sw_item: dict[str, Any] = {
                        "id": app.id,
                        "name": app.name,
                        "description": app.description,
                        "expose_directly": app.expose_directly,
                        "has_cli": bool(app.cli_executable),
                    }
                    if sw_hint:
                        sw_item["usage_hint"] = sw_hint
                    software.append(sw_item)
            return self._json_result({"servers": servers, "software": software})

        if unified_name == "unified__describe_server":
            server_id = str(args.get("server_id") or "").strip()
            if not server_id:
                return self._text_result("Missing required argument 'server_id'.", is_error=True)
            include_schemas = bool(args.get("include_schemas", False))

            server_name: str | None = None
            server_desc = ""
            if server_id == "software":
                has_sw = any(
                    a.enabled and self._is_software_allowed_for_client(a.id, client_id)
                    for a in self.store.list_software()
                )
                if has_sw:
                    server_name = "Local Software"
                    server_desc = "Local desktop applications and CLI tools."
            else:
                for config, _ in self._iter_connected_servers(client_id):
                    if config.id == server_id:
                        server_name = config.name
                        server_desc = config.description
                        break

            if server_name is None:
                return self._text_result(
                    f"Server '{server_id}' not found, not connected, or not enabled for this client.",
                    is_error=True,
                )

            matched_tools: list[tuple[str, types.Tool]] = []
            for t in self._get_flat_tools(client_id=client_id):
                try:
                    sid, raw_name = split_unified_name(t.name)
                except ValueError:
                    continue
                if sid == server_id:
                    matched_tools.append((raw_name, t))

            schemas_omitted = False
            if include_schemas and len(matched_tools) > DESCRIBE_SERVER_SCHEMA_LIMIT:
                include_schemas = False
                schemas_omitted = True

            server_tools: list[dict[str, Any]] = []
            for raw_name, t in matched_tools:
                entry: dict[str, Any] = {
                    "unified_name": t.name,
                    "name": raw_name,
                    "description": t.description or "",
                }
                if include_schemas:
                    entry["input_schema"] = t.input_schema
                    if t.output_schema is not None:
                        entry["output_schema"] = t.output_schema
                server_tools.append(entry)

            payload: dict[str, Any] = {
                "server_id": server_id,
                "name": server_name,
                "description": server_desc,
                "tool_count": len(server_tools),
                "tools": server_tools,
            }
            hint = _get_server_usage_hint(server_id)
            if hint:
                payload["usage_hint"] = hint
            if schemas_omitted:
                payload["schemas_omitted"] = True
                payload["note"] = (
                    f"Schemas omitted because '{server_id}' has {len(server_tools)} tools "
                    f"(limit {DESCRIBE_SERVER_SCHEMA_LIMIT}). Use unified__find_tools + "
                    "unified__describe_tool for individual tools."
                )
            return self._json_result(payload)

        if unified_name == "unified__find_tools":
            query = str(args.get("query") or "").strip().lower()
            server_filter = str(args.get("server_id") or "").strip()
            try:
                limit = max(1, min(int(args.get("limit", 50)), 200))
            except (TypeError, ValueError):
                limit = 50
            try:
                offset = max(0, int(args.get("offset", 0)))
            except (TypeError, ValueError):
                offset = 0

            all_tools = self._get_flat_tools(client_id=client_id)
            matches: list[dict[str, Any]] = []
            for t in all_tools:
                try:
                    sid, raw_name = split_unified_name(t.name)
                except ValueError:
                    sid, raw_name = "", t.name
                if server_filter and sid != server_filter:
                    continue
                if query:
                    haystack = f"{t.name} {raw_name} {t.description or ''}".lower()
                    if query not in haystack:
                        continue
                matches.append(
                    {
                        "unified_name": t.name,
                        "server_id": sid,
                        "name": raw_name,
                        "description": t.description or "",
                    }
                )
            page = matches[offset : offset + limit]
            return self._json_result(
                {
                    "total": len(matches),
                    "offset": offset,
                    "limit": limit,
                    "tools": page,
                }
            )

        if unified_name == "unified__describe_tool":
            raw_tool_name = str(args.get("tool_name") or "").strip()
            if not raw_tool_name:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="Missing required argument 'tool_name'.")],
                    is_error=True,
                )
            target_name = self._resolve_router_tool_name(raw_tool_name, args.get("server_id"))
            for t in self._get_flat_tools(client_id=client_id):
                if t.name == target_name:
                    try:
                        sid, raw_name = split_unified_name(t.name)
                    except ValueError:
                        sid, raw_name = "", t.name
                    payload = {
                        "unified_name": t.name,
                        "server_id": sid,
                        "name": raw_name,
                        "description": t.description or "",
                        "input_schema": t.input_schema,
                        "output_schema": t.output_schema,
                    }
                    return self._json_result(payload)
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=f"Tool '{target_name}' not found or not enabled for this client.",
                    )
                ],
                is_error=True,
            )

        if unified_name == "unified__call_tool":
            raw_tool_name = str(args.get("tool_name") or "").strip()
            if not raw_tool_name:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="Missing required argument 'tool_name'.")],
                    is_error=True,
                )
            target_name = self._resolve_router_tool_name(raw_tool_name, args.get("server_id"))
            if target_name.startswith(f"unified{NAMESPACE_SEP}"):
                return types.CallToolResult(
                    content=[
                        types.TextContent(
                            type="text",
                            text="Cannot invoke unified__* meta-tools recursively via unified__call_tool.",
                        )
                    ],
                    is_error=True,
                )
            target_args = args.get("arguments")
            if target_args is not None and not isinstance(target_args, dict):
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="'arguments' must be an object.")],
                    is_error=True,
                )
            return await self.call_tool(target_name, target_args or {}, client_id=client_id)

        if unified_name == "unified__call_tools":
            raw_calls = args.get("calls")
            if not isinstance(raw_calls, list) or not raw_calls:
                return self._text_result("'calls' must be a non-empty list.", is_error=True)

            async def _run_one(item: Any) -> dict[str, Any]:
                if not isinstance(item, dict):
                    return {"tool_name": "", "is_error": True, "text": "Each call must be an object."}
                raw_tool_name = str(item.get("tool_name") or "").strip()
                if not raw_tool_name:
                    return {
                        "tool_name": "",
                        "is_error": True,
                        "text": "Missing required argument 'tool_name'.",
                    }
                target_name = self._resolve_router_tool_name(raw_tool_name, item.get("server_id"))
                if target_name.startswith(f"unified{NAMESPACE_SEP}"):
                    return {
                        "tool_name": target_name,
                        "is_error": True,
                        "text": "Cannot invoke unified__* meta-tools recursively via unified__call_tools.",
                    }
                target_args = item.get("arguments")
                if target_args is not None and not isinstance(target_args, dict):
                    return {
                        "tool_name": target_name,
                        "is_error": True,
                        "text": "'arguments' must be an object.",
                    }
                res = await self.call_tool(target_name, target_args or {}, client_id=client_id)
                texts = [
                    getattr(c, "text", "")
                    for c in res.content
                    if getattr(c, "type", None) == "text"
                ]
                return {
                    "tool_name": target_name,
                    "is_error": bool(res.is_error),
                    "text": "\n".join(texts) if len(texts) != 1 else texts[0],
                }

            results = await asyncio.gather(*(_run_one(c) for c in raw_calls))
            any_error = any(r["is_error"] for r in results)
            return self._json_result({"results": list(results)}, is_error=any_error)

        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"Unknown meta-tool '{unified_name}'.")],
            is_error=True,
        )

    async def _call_software_tool(
        self,
        unified_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        client_id: str | None = None,
    ) -> types.CallToolResult:
        if unified_name == "software__list":
            apps = [
                a.model_dump(mode="json")
                for a in self.store.list_software()
                if a.enabled and self._is_software_allowed_for_client(a.id, client_id)
            ]
            return self._json_result(apps)

        args_dict = arguments or {}
        prefix_map = (
            ("software__launch_", "launch"),
            ("software__status_", "status"),
            ("software__cli_", "cli"),
            ("software__blender_python_", "blender_python"),
        )
        action = ""
        app_id = ""
        for prefix, act in prefix_map:
            if unified_name.startswith(prefix):
                action = act
                app_id = unified_name[len(prefix) :]
                break

        if not action:
            return self._text_result(f"Unknown software tool '{unified_name}'.", is_error=True)

        if not self._is_software_allowed_for_client(app_id, client_id):
            return self._text_result(
                f"Software '{app_id}' is not enabled for this client.", is_error=True
            )

        try:
            if action == "launch":
                file_arg = args_dict.get("file_path")
                info = self.launch_software(
                    app_id,
                    extra_args=args_dict.get("args"),
                    file_path=file_arg,
                )
                if file_arg:
                    self.recent_files.record_file(app_id, str(file_arg))
                return self._json_result(info)
            if action == "status":
                return self._json_result(self.check_software_running(app_id))
            if action == "cli":
                info = await asyncio.to_thread(
                    self.run_software_cli,
                    app_id,
                    args_dict.get("args") or [],
                    float(args_dict.get("timeout_seconds") or 60.0),
                )
                if info["exit_code"] == 0:
                    app_cfg = self.store.get_software(app_id)
                    roots = extract_cli_roots(app_cfg.default_args, app_cfg.cwd) if app_cfg else []
                    self.recent_files.record_from_tool_call(
                        app_id, args_dict, [info.get("stdout", "")], search_roots=roots
                    )
                return self._json_result(info, is_error=info["exit_code"] != 0)
            info = await asyncio.to_thread(
                self.run_blender_python,
                app_id,
                str(args_dict.get("python_code") or ""),
                args_dict.get("blend_file"),
                float(args_dict.get("timeout_seconds") or 120.0),
            )
            if info["exit_code"] == 0:
                app_cfg = self.store.get_software(app_id)
                roots = extract_cli_roots(app_cfg.default_args, app_cfg.cwd) if app_cfg else []
                self.recent_files.record_from_tool_call(
                    app_id, args_dict, [info.get("stdout", "")], search_roots=roots
                )
            return self._json_result(info, is_error=info["exit_code"] != 0)
        except Exception as exc:
            return self._text_result(str(exc), is_error=True)

    async def call_tool(
        self,
        unified_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        client_id: str | None = None,
    ) -> types.CallToolResult:
        if unified_name.startswith(f"unified{NAMESPACE_SEP}"):
            return await self._call_router_meta_tool(unified_name, arguments, client_id=client_id)
        if unified_name.startswith("software__"):
            return await self._call_software_tool(unified_name, arguments, client_id=client_id)

        try:
            server_id, tool_name = split_unified_name(unified_name)
        except ValueError as exc:
            return self._text_result(str(exc), is_error=True)

        if not self._is_server_allowed_for_client(server_id, client_id):
            return self._text_result(
                f"Downstream MCP server '{server_id}' is not enabled for this client.",
                is_error=True,
            )

        conn = self._connections.get(server_id)
        if not conn or conn.status != "connected" or not conn.session:
            return self._text_result(
                f"Downstream MCP server '{server_id}' is not connected.",
                is_error=True,
            )

        result = await conn.session.call_tool(tool_name, arguments or {})
        if isinstance(result, types.CallToolResult):
            if not getattr(result, "is_error", False):
                texts = [
                    getattr(c, "text", "")
                    for c in result.content
                    if getattr(c, "type", None) == "text"
                ]
                roots = extract_cli_roots(conn.config.args, conn.config.cwd)
                self.recent_files.record_from_tool_call(
                    server_id, arguments, texts, search_roots=roots
                )
            return _truncate_call_result(result)
        return _truncate_call_result(self._text_result(str(result)))

    def get_all_resources(self, client_id: str | None = None) -> list[types.Resource]:
        aggregated: list[types.Resource] = []
        for config, conn in self._iter_connected_servers(client_id):
            for res in conn.resources:
                desc_prefix = f"[{config.name}] "
                description = (
                    f"{desc_prefix}{res.description}" if res.description else desc_prefix.strip()
                )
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
        for _, conn in self._iter_connected_servers(client_id):
            if conn.session and any(str(r.uri) == str(uri) for r in conn.resources):
                target_conn = conn
                break

        if not target_conn or not target_conn.session:
            raise ValueError(f"No connected downstream MCP server owns resource URI '{uri}'.")

        result = await target_conn.session.read_resource(str(uri))
        if isinstance(result, types.ReadResourceResult):
            return result
        raise RuntimeError(f"Unexpected read_resource response from '{target_conn.config.id}'.")

    def get_all_prompts(self, client_id: str | None = None) -> list[types.Prompt]:
        aggregated: list[types.Prompt] = [
            types.Prompt(
                name=UNIFIED_USAGE_PROMPT_NAME,
                title="Unified MCP Usage Protocol",
                description=(
                    "Concise router protocol for AI agents: list_servers -> find_tools / "
                    "describe_tool -> native batch calls (no Python/CLI CAD wrappers)."
                ),
                arguments=[],
            )
        ]
        for config, conn in self._iter_connected_servers(client_id):
            for prompt in conn.prompts:
                desc_prefix = f"[{config.name}] "
                description = (
                    f"{desc_prefix}{prompt.description}"
                    if prompt.description
                    else desc_prefix.strip()
                )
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
        if unified_name == UNIFIED_USAGE_PROMPT_NAME:
            return types.GetPromptResult(
                description="Unified MCP router protocol",
                messages=[
                    types.PromptMessage(
                        role="user",
                        content=types.TextContent(type="text", text=UNIFIED_USAGE_PROMPT_TEXT),
                    )
                ],
            )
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
