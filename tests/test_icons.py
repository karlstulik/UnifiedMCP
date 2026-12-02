from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest
from PIL import Image

from unified_mcp.config_store import ConfigStore
from unified_mcp.icons import extract_icon_png, resolve_icon_executable
from unified_mcp.manager import MCPServerManager
from unified_mcp.unified_server import create_unified_mcp_server
from unified_mcp.web import create_web_app


def test_resolve_icon_executable_prefers_gui_sibling(tmp_path: Path) -> None:
    cli_exe = tmp_path / "cadcraft-cli.exe"
    gui_exe = tmp_path / "CADCraft.exe"
    cli_exe.write_bytes(b"")
    gui_exe.write_bytes(b"")

    resolved = resolve_icon_executable(command=str(cli_exe), name="CADCraft")
    assert resolved is not None
    assert resolved.name.lower() == "cadcraft.exe"


def test_extract_icon_png_from_image_and_exe(tmp_path: Path) -> None:
    src_img = tmp_path / "sample.png"
    Image.new("RGBA", (32, 32), (79, 140, 255, 255)).save(src_img, format="PNG")

    resolved = resolve_icon_executable(executable=str(src_img))
    assert resolved == src_img
    png = extract_icon_png(resolved, size=48)
    assert png is not None
    assert png.startswith(b"\x89PNG\r\n\x1a\n")

    if sys.platform == "win32":
        exe_resolved = resolve_icon_executable(executable=sys.executable)
        assert exe_resolved is not None
        exe_png = extract_icon_png(exe_resolved, size=48)
        assert exe_png is not None
        assert exe_png.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_api_icon_endpoint_and_ui_markup(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path / "servers.json")
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(manager, mcp_server, mount_mcp=False, manage_lifecycle=False)

    sample_ico = tmp_path / "app.ico"
    Image.new("RGBA", (32, 32), (124, 58, 237, 255)).save(sample_ico, format="ICO")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        ok_resp = await client.get("/api/icon", params={"path": str(sample_ico), "size": 48})
        assert ok_resp.status_code == 200
        assert ok_resp.headers["content-type"] == "image/png"
        assert ok_resp.content.startswith(b"\x89PNG\r\n\x1a\n")

        miss_resp = await client.get("/api/icon", params={"path": str(tmp_path / "missing.exe")})
        assert miss_resp.status_code == 404

        ui_resp = await client.get("/")
        assert ui_resp.status_code == 200
        assert "renderItemIcon" in ui_resp.text
        assert "AGENT_BRAND_SVGS" in ui_resp.text
        assert "SOFTWARE_BRAND_SVGS" in ui_resp.text
