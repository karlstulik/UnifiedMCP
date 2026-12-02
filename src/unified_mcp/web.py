from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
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
from unified_mcp.manager import MCPServerManager
from unified_mcp.models import (
    ServerCreateRequest,
    ServerStateResponse,
    ServerUpdateRequest,
)

STATIC_DIR = Path(__file__).parent / "static"


class ToggleRequest(BaseModel):
    enabled: bool


def create_web_app(
    manager: MCPServerManager,
    mcp_server: Server[Any],
    *,
    mount_mcp: bool = True,
    manage_lifecycle: bool = True,
    transport_mode: str = "http",
) -> FastAPI:
    """Create the FastAPI management UI + REST API, optionally mounting MCP endpoints."""

    session_manager = StreamableHTTPSessionManager(app=mcp_server, stateless=False) if mount_mcp else None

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

    # ------------------------------------------------------------------
    # Web UI
    # ------------------------------------------------------------------

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    # ------------------------------------------------------------------
    # Management REST API
    # ------------------------------------------------------------------

    @app.get("/api/info")
    async def get_info() -> dict[str, Any]:
        states = manager.list_server_states()
        connected = sum(1 for s in states if s.status == "connected")
        total_tools = sum(len(s.tools) for s in states)
        total_resources = sum(len(s.resources) for s in states)
        total_prompts = sum(len(s.prompts) for s in states)
        return {
            "version": __version__,
            "transport_mode": transport_mode,
            "config_path": str(manager.store.path),
            "mcp_endpoints": {
                "streamable_http": "/mcp" if mount_mcp else None,
                "sse": "/sse" if mount_mcp else None,
            },
            "stats": {
                "total_servers": len(states),
                "connected_servers": connected,
                "total_tools": total_tools,
                "total_resources": total_resources,
                "total_prompts": total_prompts,
            },
        }

    @app.get("/api/servers", response_model=list[ServerStateResponse])
    async def list_servers() -> list[ServerStateResponse]:
        return manager.list_server_states()

    @app.get("/api/servers/{server_id}", response_model=ServerStateResponse)
    async def get_server(server_id: str) -> ServerStateResponse:
        try:
            return manager.get_server_state(server_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/servers", response_model=ServerStateResponse, status_code=201)
    async def create_server(payload: ServerCreateRequest) -> ServerStateResponse:
        try:
            return await manager.create_server(payload)
        except (ValueError, ValidationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/servers/{server_id}", response_model=ServerStateResponse)
    async def update_server(server_id: str, payload: ServerUpdateRequest) -> ServerStateResponse:
        try:
            return await manager.update_server(server_id, payload)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, ValidationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/servers/{server_id}", status_code=204)
    async def delete_server(server_id: str) -> Response:
        try:
            await manager.delete_server(server_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(status_code=204)

    @app.post("/api/servers/{server_id}/toggle", response_model=ServerStateResponse)
    async def toggle_server(server_id: str, payload: ToggleRequest) -> ServerStateResponse:
        try:
            return await manager.set_enabled(server_id, payload.enabled)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/servers/{server_id}/reconnect", response_model=ServerStateResponse)
    async def reconnect_server(server_id: str) -> ServerStateResponse:
        try:
            return await manager.reconnect_server(server_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/servers/{server_id}/refresh", response_model=ServerStateResponse)
    async def refresh_server(server_id: str) -> ServerStateResponse:
        try:
            return await manager.refresh_server(server_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/tools")
    async def list_aggregated_tools() -> JSONResponse:
        tools = [t.model_dump(mode="json", by_alias=True) for t in manager.get_all_tools()]
        return JSONResponse(content={"tools": tools})

    # ------------------------------------------------------------------
    # MCP Transports (Streamable HTTP at /mcp + Legacy SSE at /sse)
    # ------------------------------------------------------------------

    if mount_mcp and session_manager is not None:
        streamable_app = StreamableHTTPASGIApp(session_manager)
        app.router.routes.append(Route("/mcp", endpoint=streamable_app))

        sse_transport = SseServerTransport("/messages/")

        async def handle_sse(request: Request) -> Response:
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

        app.router.routes.append(Route("/sse", endpoint=handle_sse, methods=["GET"]))
        app.router.routes.append(Mount("/messages/", app=sse_transport.handle_post_message))

    return app
