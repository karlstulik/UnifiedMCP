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
from unified_mcp.detector import (
    detect_existing_mcp_configs,
    detect_installed_software,
    run_auto_detect,
    scan_computer_software,
)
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


def test_detect_existing_mcp_configs_and_software(tmp_path: Path) -> None:
    fake_claude = tmp_path / "claude_desktop_config.json"
    fake_claude.write_text(
        """
        {
          "mcpServers": {
            "My Weather": {
              "command": "python",
              "args": ["weather.py"],
              "env": {"UNITS": "metric"}
            },
            "Remote API": {
              "url": "https://example.com/mcp",
              "headers": {"Authorization": "Bearer test"}
            },
            "unified": {
              "command": "unified-mcp"
            }
          }
        }
        """,
        encoding="utf-8",
    )

    found = detect_existing_mcp_configs(
        existing_ids={"my-weather"},
        config_locations=[("Claude Desktop", fake_claude)],
    )
    assert len(found) == 2  # 'unified' self-entry is skipped
    by_id = {item.id: item for item in found}
    assert by_id["my-weather"].already_added is True
    assert by_id["my-weather"].transport == TransportType.STDIO
    assert by_id["my-weather"].env == {"UNITS": "metric"}
    assert by_id["remote-api"].already_added is False
    assert by_id["remote-api"].transport == TransportType.STREAMABLE_HTTP
    assert by_id["remote-api"].url == "https://example.com/mcp"

    software = detect_installed_software(existing_ids={"filesystem"})
    assert any(s.id == "filesystem" and s.already_added for s in software)

    full = run_auto_detect()
    assert len(full.runtimes) >= 4
    assert len(full.software_suggestions) >= 1


@pytest.mark.asyncio
async def test_detect_api_and_bulk_import(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path / "servers.json")
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(manager, mcp_server, mount_mcp=False, manage_lifecycle=True)

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    serve_task = asyncio.create_task(server.serve())

    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            for _ in range(50):
                try:
                    r = await client.get("/api/info")
                    if r.status_code == 200:
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(0.1)

            detect_resp = await client.get("/api/detect")
            assert detect_resp.status_code == 200
            data = detect_resp.json()
            assert "runtimes" in data
            assert "existing_configs" in data
            assert "software_suggestions" in data

            import_resp = await client.post(
                "/api/detect/import",
                json={
                    "servers": [
                        {
                            "id": "detected-dummy",
                            "name": "Detected Dummy",
                            "transport": "stdio",
                            "command": sys.executable,
                            "args": [DUMMY_SERVER],
                            "enabled": True,
                        }
                    ]
                },
            )
            assert import_resp.status_code == 200
            imp_data = import_resp.json()
            assert len(imp_data["added"]) == 1
            assert imp_data["errors"] == []
            assert imp_data["added"][0]["status"] == "connected"

            # Computer software auto-detection + bulk import + MCP tool exposure
            computer_apps = data["computer_apps"]
            assert isinstance(computer_apps, list)
            assert len(computer_apps) > 0

            sw_import = await client.post(
                "/api/detect/import-software",
                json={
                    "software": [
                        {
                            "id": "python-app",
                            "name": "Python Interpreter",
                            "executable": sys.executable,
                            "publisher": "PSF",
                            "version": "3.15",
                            "enabled": True,
                        }
                    ]
                },
            )
            assert sw_import.status_code == 200
            assert len(sw_import.json()["added"]) == 1

            # Verify MCP tools are exposed for added computer software
            tools_resp = await client.get("/api/tools")
            assert tools_resp.status_code == 200
            tool_names = {t["name"] for t in tools_resp.json()["tools"]}
            assert "software__list" in tool_names
            assert "software__launch_python-app" in tool_names
            assert "software__status_python-app" in tool_names

            # Call software__list and software__status_python-app through manager
            list_res = await manager.call_tool("software__list", {})
            assert not list_res.is_error
            assert "Python Interpreter" in list_res.content[0].text  # type: ignore[union-attr]

            status_res = await manager.call_tool("software__status_python-app", {})
            assert not status_res.is_error
            assert "running" in status_res.content[0].text  # type: ignore[union-attr]

            # Toggle off removes software tools; delete cleans up
            tog = await client.post("/api/software/python-app/toggle", json={"enabled": False})
            assert tog.status_code == 200
            assert tog.json()["enabled"] is False
            assert "software__launch_python-app" not in {t.name for t in manager.get_all_tools()}

            rm = await client.delete("/api/software/python-app")
            assert rm.status_code == 204
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10.0)


def test_scan_computer_software_returns_installed_apps() -> None:
    apps = scan_computer_software()
    assert len(apps) > 0
    assert all(a.id and a.name and a.executable for a in apps)
    # Native MCP apps should sort before non-native apps
    first_non_native = next((i for i, a in enumerate(apps) if not a.has_native_mcp), len(apps))
    assert all(not a.has_native_mcp for a in apps[first_non_native:])


