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
    target_cfg.write_text(json.dumps({"unrelatedKey": True, "mcpServers": {"keep-me": {"command": "echo"}}}), encoding="utf-8")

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

    # Unified sync
    res_unified = sync_ai_tool_config(tool, servers, software, base_url="http://127.0.0.1:8000", mode="unified")
    assert res_unified["written"] is True
    data = json.loads(target_cfg.read_text(encoding="utf-8"))
    assert data["unrelatedKey"] is True
    assert data["mcpServers"]["keep-me"] == {"command": "echo"}
    assert data["mcpServers"]["unified-mcp"]["url"] == "http://127.0.0.1:8000/clients/grok-build/mcp"

    # Direct sync only includes allowed server srv-a (not srv-b) + unified-software
    res_direct = sync_ai_tool_config(tool, servers, software, base_url="http://127.0.0.1:8000", mode="direct")
    assert res_direct["written"] is True
    data2 = json.loads(target_cfg.read_text(encoding="utf-8"))
    assert "srv-a" in data2["mcpServers"]
    assert "srv-b" not in data2["mcpServers"]
    assert "unified-software" in data2["mcpServers"]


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

            # Create an AI coding tool that only allows 'alpha' and NOT 'beta' or 'my-app'
            r_ai = await client.post("/api/ai-tools", json={
                "id": "claude-code",
                "name": "Claude Code",
                "kind": "cli",
                "access_mode": "selected",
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
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10.0)
