from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import socket
import sys
import tempfile
import threading
import time
import webbrowser
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pystray
import uvicorn
from PIL import Image, ImageDraw
from pystray import MenuItem as Item

from unified_mcp import __version__
from unified_mcp.config_store import ConfigStore
from unified_mcp.manager import MCPServerManager
from unified_mcp.unified_server import create_unified_mcp_server
from unified_mcp.web import create_web_app

logger = logging.getLogger("unified_mcp.desktop")


def resolve_default_config_path() -> Path:
    """Return the most sensible default mcp_servers.json path for GUI launches."""
    cwd_candidate = Path.cwd() / "mcp_servers.json"
    if cwd_candidate.exists():
        return cwd_candidate

    repo_candidate = Path(__file__).resolve().parent.parent.parent / "mcp_servers.json"
    if repo_candidate.exists():
        return repo_candidate

    return cwd_candidate


def _configure_logging(log_level: str) -> None:
    """Configure logging safely even when stdout/stderr are None (e.g. pythonw.exe)."""
    level = getattr(logging, log_level.upper(), logging.INFO)
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    else:
        log_dir = Path.home() / ".unified_mcp"
        log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_dir / "desktop.log", encoding="utf-8"))

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def create_tray_image(size: int = 64) -> Image.Image:
    """Generate a crisp Unified MCP icon matching the dashboard branding."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded square with a blue-to-violet vertical-diagonal gradient
    radius = max(6, size // 5)
    mask = Image.new("L", (size, size), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.rounded_rectangle([(0, 0), (size - 1, size - 1)], radius=radius, fill=255)

    gradient = Image.new("RGBA", (size, size), (0, 0, 0, 255))
    grad_draw = ImageDraw.Draw(gradient)
    for y in range(size):
        t = y / max(1, size - 1)
        r = int(79 + (124 - 79) * t)
        g = int(140 + (58 - 140) * t)
        b = int(255 + (237 - 255) * t)
        grad_draw.line([(0, y), (size - 1, y)], fill=(r, g, b, 255))

    img.paste(gradient, (0, 0), mask)

    # Draw stylized 'U' hub mark in the center
    stroke = max(4, size // 9)
    pad_x = int(size * 0.27)
    top_y = int(size * 0.24)
    mid_y = int(size * 0.56)
    bot_y = int(size * 0.76)

    # Left & right vertical pillars
    draw.rounded_rectangle(
        [(pad_x, top_y), (pad_x + stroke, mid_y + stroke // 2)],
        radius=stroke // 2,
        fill=(255, 255, 255, 255),
    )
    draw.rounded_rectangle(
        [(size - pad_x - stroke, top_y), (size - pad_x, mid_y + stroke // 2)],
        radius=stroke // 2,
        fill=(255, 255, 255, 255),
    )
    # Bottom arc
    draw.arc(
        [(pad_x, mid_y - (bot_y - mid_y)), (size - pad_x, bot_y)],
        start=0,
        end=180,
        fill=(255, 255, 255, 255),
        width=stroke,
    )
    return img


def _ensure_ico_file(image: Image.Image) -> str:
    """Write an .ico file to the temp directory for native window icon support."""
    ico_path = Path(tempfile.gettempdir()) / "unified_mcp_tray.ico"
    image.save(
        ico_path,
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48), (64, 64)],
    )
    return str(ico_path)


def copy_text_to_clipboard(text: str) -> bool:
    """Copy text to the system clipboard without requiring extra third-party deps."""
    try:
        import tkinter as tk

        root = tk.Tk()
        root.withdraw()
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update()
        root.destroy()
        return True
    except Exception as exc:
        logger.warning("Failed to copy text to clipboard: %s", exc)
        return False


def _is_port_open(host: str, port: int) -> bool:
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((connect_host, port)) == 0


def _is_existing_unified_mcp(base_url: str) -> bool:
    try:
        resp = httpx.get(f"{base_url}/api/info", timeout=1.0)
        if resp.status_code == 200:
            data = resp.json()
            return "mcp_endpoints" in data and "version" in data
    except Exception:
        pass
    return False


@contextlib.contextmanager
def _startup_lock(port: int, timeout: float = 20.0) -> Iterator[None]:
    """Serialize server-startup checks across concurrent UnifiedMCP launches."""
    lock_path = Path(tempfile.gettempdir()) / f"unified_mcp_startup_{port}.lock"
    fh = None
    locked = False
    try:
        fh = open(lock_path, "a+b")
        fh.seek(0)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                fh.seek(0)
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
    except OSError:
        pass

    try:
        yield
    finally:
        if fh is not None:
            if locked:
                try:
                    fh.seek(0)
                    if sys.platform == "win32":
                        import msvcrt

                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                fh.close()
            except OSError:
                pass


class BackgroundServer:
    """Runs the Unified MCP FastAPI + uvicorn server on a background thread."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        config_path: Path,
        log_level: str = "INFO",
    ) -> None:
        self.host = host
        self.port = port
        self.config_path = config_path
        self.log_level = log_level
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._startup_error: BaseException | None = None

    def start(self, timeout: float = 15.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            return

        store = ConfigStore(self.config_path)
        manager = MCPServerManager(store)
        mcp_server = create_unified_mcp_server(manager)
        app = create_web_app(
            manager,
            mcp_server,
            mount_mcp=True,
            manage_lifecycle=True,
            transport_mode="http",
        )
        uv_config = uvicorn.Config(
            app,
            host=self.host,
            port=self.port,
            log_level=self.log_level.lower(),
            log_config=None,
        )
        self._server = uvicorn.Server(uv_config)
        self._server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        def _run() -> None:
            try:
                assert self._server is not None
                asyncio.run(self._server.serve())
            except BaseException as exc:
                self._startup_error = exc
                logger.exception("Background server exited with error")

        self._thread = threading.Thread(
            target=_run,
            name="unified-mcp-server",
            daemon=True,
        )
        self._thread.start()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._startup_error is not None:
                raise RuntimeError(f"Failed to start Unified MCP server: {self._startup_error}")
            if self._server.started or _is_port_open(self.host, self.port):
                return
            if not self._thread.is_alive():
                raise RuntimeError("Unified MCP server thread terminated unexpectedly.")
            time.sleep(0.05)

        raise TimeoutError(
            f"Unified MCP server did not become ready on {self.host}:{self.port} within {timeout}s."
        )

    def stop(self, timeout: float = 5.0) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)