@pytest.mark.asyncio
async def test_cli_and_blender_software_tools(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path / "servers.json")
    manager = MCPServerManager(store)
    manager.create_software(
        # Simulate a CLI-capable app using the Python interpreter
        __import__("unified_mcp.models", fromlist=["LocalSoftwareCreateRequest"]).LocalSoftwareCreateRequest(
            id="py-cli",
            name="Python CLI",
            executable=sys.executable,
            cli_executable=sys.executable,
            enabled=True,
        )
    )
    tool_names = {t.name for t in manager.get_all_tools()}
    assert "software__cli_py-cli" in tool_names

    res = await manager.call_tool("software__cli_py-cli", {"args": ["-c", "print(6 * 7)"]})
    assert not res.is_error
    assert "42" in res.content[0].text  # type: ignore[union-attr]


def test_ai_tool_config_sync_and_detection(tmp_path: Path) -> None:
    import json
    from unified_mcp.ai_tools import detect_installed_ai_tools, sync_ai_tool_config
    from unified_mcp.models import AIToolConfig, LocalSoftwareConfig

    # Detection runs cleanly without errors
    detected = detect_installed_ai_tools()
    assert isinstance(detected, list)

    target_cfg = tmp_path / "cursor_mcp.json"
    target_cfg.write_text(
        json.dumps(
            {
                "unrelatedKey": True,
                "mcpServers": {
                    "keep-me": {"command": "echo"},
                    "srv-a": {"command": "python", "args": ["a.py"]},
                    "unified-software": {"url": "http://127.0.0.1:8000/clients/grok-build/mcp", "type": "http"},
                },
            }
        ),
        encoding="utf-8",
    )

    tool = AIToolConfig(
        id="grok-build",
        name="Grok Build",
        kind="ide",
        config_path=str(target_cfg),
        config_format="mcpServers",
        access_mode="selected",
        allowed_servers=["srv-a"],
        allowed_software=["app-1"],
    )
    servers = [
        ServerConfig(id="srv-a", name="Server A", transport=TransportType.STDIO, command="python", args=["a.py"]),
        ServerConfig(id="srv-b", name="Server B", transport=TransportType.STDIO, command="python", args=["b.py"]),
    ]
    software = [
        LocalSoftwareConfig(id="app-1", name="App One", executable="app1.exe"),
    ]

    # Unified HTTP sync writes unified-mcp, preserves unrelated keys, and prunes legacy direct entries
    res_http = sync_ai_tool_config(tool, servers, software, base_url="http://127.0.0.1:8000", transport="http")
    assert res_http["written"] is True
    assert res_http["transport"] == "http"
    data = json.loads(target_cfg.read_text(encoding="utf-8"))
    assert data["unrelatedKey"] is True
    assert data["mcpServers"]["keep-me"] == {"command": "echo"}
    assert "srv-a" not in data["mcpServers"]
    assert "unified-software" not in data["mcpServers"]
    assert data["mcpServers"]["unified-mcp"]["url"] == "http://127.0.0.1:8000/clients/grok-build/mcp"

    # Unified stdio sync writes an on-demand stdio entry scoped to the tool
    res_stdio = sync_ai_tool_config(tool, servers, software, base_url="http://127.0.0.1:8000", transport="stdio")
    assert res_stdio["written"] is True
    assert res_stdio["transport"] == "stdio"
    data2 = json.loads(target_cfg.read_text(encoding="utf-8"))
    assert data2["mcpServers"]["keep-me"] == {"command": "echo"}
    stdio_entry = data2["mcpServers"]["unified-mcp"]
    assert "command" in stdio_entry
    assert "--transport" in stdio_entry["args"]
    assert "stdio" in stdio_entry["args"]
    assert "--no-ui" in stdio_entry["args"]
    assert "--client-id" in stdio_entry["args"]
    assert "grok-build" in stdio_entry["args"]

    from unified_mcp.cli import parse_args

    parsed = parse_args(["--transport", "stdio", "--no-ui", "--client-id", "grok-build"])
    assert parsed.transport == "stdio"
    assert parsed.no_ui is True
    assert parsed.client_id == "grok-build"


