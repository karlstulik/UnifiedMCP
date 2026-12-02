from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image

from unified_mcp.config_store import ConfigStore
from unified_mcp.icons import extract_icon_png, resolve_icon_executable
from unified_mcp.manager import MCPServerManager
from unified_mcp.unified_server import create_unified_mcp_server
from unified_mcp.web import STATIC_DIR, create_web_app


def test_resolve_icon_executable_prefers_gui_sibling(tmp_path: Path) -> None:
    cli_exe = tmp_path / "cadcraft-cli.exe"
    gui_exe = tmp_path / "CADCraft.exe"
    cli_exe.write_bytes(b"")
    gui_exe.write_bytes(b"")

    resolved = resolve_icon_executable(command=str(cli_exe), name="CADCraft")
    assert resolved is not None
    assert resolved.name.lower() == "cadcraft.exe"


def test_resolve_icon_executable_from_cmd_wrapper(tmp_path: Path) -> None:
    app_root = tmp_path / "cursor"
    bin_dir = app_root / "resources" / "app" / "bin"
    bin_dir.mkdir(parents=True)
    gui_exe = app_root / "Cursor.exe"
    gui_exe.write_bytes(b"")
    cmd_file = bin_dir / "cursor.CMD"
    cmd_file.write_text(
        '@echo off\n"%~dp0..\\..\\..\\Cursor.exe" "%~dp0..\\out\\cli.js" %*\n',
        encoding="utf-8",
    )

    resolved = resolve_icon_executable(executable=str(cmd_file), name="Cursor")
    assert resolved is not None
    assert resolved == gui_exe.resolve()


def test_resolve_icon_executable_skips_generic_runtime_in_cmd(tmp_path: Path) -> None:
    npm_dir = tmp_path / "npm"
    npm_dir.mkdir()
    (npm_dir / "node.exe").write_bytes(b"")
    shim = npm_dir / "claude.cmd"
    shim.write_text('"%dp0%\\node.exe" "%dp0%\\cli.js" %*\n', encoding="utf-8")

    assert resolve_icon_executable(executable=str(shim), name="Claude Code") is None


def test_resolve_icon_executable_cmd_ancestor_fallback(tmp_path: Path) -> None:
    app_root = tmp_path / "VS Code"
    bin_dir = app_root / "bin"
    bin_dir.mkdir(parents=True)
    code_exe = app_root / "Code.exe"
    code_exe.write_bytes(b"")
    cmd_file = bin_dir / "code.CMD"
    cmd_file.write_text("@echo off\nrem wrapper without literal exe\n", encoding="utf-8")

    resolved = resolve_icon_executable(executable=str(cmd_file), name="VS Code")
    assert resolved is not None
    assert resolved == code_exe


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


def test_api_icon_endpoint_and_ui_markup(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path / "servers.json")
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(manager, mcp_server, mount_mcp=False, manage_lifecycle=False)

    sample_png = tmp_path / "app.png"
    Image.new("RGBA", (32, 32), (124, 58, 237, 255)).save(sample_png, format="PNG")

    def _run_sync_coro(coro):
        try:
            coro.send(None)
        except StopIteration as exc:
            return exc.value
        raise AssertionError("Expected coroutine to complete without awaiting")

    icon_route = next(r for r in app.routes if getattr(r, "path", None) == "/api/icon")
    ok_resp = _run_sync_coro(icon_route.endpoint(path=str(sample_png), size=48))
    assert ok_resp.status_code == 200
    assert ok_resp.media_type == "image/png"
    assert ok_resp.body.startswith(b"\x89PNG\r\n\x1a\n")

    miss_resp = _run_sync_coro(icon_route.endpoint(path=str(tmp_path / "missing.exe")))
    assert miss_resp.status_code == 404

    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "renderItemIcon" in html
    assert "AGENT_BRAND_SVGS" in html
    assert "SOFTWARE_BRAND_SVGS" in html