class DesktopApp:
    """Coordinates the background server, native WebView window, and system tray icon."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8000,
        config_path: Path | None = None,
        log_level: str = "INFO",
        minimized: bool = False,
        tray_only: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.config_path = config_path or resolve_default_config_path()
        self.log_level = log_level
        self.minimized = minimized
        self.tray_only = tray_only

        connect_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        self.base_url = f"http://{connect_host}:{port}"
        self.mcp_url = f"{self.base_url}/mcp"

        self._quitting = False
        self._window_visible = not minimized and not tray_only
        self._window: Any = None
        self._tray: pystray.Icon | None = None
        self._server: BackgroundServer | None = None
        self._owns_server = False

    def _is_native_window_maximized(self) -> bool:
        if sys.platform != "win32":
            return False
        native = getattr(self._window, "native", None)
        if native is None or not hasattr(native, "WindowState"):
            return False
        try:
            from System.Windows.Forms import FormWindowState

            return bool(native.WindowState == FormWindowState.Maximized)
        except Exception:
            return False

    def _bring_window_to_front(self) -> None:
        if sys.platform != "win32":
            return
        native = getattr(self._window, "native", None)
        if native is None or not hasattr(native, "Invoke") or not hasattr(native, "Handle"):
            return
        try:
            import ctypes
            from System import Action
            from System.Windows.Forms import FormWindowState

            def _activate() -> None:
                if not native.Visible:
                    native.Show()
                if native.WindowState == FormWindowState.Minimized:
                    native.WindowState = FormWindowState.Normal
                was_top = bool(native.TopMost)
                native.TopMost = True
                native.Activate()
                native.BringToFront()
                native.TopMost = was_top
                ctypes.windll.user32.SetForegroundWindow(native.Handle.ToInt32())
                browser = getattr(native, "browser", None)
                webview_ctrl = getattr(browser, "webview", None) if browser is not None else None
                if webview_ctrl is not None:
                    webview_ctrl.Focus()

            if getattr(native, "InvokeRequired", False):
                native.Invoke(Action(_activate))
            else:
                _activate()
        except Exception as exc:
            logger.debug("Could not bring native window to front: %s", exc)

    def _show_window(self) -> None:
        if self._window is None:
            webbrowser.open(self.base_url)
            return
        try:
            self._window_visible = True
            # Show before restoring: on WinForms, restoring while hidden leaves
            # a minimized window in the Minimized/iconic state after Show().
            self._window.show()
            if not self._is_native_window_maximized():
                self._window.restore()
            self._bring_window_to_front()
            if self._tray is not None:
                self._tray.update_menu()
        except Exception as exc:
            logger.warning("Failed to show window: %s", exc)
            webbrowser.open(self.base_url)

    def _hide_window(self) -> None:
        if self._window is None:
            return
        try:
            self._window_visible = False
            self._window.hide()
            if self._tray is not None:
                self._tray.update_menu()
        except Exception as exc:
            logger.warning("Failed to hide window: %s", exc)

    def _toggle_window(self) -> None:
        if self._window_visible:
            self._hide_window()
        else:
            self._show_window()

    def _open_in_browser(self) -> None:
        webbrowser.open(self.base_url)

    def _copy_mcp_url(self) -> None:
        if copy_text_to_clipboard(self.mcp_url) and self._tray is not None:
            try:
                self._tray.notify(f"Copied {self.mcp_url}", "Unified MCP Server")
            except Exception:
                pass

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        logger.info("Shutting down Unified MCP desktop app...")

        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass

        if self._window is not None:
            try:
                self._window.destroy()
            except Exception:
                pass

        if self._server is not None and self._owns_server:
            self._server.stop()

    def _build_tray_menu(self) -> pystray.Menu:
        return pystray.Menu(
            Item("Open Dashboard", lambda _icon, _item: self._show_window(), default=True),
            Item(
                "Minimize to Tray",
                lambda _icon, _item: self._hide_window(),
                visible=lambda _item: self._window is not None and self._window_visible,
            ),
            pystray.Menu.SEPARATOR,
            Item("Open in Browser", lambda _icon, _item: self._open_in_browser()),
            Item("Copy MCP URL", lambda _icon, _item: self._copy_mcp_url()),
            pystray.Menu.SEPARATOR,
            Item(f"Server: {self.base_url}", lambda _icon, _item: None, enabled=False),
            pystray.Menu.SEPARATOR,
            Item("Quit Unified MCP", lambda _icon, _item: self.quit()),
        )

    def run(self) -> None:
        with _startup_lock(self.port):
            if _is_port_open(self.host, self.port) and _is_existing_unified_mcp(self.base_url):
                logger.info(
                    "Existing Unified MCP server detected at %s; attaching UI.", self.base_url
                )
                self._owns_server = False
            else:
                server = BackgroundServer(
                    host=self.host,
                    port=self.port,
                    config_path=self.config_path,
                    log_level=self.log_level,
                )
                try:
                    server.start()
                except RuntimeError:
                    if _is_port_open(self.host, self.port) and _is_existing_unified_mcp(
                        self.base_url
                    ):
                        logger.info(
                            "Existing Unified MCP server became available at %s; attaching UI.",
                            self.base_url,
                        )
                        self._owns_server = False
                    else:
                        raise
                else:
                    self._server = server
                    self._owns_server = True
                    logger.info("Unified MCP server started at %s", self.base_url)

        icon_image = create_tray_image(64)
        self._tray = pystray.Icon(
            "unified_mcp",
            icon_image,
            f"Unified MCP Server ({self.base_url})",
            menu=self._build_tray_menu(),
        )

        if self.tray_only:
            try:
                self._tray.run()
            finally:
                self.quit()
            return

        import webview

        ico_path = _ensure_ico_file(icon_image)
        self._window = webview.create_window(
            "Unified MCP Server",
            url=self.base_url,
            width=1280,
            height=840,
            min_size=(900, 620),
            hidden=self.minimized,
        )

        def _on_closing() -> bool:
            if self._quitting:
                return True
            self._hide_window()
            return False

        def _on_minimized() -> None:
            if not self._quitting:
                self._hide_window()

        self._window.events.closing += _on_closing
        self._window.events.minimized += _on_minimized

        tray_thread = threading.Thread(
            target=self._tray.run,
            name="unified-mcp-tray",
            daemon=True,
        )
        tray_thread.start()

        try:
            webview.start(icon=ico_path)
        finally:
            self.quit()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="unified-mcp-app",
        description="Unified MCP Server native desktop app with system tray support.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host interface for the Web UI and HTTP MCP server. Default: 127.0.0.1.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port for the Web UI and HTTP MCP server. Default: 8000.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to the JSON config file storing downstream MCP servers.",
    )
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Start the app minimized to the system tray.",
    )
    parser.add_argument(
        "--tray-only",
        action="store_true",
        help="Run only the system tray icon without an embedded desktop window.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity. Default: INFO.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    _configure_logging(args.log_level)
    app = DesktopApp(
        host=args.host,
        port=args.port,
        config_path=args.config,
        log_level=args.log_level,
        minimized=args.minimized,
        tray_only=args.tray_only,
    )
    app.run()


if __name__ == "__main__":
    main()
