from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path

import httpx
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from unified_mcp.config_store import ConfigStore
from unified_mcp.manager import MCPServerManager
from unified_mcp.models import ServerConfig, ServerCreateRequest, TransportType
from unified_mcp.unified_server import create_unified_mcp_server
from unified_mcp.web import create_web_app

DUMMY_SERVER = str(Path(__file__).parent / "dummy_mcp_server.py")


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_config_store_crud_and_persistence(tmp_path: Path) -> None:
    cfg_path = tmp_path / "servers.json"
    store = ConfigStore(cfg_path)
    assert store.list_servers() == []

    created = store.add_server(
        ServerConfig(
            id="demo",
            name="Demo Server",
            transport=TransportType.STDIO,
            command=sys.executable,
            args=[DUMMY_SERVER],
        )
    )
    assert created.id == "demo"
    assert cfg_path.exists()

    # Reload from disk
    reloaded = ConfigStore(cfg_path)
    assert len(reloaded.list_servers()) == 1
    assert reloaded.get_server("demo") is not None

    # Update
    updated_cfg = created.model_copy(update={"name": "Demo Renamed", "enabled": False})
    reloaded.update_server("demo", updated_cfg)
    assert reloaded.get_server("demo").name == "Demo Renamed"  # type: ignore[union-attr]
    assert reloaded.get_server("demo").enabled is False  # type: ignore[union-attr]

    # Delete
    reloaded.delete_server("demo")
    assert reloaded.list_servers() == []


@pytest.mark.asyncio
async def test_manager_lifecycle_and_routing(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path / "servers.json")
    manager = MCPServerManager(store)

    try:
        state = await manager.create_server(
            ServerCreateRequest(
                id="demo",
                name="Demo MCP",
                transport=TransportType.STDIO,
                command=sys.executable,
                args=[DUMMY_SERVER],
                enabled=True,
            )
        )
        assert state.status == "connected"
        assert {t.unified_name for t in state.tools} == {"demo__add", "demo__echo"}
        assert len(state.resources) == 1
        assert len(state.prompts) == 1

        # Call tool through unified manager
        res = await manager.call_tool("demo__add", {"a": 7, "b": 5})
        assert not res.is_error
        assert res.content[0].text == "12"  # type: ignore[union-attr]

        # Read resource
        r_res = await manager.read_resource("demo://greeting")
        assert "Hello from dummy MCP server!" in r_res.contents[0].text  # type: ignore[union-attr]

        # Get prompt
        p_res = await manager.get_prompt("demo__welcome", {"user": "Alice"})
        assert "Welcome, Alice!" in p_res.messages[0].content.text  # type: ignore[union-attr]

        # Disable server -> tools disappear
        disabled = await manager.set_enabled("demo", False)
        assert disabled.status == "disabled"
        assert manager.get_all_tools() == []

        # Re-enable server -> tools return
        enabled = await manager.set_enabled("demo", True)
        assert enabled.status == "connected"
        assert len(manager.get_all_tools()) == 2

        # Delete server
        await manager.delete_server("demo")
        assert manager.list_server_states() == []
    finally:
        await manager.stop_all()


@pytest.mark.asyncio
async def test_web_api_and_streamable_http_end_to_end(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path / "servers.json")
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(manager, mcp_server, mount_mcp=True, manage_lifecycle=True)

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    serve_task = asyncio.create_task(server.serve())

    try:
        # Wait until HTTP server is ready
        async with httpx.AsyncClient(base_url=base_url) as client:
            for _ in range(50):
                try:
                    r = await client.get("/api/info")
                    if r.status_code == 200:
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(0.1)

            # Web UI HTML is served
            ui_resp = await client.get("/")
            assert ui_resp.status_code == 200
            assert "Unified MCP Server" in ui_resp.text

            # Create downstream MCP server via REST API
            create_resp = await client.post(
                "/api/servers",
                json={
                    "id": "math",
                    "name": "Math Dummy",
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": [DUMMY_SERVER],
                    "enabled": True,
                },
            )
            assert create_resp.status_code == 201, create_resp.text
            created_data = create_resp.json()
            assert created_data["status"] == "connected"
            assert len(created_data["tools"]) == 2

            # Connect a real MCP Streamable HTTP client to /mcp
            async with streamable_http_client(f"{base_url}/mcp") as (read_s, write_s):
                async with ClientSession(read_s, write_s) as session:
                    await session.initialize()
                    tools_res = await session.list_tools()
                    tool_names = {t.name for t in tools_res.tools}
                    assert "math__add" in tool_names
                    assert "math__echo" in tool_names

                    call_res = await session.call_tool("math__add", {"a": 19, "b": 23})
                    assert not call_res.is_error
                    assert call_res.content[0].text == "42"  # type: ignore[union-attr]

            # Toggle off and delete via REST API
            toggle_resp = await client.post("/api/servers/math/toggle", json={"enabled": False})
            assert toggle_resp.status_code == 200
            assert toggle_resp.json()["status"] == "disabled"

            del_resp = await client.delete("/api/servers/math")
            assert del_resp.status_code == 204
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10.0)


@pytest.mark.asyncio
async def test_stdio_transport_end_to_end(tmp_path: Path) -> None:
    cfg_path = tmp_path / "servers.json"
    store = ConfigStore(cfg_path)
    store.add_server(
        ServerConfig(
            id="sub",
            name="Sub Dummy",
            transport=TransportType.STDIO,
            command=sys.executable,
            args=[DUMMY_SERVER],
            enabled=True,
        )
    )

    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "unified_mcp",
            "--transport",
            "stdio",
            "--no-ui",
            "--config",
            str(cfg_path),
        ],
    )
    async with stdio_client(params) as (read_s, write_s):
        async with ClientSession(read_s, write_s) as session:
            await session.initialize()
            tools_res = await session.list_tools()
            assert {t.name for t in tools_res.tools} == {"sub__add", "sub__echo"}
            res = await session.call_tool("sub__echo", {"text": "unified works"})
            assert not res.is_error
            assert res.content[0].text == "unified works"  # type: ignore[union-attr]
