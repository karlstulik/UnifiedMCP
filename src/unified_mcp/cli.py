from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

import uvicorn

from unified_mcp import __version__
from unified_mcp.config_store import ConfigStore
from unified_mcp.manager import MCPServerManager
from unified_mcp.unified_server import create_unified_mcp_server, run_stdio
from unified_mcp.web import create_web_app

logger = logging.getLogger("unified_mcp")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="unified-mcp",
        description="Unified MCP Server with a Web UI for managing downstream MCP servers.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--transport",
        choices=["http", "stdio"],
        default="http",
        help=(
            "MCP transport to expose: 'http' (Streamable HTTP at /mcp + SSE at /sse + Web UI) "
            "or 'stdio' (MCP over stdio with Web UI running on --host:--port). Default: http."
        ),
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
        default=Path("mcp_servers.json"),
        help="Path to the JSON config file storing downstream MCP servers. Default: ./mcp_servers.json.",
    )
    parser.add_argument(
        "--no-ui",
        action="store_true",
        help="(stdio mode only) Disable the background Web UI server.",
    )
    parser.add_argument(
        "--client-id",
        default=None,
        help="(stdio mode only) Scope exposed servers and software to a specific AI tool ID.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity. Default: INFO.",
    )
    parser.add_argument(
        "--native",
        "--tray",
        dest="native",
        action="store_true",
        help="Launch as a native desktop window with system tray support.",
    )
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="(native mode only) Start minimized to the system tray.",
    )
    parser.add_argument(
        "--tray-only",
        action="store_true",
        help="(native mode only) Run only the system tray icon without an embedded window.",
    )
    return parser.parse_args(argv)


async def _run_stdio_mode(args: argparse.Namespace) -> None:
    store = ConfigStore(args.config)
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager, client_id=args.client_id)

    await manager.start_all()

    ui_server: uvicorn.Server | None = None
    ui_task: asyncio.Task[None] | None = None

    if not args.no_ui:
        web_app = create_web_app(
            manager,
            mcp_server,
            mount_mcp=False,
            manage_lifecycle=False,
            transport_mode="stdio",
        )
        uv_config = uvicorn.Config(
            web_app,
            host=args.host,
            port=args.port,
            log_level=args.log_level.lower(),
            log_config=None,  # Keep all logs on stderr, never stdout
        )
        ui_server = uvicorn.Server(uv_config)
        ui_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        ui_task = asyncio.create_task(ui_server.serve(), name="unified-mcp-ui")
        logger.info("Management Web UI listening at http://%s:%d", args.host, args.port)

    try:
        await run_stdio(mcp_server)
    finally:
        if ui_server is not None:
            ui_server.should_exit = True
        if ui_task is not None:
            try:
                await asyncio.wait_for(ui_task, timeout=5.0)
            except (asyncio.TimeoutError, Exception):
                ui_task.cancel()
        await manager.stop_all()


def _run_http_mode(args: argparse.Namespace) -> None:
    store = ConfigStore(args.config)
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(
        manager,
        mcp_server,
        mount_mcp=True,
        manage_lifecycle=True,
        transport_mode="http",
    )
    logger.info("Starting Unified MCP Server at http://%s:%d", args.host, args.port)
    logger.info("  Web UI:          http://%s:%d/", args.host, args.port)
    logger.info("  Streamable HTTP: http://%s:%d/mcp", args.host, args.port)
    logger.info("  Legacy SSE:      http://%s:%d/sse", args.host, args.port)
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level=args.log_level.lower(),
    )


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.native or args.tray_only:
        from unified_mcp.desktop import DesktopApp, _configure_logging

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
        return

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    if args.transport == "stdio":
        asyncio.run(_run_stdio_mode(args))
    else:
        _run_http_mode(args)


if __name__ == "__main__":
    main()