@pytest.mark.asyncio
async def test_per_ai_tool_mcp_filtering_end_to_end(tmp_path: Path) -> None:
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
        async with httpx.AsyncClient(base_url=base_url) as client:
            for _ in range(50):
                try:
                    r = await client.get("/api/info")
                    if r.status_code == 200:
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(0.1)

            # Create two servers and one local software
            r1 = await client.post("/api/servers", json={
                "id": "alpha", "name": "Alpha", "transport": "stdio",
                "command": sys.executable, "args": [DUMMY_SERVER], "enabled": True,
            })
            assert r1.status_code == 201

            r2 = await client.post("/api/servers", json={
                "id": "beta", "name": "Beta", "transport": "stdio",
                "command": sys.executable, "args": [DUMMY_SERVER], "enabled": True,
            })
            assert r2.status_code == 201

            r_sw = await client.post("/api/software", json={
                "id": "my-app", "name": "My App", "executable": sys.executable, "enabled": True,
            })
            assert r_sw.status_code == 201

            # Create an AI coding tool in flat (Direct Tools) mode that only allows 'alpha'
            r_ai = await client.post("/api/ai-tools", json={
                "id": "claude-code",
                "name": "Claude Code",
                "kind": "cli",
                "access_mode": "selected",
                "tool_exposure": "flat",
                "allowed_servers": ["alpha"],
                "allowed_software": [],
            })
            assert r_ai.status_code == 201

        # Connect via Streamable HTTP to /clients/claude-code/mcp
        async with streamable_http_client(f"{base_url}/clients/claude-code/mcp") as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools_res = await session.list_tools()
                names = {t.name for t in tools_res.tools}
                assert "alpha__add" in names
                assert "beta__add" not in names
                assert "software__launch_my-app" not in names
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10.0)


@pytest.mark.asyncio
async def test_ai_tool_config_file_and_launch_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ConfigStore(tmp_path / "servers.json")
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(manager, mcp_server, mount_mcp=False, manage_lifecycle=False)

    cfg_file = tmp_path / "mcp_config.json"
    cfg_file.write_text('{"mcpServers": {"demo": {"command": "python"}}}', encoding="utf-8")

    missing_cfg = tmp_path / "mcp.json"

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    serve_task = asyncio.create_task(server.serve())

    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            for _ in range(50):
                try:
                    r = await client.get("/api/info")
                    if r.status_code == 200:
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(0.1)

            r_with_cfg = await client.post("/api/ai-tools", json={
                "id": "antigravity",
                "name": "Antigravity",
                "kind": "ide",
                "executable": "C:\\Apps\\Antigravity.exe",
                "config_path": str(cfg_file),
            })
            assert r_with_cfg.status_code == 201

            r_missing_cfg = await client.post("/api/ai-tools", json={
                "id": "cursor",
                "name": "Cursor",
                "kind": "ide",
                "config_path": str(missing_cfg),
            })
            assert r_missing_cfg.status_code == 201

            r_no_cfg = await client.post("/api/ai-tools", json={
                "id": "plain-tool",
                "name": "Plain Tool",
                "kind": "ide",
            })
            assert r_no_cfg.status_code == 201

            # Existing config file
            res_cfg = await client.get("/api/ai-tools/antigravity/config-file")
            assert res_cfg.status_code == 200
            body = res_cfg.json()
            assert body["exists"] is True
            assert body["filename"] == "mcp_config.json"
            assert '"demo"' in body["content"]

            # Missing config file on disk
            res_missing = await client.get("/api/ai-tools/cursor/config-file")
            assert res_missing.status_code == 200
            assert res_missing.json()["exists"] is False
            assert res_missing.json()["filename"] == "mcp.json"

            # No config_path configured -> 400
            res_none = await client.get("/api/ai-tools/plain-tool/config-file")
            assert res_none.status_code == 400

            # Launch AI tool (mock _launch_detached so no GUI process is spawned)
            monkeypatch.setattr(
                manager,
                "_launch_detached",
                lambda exe, args=None, **kw: (43210, [exe]),
            )
            res_launch = await client.post("/api/ai-tools/antigravity/launch")
            assert res_launch.status_code == 200
            assert res_launch.json()["pid"] == 43210
            assert res_launch.json()["name"] == "Antigravity"

            # Launch without executable -> 400
            res_no_exe = await client.post("/api/ai-tools/plain-tool/launch")
            assert res_no_exe.status_code == 400

            # Launch detected software directly
            res_detect_launch = await client.post(
                "/api/detect/launch-software",
                json={"executable": "C:\\Apps\\Blender.exe", "name": "Blender"},
            )
            assert res_detect_launch.status_code == 200
            assert res_detect_launch.json()["pid"] == 43210
            assert res_detect_launch.json()["name"] == "Blender"

            # Launch connected stdio server program
            r_srv = await client.post("/api/servers", json={
                "id": "demo-app",
                "name": "Demo App",
                "transport": "stdio",
                "command": sys.executable,
                "args": [DUMMY_SERVER],
                "enabled": False,
            })
            assert r_srv.status_code == 201
            res_srv_launch = await client.post("/api/servers/demo-app/launch")
            assert res_srv_launch.status_code == 200
            assert res_srv_launch.json()["pid"] == 43210
            assert res_srv_launch.json()["name"] == "Demo App"
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10.0)


