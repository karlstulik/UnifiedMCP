from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, TypeVar

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.sse import SseServerTransport
from mcp.server.streamable_http_manager import (
    StreamableHTTPASGIApp,
    StreamableHTTPSessionManager,
)
from pydantic import BaseModel, ValidationError
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Mount, Route

from unified_mcp import __version__
from unified_mcp.ai_tools import (
    DetectedAITool,
    build_ai_tool_config_snippet,
    detect_installed_ai_tools,
    read_ai_tool_config_file,
    sync_ai_tool_config,
)
from unified_mcp.detector import (
    AutoDetectResponse,
    refresh_detected_added_flags,
    run_auto_detect,
)
from unified_mcp.icons import extract_icon_png, resolve_icon_executable
from unified_mcp.manager import MCPServerManager
from unified_mcp.models import (
    AIToolConfig,
    AIToolCreateRequest,
    AIToolUpdateRequest,
    AppSettingsUpdateRequest,
    LocalSoftwareConfig,
    LocalSoftwareCreateRequest,
    LocalSoftwareUpdateRequest,
    ServerCreateRequest,
    ServerStateResponse,
    ServerUpdateRequest,
)
from unified_mcp.startup import get_start_on_boot, is_startup_supported, set_start_on_boot
from unified_mcp.unified_server import current_client_id

STATIC_DIR = Path(__file__).parent / "static"
logger = logging.getLogger(__name__)
T = TypeVar("T")


class ToggleRequest(BaseModel):
    enabled: bool


class BulkImportRequest(BaseModel):
    servers: list[ServerCreateRequest]


class BulkSoftwareImportRequest(BaseModel):
    software: list[LocalSoftwareCreateRequest]


class BulkAIToolImportRequest(BaseModel):
    ai_tools: list[AIToolCreateRequest]


class SyncAIToolRequest(BaseModel):
    transport: Literal["http", "stdio", "auto"] = "auto"
    base_url: str | None = None


class LaunchExecutableRequest(BaseModel):
    executable: str
    name: str | None = None


class OpenProgramFileRequest(BaseModel):
    item_type: Literal["server", "software"]
    item_id: str
    path: str


