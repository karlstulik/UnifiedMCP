from __future__ import annotations

import socket
from pathlib import Path
from unittest.mock import MagicMock

import httpx
from PIL import Image

from unified_mcp.cli import parse_args as parse_cli_args
from unified_mcp.desktop import (
    BackgroundServer,
    DesktopApp,
    _ensure_ico_file,
    _startup_lock,
    create_tray_image,
    parse_args as parse_desktop_args,
    resolve_default_config_path,
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_tray_image_and_ico_generation() -> None:
    img = create_tray_image(64)
    assert isinstance(img, Image.Image)
    assert img.size == (64, 64)
    assert img.mode == "RGBA"

    ico_path = Path(_ensure_ico_file(img))
    assert ico_path.exists()
    assert ico_path.stat().st_size > 0


def test_resolve_default_config_path() -> None:
    path = resolve_default_config_path()
    assert path.name == "mcp_servers.json"


def test_cli_and_desktop_arg_parsing() -> None:
    cli_args = parse_cli_args(["--native", "--minimized", "--port", "9123"])
    assert cli_args.native is True
    assert cli_args.minimized is True
    assert cli_args.port == 9123

    tray_alias_args = parse_cli_args(["--tray", "--tray-only"])
    assert tray_alias_args.native is True
    assert tray_alias_args.tray_only is True

    desktop_args = parse_desktop_args(["--minimized", "--host", "127.0.0.1", "--port", "8765"])
    assert desktop_args.minimized is True
    assert desktop_args.host == "127.0.0.1"
    assert desktop_args.port == 8765


def test_background_server_start_and_stop(tmp_path: Path) -> None:
    port = _find_free_port()
    config_path = tmp_path / "mcp_servers.json"
    server = BackgroundServer(
        host="127.0.0.1",
        port=port,
        config_path=config_path,
        log_level="WARNING",
    )
    server.start(timeout=10.0)
    try:
        resp = httpx.get(f"http://127.0.0.1:{port}/api/info", timeout=3.0)
        assert resp.status_code == 200
        data = resp.json()
        assert data["transport_mode"] == "http"
        assert data["mcp_endpoints"]["streamable_http"] == "/mcp"
    finally:
        server.stop(timeout=5.0)


def test_desktop_app_hide_show_and_quit(tmp_path: Path) -> None:
    app = DesktopApp(
        host="127.0.0.1",
        port=_find_free_port(),
        config_path=tmp_path / "mcp_servers.json",
    )
    mock_window = MagicMock()
    mock_tray = MagicMock()
    mock_server = MagicMock()
    app._window = mock_window
    app._tray = mock_tray
    app._server = mock_server
    app._owns_server = True

    app._hide_window()
    assert app._window_visible is False
    mock_window.hide.assert_called_once()
    mock_tray.update_menu.assert_called()

    mock_window.reset_mock()
    call_order: list[str] = []
    mock_window.show.side_effect = lambda: call_order.append("show")
    mock_window.restore.side_effect = lambda: call_order.append("restore")

    app._show_window()
    assert app._window_visible is True
    mock_window.show.assert_called_once()
    mock_window.restore.assert_called_once()
    assert call_order == ["show", "restore"]

    app.quit()
    assert app._quitting is True
    mock_tray.stop.assert_called_once()
    mock_window.destroy.assert_called_once()
    mock_server.stop.assert_called_once()


def test_startup_lock_serializes_concurrent_threads() -> None:
    import threading
    import time

    port = _find_free_port()
    events: list[str] = []

    def worker(name: str) -> None:
        with _startup_lock(port, timeout=5.0):
            events.append(f"{name}-enter")
            time.sleep(0.1)
            events.append(f"{name}-exit")

    t1 = threading.Thread(target=worker, args=("first",))
    t2 = threading.Thread(target=worker, args=("second",))
    t1.start()
    time.sleep(0.02)
    t2.start()
    t1.join()
    t2.join()

    assert events in (
        ["first-enter", "first-exit", "second-enter", "second-exit"],
        ["second-enter", "second-exit", "first-enter", "first-exit"],
    )


def test_desktop_app_run_attaches_when_server_starts_concurrently(
    tmp_path: Path, monkeypatch
) -> None:
    port = _find_free_port()
    app = DesktopApp(
        host="127.0.0.1",
        port=port,
        config_path=tmp_path / "mcp_servers.json",
        tray_only=True,
    )

    port_open_calls = 0

    def fake_is_port_open(_host: str, _port: int) -> bool:
        nonlocal port_open_calls
        port_open_calls += 1
        return port_open_calls >= 2

    monkeypatch.setattr("unified_mcp.desktop._is_port_open", fake_is_port_open)
    monkeypatch.setattr("unified_mcp.desktop._is_existing_unified_mcp", lambda _url: True)
    monkeypatch.setattr(
        BackgroundServer,
        "start",
        lambda self, timeout=15.0: (_ for _ in ()).throw(
            RuntimeError("Failed to start Unified MCP server: 3")
        ),
    )

    mock_tray = MagicMock()
    monkeypatch.setattr("unified_mcp.desktop.pystray.Icon", lambda *a, **kw: mock_tray)

    app.run()

    assert app._owns_server is False
    assert app._server is None
    mock_tray.run.assert_called_once()