@pytest.mark.asyncio
async def test_streamable_http_advertises_list_changed(tmp_path: Path) -> None:
    import json

    store = ConfigStore(tmp_path / "servers.json")
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(manager, mcp_server, mount_mcp=True)

    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())

    base_url = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
            for _ in range(50):
                try:
                    r = await client.get("/api/health")
                    if r.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.05)

            resp = await client.post(
                "/clients/antigravity/mcp",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "test-client", "version": "1.0"},
                    },
                },
            )
            assert resp.status_code == 200
            payload = next(
                json.loads(line[6:])
                for line in resp.text.splitlines()
                if line.startswith("data: ")
            )
            caps = payload["result"]["capabilities"]
            assert caps["tools"]["listChanged"] is True
            assert caps["resources"]["listChanged"] is True
            assert caps["prompts"]["listChanged"] is True
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10.0)


@pytest.mark.asyncio
async def test_launch_server_prefers_sibling_gui_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "AniCraft"
    app_dir.mkdir()
    cli_exe = app_dir / "anicraft-cli.exe"
    gui_exe = app_dir / "anicraft.exe"
    cli_exe.write_bytes(b"cli")
    gui_exe.write_bytes(b"gui")

    store = ConfigStore(tmp_path / "servers.json")
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(manager, mcp_server, mount_mcp=False, manage_lifecycle=False)

    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())

    captured: list[tuple[str, list[str] | None, str | None]] = []

    def fake_launch(executable: str, args: list[str] | None = None, **kw: object) -> tuple[int, list[str]]:
        captured.append((executable, args, kw.get("cwd") if isinstance(kw.get("cwd"), str) else None))
        return 54321, [executable, *(args or [])]

    monkeypatch.setattr(manager, "_launch_detached", fake_launch)

    base_url = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
            for _ in range(50):
                try:
                    r = await client.get("/api/health")
                    if r.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.05)

            r_srv = await client.post(
                "/api/servers",
                json={
                    "id": "anicraft",
                    "name": "AniCraft",
                    "transport": "stdio",
                    "command": str(cli_exe),
                    "args": ["mcp", "--automation-read-root", str(tmp_path)],
                    "enabled": False,
                },
            )
            assert r_srv.status_code == 201

            res_launch = await client.post("/api/servers/anicraft/launch")
            assert res_launch.status_code == 200
            assert res_launch.json()["pid"] == 54321
            assert captured == [(str(gui_exe), [], str(app_dir))]
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10.0)


@pytest.mark.asyncio
async def test_ai_tools_start_empty_and_add_by_search(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path / "servers.json")
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(manager, mcp_server, mount_mcp=False, manage_lifecycle=False)

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    serve_task = asyncio.create_task(server.serve())

    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            for _ in range(50):
                try:
                    r = await client.get("/api/info")
                    if r.status_code == 200:
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)

            # Starts empty on first use
            res_list = await client.get("/api/ai-tools")
            assert res_list.status_code == 200
            assert res_list.json() == []

            # Search all known AI agents via query
            res_search = await client.get("/api/ai-tools/detect", params={"include_all": "true", "q": "cursor"})
            assert res_search.status_code == 200
            matches = res_search.json()
            assert any(item["id"] == "cursor" and item["already_added"] is False for item in matches)

            # Add Cursor from search result
            cursor_item = next(item for item in matches if item["id"] == "cursor")
            res_add = await client.post("/api/ai-tools", json={
                "id": cursor_item["id"],
                "name": cursor_item["name"],
                "kind": cursor_item["kind"],
                "executable": cursor_item["executable"],
                "config_path": cursor_item["config_path"],
                "config_format": cursor_item["config_format"],
                "installed": cursor_item["installed"],
                "description": cursor_item["description"],
                "enabled": True,
                "access_mode": "selected",
            })
            assert res_add.status_code == 201

            # Verify it now appears in list and is marked already_added in search
            res_list_after = await client.get("/api/ai-tools")
            assert [item["id"] for item in res_list_after.json()] == ["cursor"]

            res_search_after = await client.get("/api/ai-tools/detect", params={"include_all": "true", "q": "cursor"})
            assert any(item["id"] == "cursor" and item["already_added"] is True for item in res_search_after.json())

            # Verify UI does not auto-register on load and includes the agent search input
            res_html = await client.get("/")
            assert res_html.status_code == 200
            assert "didInitialAutoScan" not in res_html.text
            assert 'id="agentDetectSearch"' in res_html.text
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10.0)


