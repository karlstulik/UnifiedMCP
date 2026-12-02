from __future__ import annotations

import os
import time
from pathlib import Path
import pytest

from unified_mcp.config_store import ConfigStore
from unified_mcp.manager import MCPServerManager
from unified_mcp.models import LocalSoftwareConfig, ServerConfig, TransportType
from unified_mcp.recent_files import (
    RecentFilesTracker,
    extract_cli_roots,
    resolve_program_extensions,
    scan_files_for_extensions,
)
from unified_mcp.unified_server import create_unified_mcp_server
from unified_mcp.web import create_web_app


def test_resolve_program_extensions() -> None:
    assert resolve_program_extensions("solidcraft", "SolidCraft") == (".sc",)
    assert resolve_program_extensions("blender-5-3", "Blender 5.3") == (".blend",)
    assert resolve_program_extensions("custom-app", "My Tool", "C:\\Apps\\solidcraft-cli.exe") == (".sc",)
    assert resolve_program_extensions("unknown-tool", "Unknown") == ()


def test_extract_cli_roots(tmp_path: Path) -> None:
    write_root = tmp_path / "write_root"
    cwd_root = tmp_path / "cwd_root"
    write_root.mkdir()
    cwd_root.mkdir()

    roots = extract_cli_roots(
        ["mcp", "--automation-write-root", str(write_root)],
        cwd=str(cwd_root),
    )
    assert write_root in roots
    assert cwd_root in roots


def test_scan_files_newest_first_and_skips_ignored_dirs(tmp_path: Path) -> None:
    older = tmp_path / "older.sc"
    newer = tmp_path / "sub" / "newer.sc"
    ignored = tmp_path / "node_modules" / "ignored.sc"
    other = tmp_path / "readme.txt"

    older.write_text("old", encoding="utf-8")
    newer.parent.mkdir()
    newer.write_text("new", encoding="utf-8")
    ignored.parent.mkdir()
    ignored.write_text("skip", encoding="utf-8")
    other.write_text("txt", encoding="utf-8")

    now = time.time()
    os.utime(older, (now - 120, now - 120))
    os.utime(newer, (now - 10, now - 10))

    found = scan_files_for_extensions([tmp_path], (".sc",))
    names = [f.name for f in found]
    assert names == ["newer.sc", "older.sc"]
    assert all(f.extension == ".sc" for f in found)


def test_tracker_merges_recorded_and_scanned_files(tmp_path: Path) -> None:
    history_path = tmp_path / "created_files.json"
    docs = tmp_path / "docs"
    docs.mkdir()

    sc1 = docs / "first.sc"
    sc2 = docs / "second.sc"
    exported_stl = docs / "exported.stl"
    sc1.write_text("1", encoding="utf-8")
    sc2.write_text("2", encoding="utf-8")
    exported_stl.write_text("solid", encoding="utf-8")

    now = time.time()
    os.utime(sc1, (now - 300, now - 300))
    os.utime(sc2, (now - 60, now - 60))
    os.utime(exported_stl, (now - 10, now - 10))

    tracker = RecentFilesTracker(history_path, user_roots_provider=lambda: [])
    tracker.record_from_tool_call(
        "solidcraft",
        {"output_path": str(exported_stl)},
        [f"Saved {sc2}"],
    )

    server_cfg = ServerConfig(
        id="solidcraft",
        name="SolidCraft",
        transport=TransportType.STDIO,
        command="solidcraft-cli.exe",
        args=["mcp", "--automation-write-root", str(docs)],
    )
    files = tracker.list_files_for_server(server_cfg)
    assert [f.name for f in files] == ["exported.stl", "second.sc", "first.sc"]

    # Reload from disk and verify persistence
    reloaded = RecentFilesTracker(history_path, user_roots_provider=lambda: [])
    files_after_reload = reloaded.list_files_for_server(server_cfg)
    assert [f.name for f in files_after_reload] == ["exported.stl", "second.sc", "first.sc"]


def test_api_program_files_and_ui_markup(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    docs.mkdir()
    older = docs / "part_a.sc"
    newer = docs / "part_b.sc"
    older.write_text("a", encoding="utf-8")
    newer.write_text("b", encoding="utf-8")
    now = time.time()
    os.utime(older, (now - 200, now - 200))
    os.utime(newer, (now - 20, now - 20))

    blend_dir = tmp_path / "blender_files"
    blend_dir.mkdir()
    scene = blend_dir / "scene.blend"
    scene.write_text("blend", encoding="utf-8")

    store = ConfigStore(tmp_path / "mcp_servers.json")
    store.add_server(
        ServerConfig(
            id="solidcraft",
            name="SolidCraft",
            transport=TransportType.STDIO,
            command="solidcraft-cli.exe",
            args=["mcp", "--automation-write-root", str(docs)],
        )
    )
    store.add_software(
        LocalSoftwareConfig(
            id="blender",
            name="Blender",
            executable="blender.exe",
            cwd=str(blend_dir),
        )
    )

    manager = MCPServerManager(store)
    manager.recent_files._user_roots_provider = lambda: []
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(manager, mcp_server, mount_mcp=False, manage_lifecycle=False)

    result = manager.list_all_program_files(limit=20)
    assert [f.name for f in result["servers"]["solidcraft"]] == ["part_b.sc", "part_a.sc"]
    assert [f.name for f in result["software"]["blender"]] == ["scene.blend"]

    assert any(getattr(r, "path", None) == "/api/program-files" for r in app.routes)
    assert any(getattr(r, "path", None) == "/api/program-files/open" for r in app.routes)

    html = (
        Path(__file__).resolve().parent.parent / "src" / "unified_mcp" / "static" / "index.html"
    ).read_text(encoding="utf-8")
    assert "software-files" in html
    assert "/api/program-files" in html
    assert "Created files" in html
    assert "software-file-folder" in html
