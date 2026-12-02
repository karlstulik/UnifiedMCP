from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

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
from unified_mcp.ai_tools import (
    DetectedAITool,
    build_ai_tool_config_snippet,
    detect_installed_ai_tools,
    read_ai_tool_config_file,
    sync_ai_tool_config,
)
from unified_mcp.detector import AutoDetectResponse, run_auto_detect
from unified_mcp.manager import MCPServerManager
from unified_mcp.models import (
    AIToolConfig,
    AIToolCreateRequest,
    AIToolUpdateRequest,
    LocalSoftwareConfig,
    LocalSoftwareCreateRequest,
    LocalSoftwareUpdateRequest,
    ServerCreateRequest,
    ServerStateResponse,
    ServerUpdateRequest,
)
from unified_mcp.unified_server import current_client_id

STATIC_DIR = Path(__file__).parent / "static"


class ToggleRequest(BaseModel):
    enabled: bool


class BulkImportRequest(BaseModel):
    servers: list[ServerCreateRequest]


class BulkSoftwareImportRequest(BaseModel):
    software: list[LocalSoftwareCreateRequest]


class BulkAIToolImportRequest(BaseModel):
    ai_tools: list[AIToolCreateRequest]


class SyncAIToolRequest(BaseModel):
    mode: Literal["unified", "direct"] = "unified"
    base_url: str | None = None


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
        software = manager.list_software()
        ai_tools = manager.list_ai_tools()
        connected = sum(1 for s in states if s.status == "connected")
        total_tools = len(manager.get_all_tools())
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
                "total_ai_tools": len(ai_tools),
                "total_servers": len(states),
                "connected_servers": connected,
                "total_software": len(software),
                "enabled_software": sum(1 for a in software if a.enabled),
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
            state = await manager.create_server(payload)
            if manager.store.get_software(state.config.id) is not None:
                manager.delete_software(state.config.id)
            return state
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

    @app.get("/api/detect", response_model=AutoDetectResponse)
    async def auto_detect() -> AutoDetectResponse:
        existing_ids = {s.id for s in manager.store.list_servers()}
        existing_software_ids = {a.id for a in manager.store.list_software()}
        return run_auto_detect(
            existing_ids=existing_ids,
            existing_software_ids=existing_software_ids,
        )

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

    # ------------------------------------------------------------------
    # Managed Local Computer Software API
    # ------------------------------------------------------------------

    @app.get("/api/software", response_model=list[LocalSoftwareConfig])
    async def list_software() -> list[LocalSoftwareConfig]:
        return manager.list_software()

    @app.post("/api/software", response_model=LocalSoftwareConfig, status_code=201)
    async def create_software(payload: LocalSoftwareCreateRequest) -> LocalSoftwareConfig:
        try:
            return manager.create_software(payload)
        except (ValueError, ValidationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/software/{app_id}", response_model=LocalSoftwareConfig)
    async def update_software(
        app_id: str, payload: LocalSoftwareUpdateRequest
    ) -> LocalSoftwareConfig:
        try:
            return manager.update_software(app_id, payload)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, ValidationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/software/{app_id}", status_code=204)
    async def delete_software(app_id: str) -> Response:
        try:
            manager.delete_software(app_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(status_code=204)

    @app.post("/api/software/{app_id}/toggle", response_model=LocalSoftwareConfig)
    async def toggle_software(app_id: str, payload: ToggleRequest) -> LocalSoftwareConfig:
        try:
            return manager.set_software_enabled(app_id, payload.enabled)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/software/{app_id}/launch")
    async def launch_software(app_id: str) -> dict[str, Any]:
        try:
            return manager.launch_software(app_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # AI Coding Tools API
    # ------------------------------------------------------------------

    @app.get("/api/ai-tools", response_model=list[AIToolConfig])
    async def list_ai_tools() -> list[AIToolConfig]:
        return manager.list_ai_tools()

    @app.get("/api/ai-tools/detect", response_model=list[DetectedAITool])
    async def detect_ai_tools() -> list[DetectedAITool]:
        existing_ids = {t.id for t in manager.list_ai_tools()}
        return detect_installed_ai_tools(existing_tool_ids=existing_ids)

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
        added: list[dict[str, Any]] = []
        for item in detected:
            if not item.already_added:
                cfg = manager.create_ai_tool(item.to_create_request())
                added.append(cfg.model_dump(mode="json"))
        return {"added": added, "detected": [d.model_dump(mode="json") for d in detected]}

    @app.post("/api/ai-tools", response_model=AIToolConfig, status_code=201)
    async def create_ai_tool(payload: AIToolCreateRequest) -> AIToolConfig:
        try:
            return manager.create_ai_tool(payload)
        except (ValueError, ValidationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/ai-tools/{tool_id}", response_model=AIToolConfig)
    async def update_ai_tool(tool_id: str, payload: AIToolUpdateRequest) -> AIToolConfig:
        try:
            return manager.update_ai_tool(tool_id, payload)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, ValidationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/ai-tools/{tool_id}", status_code=204)
    async def delete_ai_tool(tool_id: str) -> Response:
        try:
            manager.delete_ai_tool(tool_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(status_code=204)

    @app.get("/api/ai-tools/{tool_id}/snippet")
    async def get_ai_tool_snippet(
        tool_id: str,
        request: Request,
        mode: Literal["unified", "direct"] = "unified",
    ) -> dict[str, Any]:
        try:
            tool = manager.get_ai_tool(tool_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        base_url = str(request.base_url).rstrip("/")
        snippet = build_ai_tool_config_snippet(
            tool,
            manager.store.list_servers(),
            manager.store.list_software(),
            base_url=base_url,
            mode=mode,
        )
        return {
            "tool_id": tool.id,
            "config_path": tool.config_path,
            "mode": mode,
            "snippet": snippet,
        }

    @app.post("/api/ai-tools/{tool_id}/sync")
    async def sync_ai_tool(
        tool_id: str,
        request: Request,
        payload: SyncAIToolRequest | None = None,
    ) -> dict[str, Any]:
        try:
            tool = manager.get_ai_tool(tool_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        req_body = payload or SyncAIToolRequest()
        base_url = (req_body.base_url or str(request.base_url)).rstrip("/")
        try:
            return sync_ai_tool_config(
                tool,
                manager.store.list_servers(),
                manager.store.list_software(),
                base_url=base_url,
                mode=req_body.mode,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/ai-tools/{tool_id}/config-file")
    async def get_ai_tool_config_file(tool_id: str) -> dict[str, Any]:
        try:
            tool = manager.get_ai_tool(tool_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            return read_ai_tool_config_file(tool)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/ai-tools/{tool_id}/launch")
    async def launch_ai_tool(tool_id: str) -> dict[str, Any]:
        try:
            return manager.launch_ai_tool(tool_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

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
                client_id = path_params.get("client_id")
                if not client_id:
                    client_id = Request(scope).query_params.get("client")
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