@pytest.mark.asyncio
async def test_router_mode_meta_tools_and_filtering_end_to_end(tmp_path: Path) -> None:
    import json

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
        async with httpx.AsyncClient(base_url=base_url) as client:
            for _ in range(50):
                try:
                    r = await client.get("/api/info")
                    if r.status_code == 200:
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(0.1)

            r1 = await client.post("/api/servers", json={
                "id": "alpha", "name": "Alpha", "transport": "stdio",
                "command": sys.executable, "args": [DUMMY_SERVER], "enabled": True,
            })
            assert r1.status_code == 201

            r2 = await client.post("/api/servers", json={
                "id": "beta", "name": "Beta", "transport": "stdio",
                "command": sys.executable, "args": [DUMMY_SERVER], "enabled": True,
            })
            assert r2.status_code == 201

            r_ai = await client.post("/api/ai-tools", json={
                "id": "antigravity",
                "name": "Antigravity",
                "kind": "ide",
                "access_mode": "selected",
                "tool_exposure": "router",
                "allowed_servers": ["alpha"],
                "allowed_software": [],
            })
            assert r_ai.status_code == 201
            assert r_ai.json()["tool_exposure"] == "router"

        async with streamable_http_client(f"{base_url}/clients/antigravity/mcp") as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                # tools/list should return only the 6 static meta-tools
                tools_res = await session.list_tools()
                names = {t.name for t in tools_res.tools}
                assert names == {
                    "unified__list_servers",
                    "unified__describe_server",
                    "unified__find_tools",
                    "unified__describe_tool",
                    "unified__call_tool",
                    "unified__call_tools",
                }
                desc_server_tool = next(
                    t for t in tools_res.tools if t.name == "unified__describe_server"
                )
                assert "alpha" in (desc_server_tool.description or "")
                assert "beta" not in (desc_server_tool.description or "")

                # unified__describe_server omits schemas by default
                ds_default_res = await session.call_tool(
                    "unified__describe_server", {"server_id": "alpha"}
                )
                assert not ds_default_res.is_error
                ds_default_text = ds_default_res.content[0].text  # type: ignore[union-attr]
                assert "\n  " not in ds_default_text  # compact JSON
                ds_default_data = json.loads(ds_default_text)
                assert ds_default_data["server_id"] == "alpha"
                assert ds_default_data["tool_count"] == 2
                assert all("input_schema" not in t for t in ds_default_data["tools"])

                # unified__describe_server returns schemas when include_schemas=True
                ds_res = await session.call_tool(
                    "unified__describe_server",
                    {"server_id": "alpha", "include_schemas": True},
                )
                assert not ds_res.is_error
                ds_data = json.loads(ds_res.content[0].text)  # type: ignore[union-attr]
                assert ds_data["server_id"] == "alpha"
                assert ds_data["tool_count"] == 2
                assert any(
                    t["unified_name"] == "alpha__add" and "a" in t["input_schema"]["properties"]
                    for t in ds_data["tools"]
                )

                # unified__describe_server rejects disallowed beta
                ds_blocked = await session.call_tool(
                    "unified__describe_server", {"server_id": "beta"}
                )
                assert ds_blocked.is_error

                # unified__list_servers only shows allowed 'alpha'
                srv_res = await session.call_tool("unified__list_servers", {})
                assert not srv_res.is_error
                srv_data = json.loads(srv_res.content[0].text)  # type: ignore[union-attr]
                assert [s["id"] for s in srv_data["servers"]] == ["alpha"]
                assert srv_data["servers"][0]["tool_count"] == 2

                # unified__find_tools finds alpha__add but not beta__add
                find_res = await session.call_tool("unified__find_tools", {"query": "add"})
                assert not find_res.is_error
                find_data = json.loads(find_res.content[0].text)  # type: ignore[union-attr]
                assert find_data["total"] == 1
                assert find_data["tools"][0]["unified_name"] == "alpha__add"

                # unified__describe_tool returns input_schema for alpha__add
                desc_res = await session.call_tool(
                    "unified__describe_tool",
                    {"server_id": "alpha", "tool_name": "add"},
                )
                assert not desc_res.is_error
                desc_data = json.loads(desc_res.content[0].text)  # type: ignore[union-attr]
                assert desc_data["unified_name"] == "alpha__add"
                assert "a" in desc_data["input_schema"]["properties"]

                # unified__call_tool executes alpha__add
                call_res = await session.call_tool(
                    "unified__call_tool",
                    {"server_id": "alpha", "tool_name": "add", "arguments": {"a": 9, "b": 4}},
                )
                assert not call_res.is_error
                assert call_res.content[0].text == "13"  # type: ignore[union-attr]

                # Calling disallowed beta__add fails cleanly
                blocked_res = await session.call_tool(
                    "unified__call_tool",
                    {"tool_name": "beta__add", "arguments": {"a": 1, "b": 2}},
                )
                assert blocked_res.is_error

                # Recursive meta-tool call is rejected
                rec_res = await session.call_tool(
                    "unified__call_tool",
                    {"tool_name": "unified__list_servers", "arguments": {}},
                )
                assert rec_res.is_error
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10.0)