async def _call_api(fn: Callable[[], Awaitable[T] | T]) -> T:
    """Execute a manager operation and map domain exceptions to HTTP status codes."""
    try:
        result = fn()
        if hasattr(result, "__await__"):
            return await result  # type: ignore[misc]
        return result  # type: ignore[return-value]
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, ValidationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def create_web_app(
    manager: MCPServerManager,
    mcp_server: Server[Any],
    *,
    mount_mcp: bool = True,
    manage_lifecycle: bool = True,
    transport_mode: str = "http",
) -> FastAPI:
    """Create the FastAPI management UI + REST API, optionally mounting MCP endpoints."""

    session_manager = (
        StreamableHTTPSessionManager(app=mcp_server, stateless=False) if mount_mcp else None
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if manage_lifecycle:
            await manager.start_all()
        try:
            if session_manager is not None:
                async with session_manager.run():
                    yield
            else:
                yield
        finally:
            if manage_lifecycle:
                await manager.stop_all()

    app = FastAPI(
        title="Unified MCP Server",
        version=__version__,
        lifespan=lifespan,
    )

    async def _refresh_and_sync_ai_tools(
        base_url: str,
        tool_ids: list[str] | None = None,
    ) -> None:
        target_client = tool_ids[0] if tool_ids and len(tool_ids) == 1 else None
        await manager.refresh_client_catalog(target_client)

        if not manager.store.get_settings().auto_sync_ai_tools:
            return

        servers = manager.store.list_servers()
        software = manager.store.list_software()
        if tool_ids is not None:
            tools = []
            for tid in tool_ids:
                try:
                    tools.append(manager.get_ai_tool(tid))
                except KeyError:
                    continue
        else:
            tools = manager.list_ai_tools()

        for tool in tools:
            if not tool.enabled or not tool.config_path:
                continue
            try:
                sync_ai_tool_config(
                    tool,
                    servers,
                    software,
                    base_url=base_url,
                    transport="auto",
                )
            except Exception as exc:
                logger.warning("Auto-sync skipped/failed for AI tool '%s': %s", tool.id, exc)

    # ------------------------------------------------------------------
    # Web UI
    # ------------------------------------------------------------------

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/icon", include_in_schema=False)
    async def get_item_icon(
        path: str = "",
        command: str = "",
        name: str = "",
        size: int = 48,
    ) -> Response:
        clamped_size = max(16, min(size, 128))
        source = resolve_icon_executable(
            executable=path or None,
            command=command or None,
            name=name or None,
        )
        if source is None:
            return Response(status_code=404)
        png_bytes = extract_icon_png(source, size=clamped_size)
        if not png_bytes:
            return Response(status_code=404)
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    # ------------------------------------------------------------------
    # Overview & Tools
    # ------------------------------------------------------------------

    @app.get("/api/info")
    async def get_info() -> dict[str, Any]:
        states = manager.list_server_states()
        software = manager.list_software()
        ai_tools = manager.list_ai_tools()
        return {
            "version": __version__,
            "transport_mode": transport_mode,
            "config_path": str(manager.store.path),
            "mcp_endpoints": {
                "streamable_http": "/mcp" if mount_mcp else None,
                "sse": "/sse" if mount_mcp else None,
            },
            "stats": {
                "total_ai_tools": len(ai_tools),
                "total_servers": len(states),
                "connected_servers": sum(1 for s in states if s.status == "connected"),
                "total_software": len(software),
                "enabled_software": sum(1 for a in software if a.enabled),
                "total_tools": len(manager.get_all_tools()),
                "total_resources": sum(len(s.resources) for s in states),
                "total_prompts": sum(len(s.prompts) for s in states),
            },
        }

    @app.get("/api/tools")
    async def list_aggregated_tools() -> JSONResponse:
        tools = [t.model_dump(mode="json", by_alias=True) for t in manager.get_all_tools()]
        return JSONResponse(content={"tools": tools})

    # ------------------------------------------------------------------
    # General Application Options / Settings
    # ------------------------------------------------------------------

    @app.get("/api/settings")
    async def get_settings() -> dict[str, Any]:
        settings = manager.store.get_settings()
        supported = is_startup_supported()
        if supported:
            actual_boot = get_start_on_boot()
            if actual_boot != settings.start_on_boot:
                settings = manager.store.update_settings(
                    AppSettingsUpdateRequest(start_on_boot=actual_boot)
                )
        data = settings.model_dump(mode="json")
        data["startup_supported"] = supported
        return data

    @app.put("/api/settings")
    async def update_settings(payload: AppSettingsUpdateRequest) -> dict[str, Any]:
        current = manager.store.get_settings()
        next_boot = payload.start_on_boot if payload.start_on_boot is not None else current.start_on_boot
        next_minimized = (
            payload.start_minimized if payload.start_minimized is not None else current.start_minimized
        )
        supported = is_startup_supported()
        if payload.start_on_boot is not None or (
            payload.start_minimized is not None and next_boot
        ):
            try:
                effective_boot = set_start_on_boot(next_boot, minimized=next_minimized)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            payload = payload.model_copy(update={"start_on_boot": effective_boot})

        updated = manager.store.update_settings(payload)
        data = updated.model_dump(mode="json")
        data["startup_supported"] = supported
        return data

    # ------------------------------------------------------------------
    # Downstream MCP Servers
    # ------------------------------------------------------------------

    @app.get("/api/servers", response_model=list[ServerStateResponse])
    async def list_servers() -> list[ServerStateResponse]:
        return manager.list_server_states()

    @app.get("/api/servers/{server_id}", response_model=ServerStateResponse)
    async def get_server(server_id: str) -> ServerStateResponse:
        return await _call_api(lambda: manager.get_server_state(server_id))

    @app.post("/api/servers", response_model=ServerStateResponse, status_code=201)
    async def create_server(payload: ServerCreateRequest, request: Request) -> ServerStateResponse:
        state = await _call_api(lambda: manager.create_server(payload))
        if manager.store.get_software(state.config.id) is not None:
            manager.delete_software(state.config.id)
        await _refresh_and_sync_ai_tools(str(request.base_url).rstrip("/"))
        return state

    @app.put("/api/servers/{server_id}", response_model=ServerStateResponse)
    async def update_server(
        server_id: str, payload: ServerUpdateRequest, request: Request
    ) -> ServerStateResponse:
        state = await _call_api(lambda: manager.update_server(server_id, payload))
        await _refresh_and_sync_ai_tools(str(request.base_url).rstrip("/"))
        return state

    @app.delete("/api/servers/{server_id}", status_code=204)
    async def delete_server(server_id: str, request: Request) -> Response:
        await _call_api(lambda: manager.delete_server(server_id))
        await _refresh_and_sync_ai_tools(str(request.base_url).rstrip("/"))
        return Response(status_code=204)

    @app.post("/api/servers/{server_id}/toggle", response_model=ServerStateResponse)
    async def toggle_server(
        server_id: str, payload: ToggleRequest, request: Request
    ) -> ServerStateResponse:
        state = await _call_api(lambda: manager.set_enabled(server_id, payload.enabled))
        await _refresh_and_sync_ai_tools(str(request.base_url).rstrip("/"))
        return state

    @app.post("/api/servers/{server_id}/reconnect", response_model=ServerStateResponse)
    async def reconnect_server(server_id: str) -> ServerStateResponse:
        return await _call_api(lambda: manager.reconnect_server(server_id))

    @app.post("/api/servers/{server_id}/refresh", response_model=ServerStateResponse)
    async def refresh_server(server_id: str) -> ServerStateResponse:
        return await _call_api(lambda: manager.refresh_server(server_id))

    @app.post("/api/servers/{server_id}/launch")
    async def launch_server(server_id: str) -> dict[str, Any]:
        return await _call_api(lambda: manager.launch_server(server_id))

    # ------------------------------------------------------------------
    # Auto-Detection & Import
    # ------------------------------------------------------------------

    @app.get("/api/detect", response_model=AutoDetectResponse)
    async def auto_detect(refresh: bool = False) -> AutoDetectResponse:
        existing_ids = {s.id for s in manager.store.list_servers()}
        existing_software_ids = {a.id for a in manager.store.list_software()}
        cached = manager.store.get_discovery_cache()
        if cached is not None and not refresh:
            response = refresh_detected_added_flags(
                cached,
                existing_ids=existing_ids,
                existing_software_ids=existing_software_ids,
            )
            response.cached = True
            return response
        result = run_auto_detect(
            existing_ids=existing_ids,
            existing_software_ids=existing_software_ids,
            previous_result=cached,
        )
        manager.store.set_discovery_cache(result)
        return result

    @app.post("/api/detect/import")
    async def import_detected_servers(payload: BulkImportRequest) -> dict[str, Any]:
        added: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for req in payload.servers:
            try:
                state = await manager.create_server(req)
                if manager.store.get_software(state.config.id) is not None:
                    manager.delete_software(state.config.id)
                added.append(state.model_dump(mode="json"))
            except Exception as exc:
                errors.append({"id": req.id or req.name, "error": str(exc)})
        return {"added": added, "errors": errors}

    @app.post("/api/detect/import-software")
    async def import_detected_software(payload: BulkSoftwareImportRequest) -> dict[str, Any]:
        added: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for req in payload.software:
            try:
                app_cfg = manager.create_software(req)
                added.append(app_cfg.model_dump(mode="json"))
            except Exception as exc:
                errors.append({"id": req.id or req.name, "error": str(exc)})
        return {"added": added, "errors": errors}

    @app.post("/api/detect/launch-software")
    async def launch_detected_software(payload: LaunchExecutableRequest) -> dict[str, Any]:
        exe = payload.executable.strip()
        if not exe:
            raise HTTPException(status_code=400, detail="Executable path must be non-empty.")
        pid, cmd = await _call_api(lambda: manager._launch_detached(exe))
        return {
            "name": (payload.name or Path(exe).name).strip(),
            "pid": pid,
            "command": cmd,
        }

    # ------------------------------------------------------------------
    # Managed Local Computer Software API
    # ------------------------------------------------------------------

    @app.get("/api/software", response_model=list[LocalSoftwareConfig])
    async def list_software() -> list[LocalSoftwareConfig]:
        return manager.list_software()

    @app.post("/api/software", response_model=LocalSoftwareConfig, status_code=201)
    async def create_software(
        payload: LocalSoftwareCreateRequest, request: Request
    ) -> LocalSoftwareConfig:
        created = await _call_api(lambda: manager.create_software(payload))
        await _refresh_and_sync_ai_tools(str(request.base_url).rstrip("/"))
        return created

    @app.put("/api/software/{app_id}", response_model=LocalSoftwareConfig)
    async def update_software(
        app_id: str, payload: LocalSoftwareUpdateRequest, request: Request
    ) -> LocalSoftwareConfig:
        updated = await _call_api(lambda: manager.update_software(app_id, payload))
        await _refresh_and_sync_ai_tools(str(request.base_url).rstrip("/"))
        return updated

    @app.delete("/api/software/{app_id}", status_code=204)
    async def delete_software(app_id: str, request: Request) -> Response:
        await _call_api(lambda: manager.delete_software(app_id))
        await _refresh_and_sync_ai_tools(str(request.base_url).rstrip("/"))
        return Response(status_code=204)

    @app.post("/api/software/{app_id}/toggle", response_model=LocalSoftwareConfig)
    async def toggle_software(
        app_id: str, payload: ToggleRequest, request: Request
    ) -> LocalSoftwareConfig:
        updated = await _call_api(lambda: manager.set_software_enabled(app_id, payload.enabled))
        await _refresh_and_sync_ai_tools(str(request.base_url).rstrip("/"))
        return updated

    @app.post("/api/software/{app_id}/launch")
    async def launch_software(app_id: str) -> dict[str, Any]:
        return await _call_api(lambda: manager.launch_software(app_id))

    def _serialize_program_files(result: dict[str, Any]) -> dict[str, Any]:
        return {
            "servers": {
                k: [item.model_dump(mode="json") for item in v]
                for k, v in result["servers"].items()
            },
            "software": {
                k: [item.model_dump(mode="json") for item in v]
                for k, v in result["software"].items()
            },
        }

    @app.get("/api/program-files")
    async def list_program_files(limit: int = 20) -> dict[str, Any]:
        clamped_limit = max(1, min(limit, 50))
        result = await asyncio.to_thread(manager.list_all_program_files, clamped_limit)
        return _serialize_program_files(result)

    @app.get("/api/program-files/events")
    async def stream_program_files(
        request: Request,
        limit: int = 20,
        poll_interval: float = 2.5,
    ) -> StreamingResponse:
        clamped_limit = max(1, min(limit, 50))
        interval = max(0.1, min(float(poll_interval), 30.0))

        async def event_stream():
            loop = asyncio.get_running_loop()
            wake_event = asyncio.Event()

            def _on_file_recorded() -> None:
                try:
                    loop.call_soon_threadsafe(wake_event.set)
                except RuntimeError:
                    pass

            manager.recent_files.add_listener(_on_file_recorded)
            last_json = ""
            idle_ticks = 0
            try:
                initial = await asyncio.to_thread(manager.list_all_program_files, clamped_limit)
                last_json = json.dumps(_serialize_program_files(initial), sort_keys=True)
                yield f"event: program_files\ndata: {last_json}\n\n"

                while not await request.is_disconnected():
                    try:
                        await asyncio.wait_for(wake_event.wait(), timeout=interval)
                    except asyncio.TimeoutError:
                        pass
                    wake_event.clear()

                    if await request.is_disconnected():
                        break

                    current = await asyncio.to_thread(manager.list_all_program_files, clamped_limit)
                    current_json = json.dumps(_serialize_program_files(current), sort_keys=True)
                    if current_json != last_json:
                        last_json = current_json
                        idle_ticks = 0
                        yield f"event: program_files\ndata: {current_json}\n\n"
                    else:
                        idle_ticks += 1
                        if idle_ticks >= 6:
                            idle_ticks = 0
                            yield ": keepalive\n\n"
            finally:
                manager.recent_files.remove_listener(_on_file_recorded)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/program-files/open")
    async def open_program_file(payload: OpenProgramFileRequest) -> dict[str, Any]:
        return await _call_api(
            lambda: manager.open_program_file(payload.item_type, payload.item_id, payload.path)
        )

    # ------------------------------------------------------------------
    # AI Agents API
    # ------------------------------------------------------------------

    @app.get("/api/ai-tools", response_model=list[AIToolConfig])
    async def list_ai_tools() -> list[AIToolConfig]:
        return manager.list_ai_tools()

    @app.get("/api/ai-tools/detect", response_model=list[DetectedAITool])
    async def detect_ai_tools(q: str = "", include_all: bool = False) -> list[DetectedAITool]:
        existing_ids = {t.id for t in manager.list_ai_tools()}
        return detect_installed_ai_tools(
            existing_tool_ids=existing_ids,
            include_uninstalled=include_all,
            query=q,
        )

    @app.post("/api/ai-tools/import")
    async def import_ai_tools(payload: BulkAIToolImportRequest) -> dict[str, Any]:
        added: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for req in payload.ai_tools:
            try:
                cfg = manager.create_ai_tool(req)
                added.append(cfg.model_dump(mode="json"))
            except Exception as exc:
                errors.append({"id": req.id or req.name, "error": str(exc)})
        return {"added": added, "errors": errors}

    @app.post("/api/ai-tools/auto-register")
    async def auto_register_ai_tools() -> dict[str, Any]:
        existing_ids = {t.id for t in manager.list_ai_tools()}
        detected = detect_installed_ai_tools(existing_tool_ids=existing_ids)
        added = [
            manager.create_ai_tool(item.to_create_request()).model_dump(mode="json")
            for item in detected
            if not item.already_added
        ]
        return {"added": added, "detected": [d.model_dump(mode="json") for d in detected]}

    @app.post("/api/ai-tools", response_model=AIToolConfig, status_code=201)
    async def create_ai_tool(payload: AIToolCreateRequest) -> AIToolConfig:
        return await _call_api(lambda: manager.create_ai_tool(payload))

    @app.put("/api/ai-tools/{tool_id}", response_model=AIToolConfig)
    async def update_ai_tool(
        tool_id: str, payload: AIToolUpdateRequest, request: Request
    ) -> AIToolConfig:
        updated = await _call_api(lambda: manager.update_ai_tool(tool_id, payload))
        await _refresh_and_sync_ai_tools(str(request.base_url).rstrip("/"), [tool_id])
        return updated

    @app.delete("/api/ai-tools/{tool_id}", status_code=204)
    async def delete_ai_tool(tool_id: str) -> Response:
        await _call_api(lambda: manager.delete_ai_tool(tool_id))
        return Response(status_code=204)

    @app.get("/api/ai-tools/{tool_id}/snippet")
    async def get_ai_tool_snippet(
        tool_id: str,
        request: Request,
        transport: Literal["http", "stdio"] = "http",
    ) -> dict[str, Any]:
        tool = await _call_api(lambda: manager.get_ai_tool(tool_id))
        base_url = str(request.base_url).rstrip("/")
        snippet = build_ai_tool_config_snippet(
            tool,
            manager.store.list_servers(),
            manager.store.list_software(),
            base_url=base_url,
            transport=transport,
        )
        return {
            "tool_id": tool.id,
            "config_path": tool.config_path,
            "transport": transport,
            "snippet": snippet,
        }

    @app.post("/api/ai-tools/{tool_id}/sync")
    async def sync_ai_tool(
        tool_id: str,
        request: Request,
        payload: SyncAIToolRequest | None = None,
    ) -> dict[str, Any]:
        tool = await _call_api(lambda: manager.get_ai_tool(tool_id))
        req_body = payload or SyncAIToolRequest()
        base_url = (req_body.base_url or str(request.base_url)).rstrip("/")
        await manager.refresh_client_catalog(tool_id)
        return await _call_api(
            lambda: sync_ai_tool_config(
                tool,
                manager.store.list_servers(),
                manager.store.list_software(),
                base_url=base_url,
                transport=req_body.transport,
            )
        )

    @app.get("/api/ai-tools/{tool_id}/config-file")
    async def get_ai_tool_config_file(tool_id: str) -> dict[str, Any]:
        tool = await _call_api(lambda: manager.get_ai_tool(tool_id))
        return await _call_api(lambda: read_ai_tool_config_file(tool))

    @app.post("/api/ai-tools/{tool_id}/launch")
    async def launch_ai_tool(tool_id: str) -> dict[str, Any]:
        return await _call_api(lambda: manager.launch_ai_tool(tool_id))

    # ------------------------------------------------------------------
    # MCP Transports (Streamable HTTP at /mcp + Legacy SSE at /sse)
    # ------------------------------------------------------------------

    if mount_mcp and session_manager is not None:
        streamable_app = StreamableHTTPASGIApp(session_manager)

        class _ClientScopedASGI:
            def __init__(self, inner_app: Any) -> None:
                self.inner_app = inner_app

            async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
                path_params = scope.get("path_params") or {}
                client_id = path_params.get("client_id") or Request(scope).query_params.get("client")
                token = current_client_id.set(client_id)
                try:
                    await self.inner_app(scope, receive, send)
                finally:
                    current_client_id.reset(token)

        scoped_streamable_app = _ClientScopedASGI(streamable_app)
        app.router.routes.append(Route("/mcp", endpoint=scoped_streamable_app))
        app.router.routes.append(Route("/clients/{client_id}/mcp", endpoint=scoped_streamable_app))

        sse_transport = SseServerTransport("/messages/")

        async def handle_sse(request: Request) -> Response:
            client_id = request.path_params.get("client_id") or request.query_params.get("client")
            token = current_client_id.set(client_id)
            try:
                init_options = mcp_server.create_initialization_options(
                    notification_options=NotificationOptions(
                        tools_changed=True,
                        resources_changed=True,
                        prompts_changed=True,
                    )
                )
                async with sse_transport.connect_sse(
                    request.scope, request.receive, request._send
                ) as (read_stream, write_stream):
                    await mcp_server.run(read_stream, write_stream, init_options)
                return Response()
            finally:
                current_client_id.reset(token)

        app.router.routes.append(Route("/sse", endpoint=handle_sse, methods=["GET"]))
        app.router.routes.append(
            Route("/clients/{client_id}/sse", endpoint=handle_sse, methods=["GET"])
        )
        app.router.routes.append(Mount("/messages/", app=sse_transport.handle_post_message))

    return app