@pytest.mark.asyncio
async def test_hybrid_direct_expose_in_router_mode(tmp_path: Path) -> None:
    import json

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
        async with httpx.AsyncClient(base_url=base_url) as client:
            for _ in range(50):
                try:
                    r = await client.get("/api/info")
                    if r.status_code == 200:
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(0.1)

            r1 = await client.post("/api/servers", json={
                "id": "alpha", "name": "Alpha", "transport": "stdio",
                "command": sys.executable, "args": [DUMMY_SERVER],
                "enabled": True, "expose_directly": True,
            })
            assert r1.status_code == 201
            assert r1.json()["config"]["expose_directly"] is True

            r2 = await client.post("/api/servers", json={
                "id": "beta", "name": "Beta", "transport": "stdio",
                "command": sys.executable, "args": [DUMMY_SERVER],
                "enabled": True, "expose_directly": False,
            })
            assert r2.status_code == 201

            r_ai = await client.post("/api/ai-tools", json={
                "id": "antigravity",
                "name": "Antigravity",
                "kind": "ide",
                "access_mode": "all",
                "tool_exposure": "router",
            })
            assert r_ai.status_code == 201

        async with streamable_http_client(f"{base_url}/clients/antigravity/mcp") as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                # Router meta-tools + alpha's direct tools, without beta's tools
                tools_res = await session.list_tools()
                names = {t.name for t in tools_res.tools}
                assert {
                    "unified__list_servers",
                    "unified__describe_server",
                    "unified__find_tools",
                    "unified__describe_tool",
                    "unified__call_tool",
                    "unified__call_tools",
                    "alpha__add",
                    "alpha__echo",
                }.issubset(names)
                assert "beta__add" not in names

                # Pinned alpha tool can be called directly with 0 discovery calls
                direct_res = await session.call_tool("alpha__add", {"a": 10, "b": 5})
                assert not direct_res.is_error
                assert direct_res.content[0].text == "15"  # type: ignore[union-attr]

                # Unpinned beta can be inspected in 1 call via unified__describe_server
                beta_desc = await session.call_tool(
                    "unified__describe_server", {"server_id": "beta"}
                )
                assert not beta_desc.is_error
                beta_data = json.loads(beta_desc.content[0].text)  # type: ignore[union-attr]
                assert beta_data["tool_count"] == 2
                assert any(t["unified_name"] == "beta__add" for t in beta_data["tools"])
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10.0)


@pytest.mark.asyncio
async def test_app_attach_detach_and_toggle_refreshes_cache_and_syncs_agent(tmp_path: Path) -> None:
    import json

    store = ConfigStore(tmp_path / "servers.json")
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(manager, mcp_server, mount_mcp=True, manage_lifecycle=True)

    agent_cfg_path = tmp_path / "antigravity_mcp_config.json"
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    serve_task = asyncio.create_task(server.serve())

    try:
        async with httpx.AsyncClient(base_url=base_url) as client:
            for _ in range(50):
                try:
                    r = await client.get("/api/info")
                    if r.status_code == 200:
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(0.1)

            r_srv = await client.post("/api/servers", json={
                "id": "alpha", "name": "Alpha", "transport": "stdio",
                "command": sys.executable, "args": [DUMMY_SERVER], "enabled": True,
            })
            assert r_srv.status_code == 201

            r_ai = await client.post("/api/ai-tools", json={
                "id": "antigravity",
                "name": "Antigravity",
                "kind": "ide",
                "config_path": str(agent_cfg_path),
                "config_format": "mcpServers",
                "access_mode": "selected",
                "tool_exposure": "router",
                "allowed_servers": [],
                "allowed_software": [],
            })
            assert r_ai.status_code == 201
            assert not agent_cfg_path.exists()

            # Attach 'alpha' to the AI agent -> auto-syncs agent config file
            r_attach = await client.put("/api/ai-tools/antigravity", json={
                "access_mode": "selected",
                "allowed_servers": ["alpha"],
            })
            assert r_attach.status_code == 200
            assert agent_cfg_path.exists()
            cfg_data = json.loads(agent_cfg_path.read_text(encoding="utf-8"))
            assert cfg_data["mcpServers"]["unified-mcp"]["url"].endswith("/clients/antigravity/mcp")

            # Verify router session sees 'alpha'
            async with streamable_http_client(f"{base_url}/clients/antigravity/mcp") as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    res1 = await session.call_tool("unified__list_servers", {})
                    data1 = json.loads(res1.content[0].text)  # type: ignore[union-attr]
                    assert [s["id"] for s in data1["servers"]] == ["alpha"]

                    # Disable 'alpha' -> cache refreshes & router immediately hides 'alpha'
                    r_disable = await client.post("/api/servers/alpha/toggle", json={"enabled": False})
                    assert r_disable.status_code == 200
                    res2 = await session.call_tool("unified__list_servers", {})
                    data2 = json.loads(res2.content[0].text)  # type: ignore[union-attr]
                    assert data2["servers"] == []

                    # Re-enable 'alpha' -> cache refreshes & router immediately sees 'alpha' again
                    r_enable = await client.post("/api/servers/alpha/toggle", json={"enabled": True})
                    assert r_enable.status_code == 200
                    res3 = await session.call_tool("unified__list_servers", {})
                    data3 = json.loads(res3.content[0].text)  # type: ignore[union-attr]
                    assert [s["id"] for s in data3["servers"]] == ["alpha"]

                    # Detach 'alpha' from the AI agent -> router hides 'alpha'
                    r_detach = await client.put("/api/ai-tools/antigravity", json={
                        "access_mode": "selected",
                        "allowed_servers": [],
                    })
                    assert r_detach.status_code == 200
                    res4 = await session.call_tool("unified__list_servers", {})
                    data4 = json.loads(res4.content[0].text)  # type: ignore[union-attr]
                    assert data4["servers"] == []
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10.0)


@pytest.mark.asyncio
async def test_discovery_cache_stores_once_and_updates_incrementally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unified_mcp.models import AutoDetectResponse, DetectedComputerApp, DetectedRuntime

    config_path = tmp_path / "servers.json"
    store = ConfigStore(config_path)
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(manager, mcp_server, mount_mcp=False, manage_lifecycle=False)

    calls: list[AutoDetectResponse | None] = []

    def fake_run_auto_detect(
        existing_ids: set[str] | None = None,
        existing_software_ids: set[str] | None = None,
        previous_result: AutoDetectResponse | None = None,
    ) -> AutoDetectResponse:
        calls.append(previous_result)
        sw_ids = existing_software_ids or set()
        apps = [
            DetectedComputerApp(
                id="demo-app",
                name="Demo App",
                executable=sys.executable,
                already_added="demo-app" in sw_ids,
            )
        ]
        if previous_result is not None:
            apps.append(
                DetectedComputerApp(
                    id="new-app",
                    name="New App",
                    executable=sys.executable,
                    already_added="new-app" in sw_ids,
                )
            )
        return AutoDetectResponse(
            runtimes=[DetectedRuntime(name="python", available=True, path=sys.executable)],
            computer_apps=apps,
            existing_configs=[],
            software_suggestions=[],
            cached=False,
            last_scanned_at="2026-12-02T00:00:00+00:00",
        )

    monkeypatch.setattr("unified_mcp.web.run_auto_detect", fake_run_auto_detect)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. First discovery runs once and persists to disk
        r1 = await client.get("/api/detect")
        assert r1.status_code == 200
        d1 = r1.json()
        assert len(calls) == 1
        assert calls[0] is None
        assert d1["cached"] is False
        assert [a["id"] for a in d1["computer_apps"]] == ["demo-app"]
        assert d1["computer_apps"][0]["already_added"] is False

        # Verify persisted on disk in ConfigStore
        reloaded_store = ConfigStore(config_path)
        cached_on_disk = reloaded_store.get_discovery_cache()
        assert cached_on_disk is not None
        assert [a.id for a in cached_on_disk.computer_apps] == ["demo-app"]

        # 2. Add demo-app as managed software, then call /api/detect again
        r_add = await client.post(
            "/api/software",
            json={"id": "demo-app", "name": "Demo App", "executable": sys.executable},
        )
        assert r_add.status_code == 201

        r2 = await client.get("/api/detect")
        assert r2.status_code == 200
        d2 = r2.json()
        assert len(calls) == 1  # Not rescanned from scratch!
        assert d2["cached"] is True
        assert d2["computer_apps"][0]["already_added"] is True

        # 3. Explicit refresh=true updates the stored list incrementally
        r3 = await client.get("/api/detect?refresh=true")
        assert r3.status_code == 200
        d3 = r3.json()
        assert len(calls) == 2
        assert calls[1] is not None
        assert [a.id for a in calls[1].computer_apps] == ["demo-app"]
        assert d3["cached"] is False
        assert [a["id"] for a in d3["computer_apps"]] == ["demo-app", "new-app"]
        assert d3["computer_apps"][0]["already_added"] is True
        assert d3["computer_apps"][1]["already_added"] is False

        # 4. Subsequent /api/detect returns the newly updated stored list
        r4 = await client.get("/api/detect")
        assert r4.status_code == 200
        d4 = r4.json()
        assert len(calls) == 2
        assert d4["cached"] is True
        assert [a["id"] for a in d4["computer_apps"]] == ["demo-app", "new-app"]


def test_format_exception_message_unwraps_exception_groups() -> None:
    from unified_mcp.manager import _format_exception_message

    inner = ExceptionGroup("unhandled errors in a TaskGroup", [RuntimeError("Connection closed")])
    outer = ExceptionGroup("unhandled errors in a TaskGroup", [inner])
    assert _format_exception_message(outer) == "Connection closed"

    multi = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [RuntimeError("First error"), ValueError("Second error"), RuntimeError("First error")],
    )
    assert _format_exception_message(multi) == "First error; Second error"


@pytest.mark.asyncio
async def test_stdio_client_uses_devnull_errlog_when_stderr_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager
    from unified_mcp.manager import _ManagedConnection

    captured_errlogs: list[object] = []

    @asynccontextmanager
    async def fake_stdio_client(params: Any, errlog: Any = None):
        captured_errlogs.append(errlog)
        raise RuntimeError("boom")
        yield  # pragma: no cover

    monkeypatch.setattr("unified_mcp.manager.stdio_client", fake_stdio_client)
    monkeypatch.setattr(sys, "stderr", None)

    cfg = ServerConfig(
        id="dummy",
        name="Dummy",
        transport=TransportType.STDIO,
        command="dummy-cmd",
    )
    conn = _ManagedConnection(cfg)
    await conn.start()

    assert conn.status == "error"
    assert conn.error == "boom"
    assert len(captured_errlogs) == 1
    assert captured_errlogs[0] is not None


@pytest.mark.asyncio
async def test_tight_router_instructions_prompt_hints_cap_and_truncation(tmp_path: Path) -> None:
    import json
    import mcp.types as types
    from unified_mcp.manager import (
        DESCRIBE_SERVER_SCHEMA_LIMIT,
        MAX_TOOL_RESULT_CHARS,
        UNIFIED_USAGE_PROMPT_NAME,
        _ManagedConnection,
        _truncate_call_result,
    )

    store = ConfigStore(tmp_path / "servers.json")
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)

    # 1. Server instructions steer agents toward router + native batch, no Python CAD
    instructions = mcp_server.instructions or ""
    assert "unified__list_servers" in instructions
    assert "unified__find_tools" in instructions
    assert "solidcraft__skill_reference" in instructions
    assert "solidcraft__batch" in instructions
    assert "Do NOT write Python" in instructions

    # 2. unified__usage prompt is exposed and retrievable
    prompts = manager.get_all_prompts()
    assert any(p.name == UNIFIED_USAGE_PROMPT_NAME for p in prompts)
    usage_prompt = await manager.get_prompt(UNIFIED_USAGE_PROMPT_NAME)
    usage_text = usage_prompt.messages[0].content.text  # type: ignore[union-attr]
    assert "unified__list_servers" in usage_text
    assert "solidcraft__batch" in usage_text

    # 3. SolidCraft usage_hint + schema-count cap + compact JSON
    solid_cfg = store.add_server(
        ServerConfig(
            id="solidcraft",
            name="SolidCraft",
            transport=TransportType.STDIO,
            command="dummy",
            enabled=True,
        )
    )
    solid_conn = _ManagedConnection(solid_cfg)
    solid_conn.status = "connected"
    solid_conn.tools = [
        types.Tool(
            name=f"tool_{i}",
            description=f"Tool {i}",
            input_schema={"type": "object", "properties": {"x": {"type": "integer"}}},
        )
        for i in range(DESCRIBE_SERVER_SCHEMA_LIMIT + 5)
    ]
    manager._connections["solidcraft"] = solid_conn

    list_res = await manager._call_router_meta_tool("unified__list_servers", {})
    list_text = list_res.content[0].text  # type: ignore[union-attr]
    assert "\n  " not in list_text
    list_data = json.loads(list_text)
    assert len(list_data["servers"]) == 1
    assert "solidcraft__skill_reference" in list_data["servers"][0]["usage_hint"]
    assert "solidcraft__batch" in list_data["servers"][0]["usage_hint"]

    # include_schemas=True is capped when tool count > DESCRIBE_SERVER_SCHEMA_LIMIT
    desc_res = await manager._call_router_meta_tool(
        "unified__describe_server",
        {"server_id": "solidcraft", "include_schemas": True},
    )
    desc_text = desc_res.content[0].text  # type: ignore[union-attr]
    assert "\n  " not in desc_text
    desc_data = json.loads(desc_text)
    assert desc_data["schemas_omitted"] is True
    assert "usage_hint" in desc_data
    assert all("input_schema" not in t for t in desc_data["tools"])

    # 4. unified__call_tools fans out calls and blocks recursive unified__* calls
    class _FakeSession:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"ok:{name}:{arguments.get('v')}")],
                is_error=False,
            )

    solid_conn.session = _FakeSession()  # type: ignore[assignment]
    batch_res = await manager._call_router_meta_tool(
        "unified__call_tools",
        {
            "calls": [
                {"server_id": "solidcraft", "tool_name": "tool_0", "arguments": {"v": 1}},
                {"tool_name": "unified__list_servers", "arguments": {}},
            ]
        },
    )
    assert batch_res.is_error is True
    batch_data = json.loads(batch_res.content[0].text)  # type: ignore[union-attr]
    assert batch_data["results"][0] == {
        "tool_name": "solidcraft__tool_0",
        "is_error": False,
        "text": "ok:tool_0:1",
    }
    assert batch_data["results"][1]["is_error"] is True
    assert "recursively" in batch_data["results"][1]["text"]

    # 5. Oversized downstream tool results are truncated
    huge = types.CallToolResult(
        content=[types.TextContent(type="text", text="A" * (MAX_TOOL_RESULT_CHARS + 250))],
        is_error=False,
    )
    truncated = _truncate_call_result(huge)
    out_text = truncated.content[0].text  # type: ignore[union-attr]
    assert len(out_text) < MAX_TOOL_RESULT_CHARS + 120
    assert "truncated 250 chars" in out_text


