# Unified MCP Server

A unified Model Context Protocol (MCP) server built with the official **Python MCP SDK**, paired with a local **Web UI dashboard** for managing downstream MCP servers.

## Features

- **Unified MCP Proxy**: Aggregates tools, resources, and prompts from multiple downstream MCP servers (`stdio`, `streamable_http`, and `sse`) behind a single MCP endpoint.
- **Namespace Isolation**: Tools and prompts are automatically namespaced as `<server_id>__<name>` to prevent naming collisions across servers.
- **Dual Transport Support**:
  - **HTTP mode** (default): Exposes Streamable HTTP (`/mcp`), legacy SSE (`/sse`), and the Web UI (`/`) on one port.
  - **stdio mode**: Exposes the unified MCP server over `stdin`/`stdout` while serving the Web UI on a local port in the background.
- **Web UI Dashboard**: Add, edit, delete, enable/disable, and reconnect downstream MCP servers, inspect connection errors, and browse discovered tools, resources, and prompts.
- **Persistent Configuration**: Saves downstream server definitions to a JSON file (`mcp_servers.json` by default).

## Quick Start

### 1. Install dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

### 2. Run as a Native Desktop App (with System Tray)

Launch the native desktop window with system tray support (minimizing or closing the window keeps the server running in the tray for quick access):

```powershell
.\.venv\Scripts\unified-mcp-app.exe
```

Or via the CLI:

```powershell
.\.venv\Scripts\unified-mcp --native
.\.venv\Scripts\unified-mcp --native --minimized   # start directly in the system tray
.\.venv\Scripts\unified-mcp --tray-only            # tray icon only, opens dashboard in browser
```

### 3. Run in HTTP mode (Streamable HTTP + SSE + Web UI)

```powershell
.\.venv\Scripts\unified-mcp --transport http --host 127.0.0.1 --port 8000
```

- **Web UI**: `http://127.0.0.1:8000/`
- **Streamable HTTP MCP**: `http://127.0.0.1:8000/mcp`
- **Legacy SSE MCP**: `http://127.0.0.1:8000/sse`

### 3. Run in stdio mode (with background Web UI)

```powershell
.\.venv\Scripts\unified-mcp --transport stdio --port 8000
```

Example MCP client configuration (e.g. Claude Desktop / Cursor / IDE):

```json
{
  "mcpServers": {
    "unified": {
      "command": "C:\\Users\\karls\\OneDrive\\Documents\\UnifiedMCP\\.venv\\Scripts\\unified-mcp.exe",
      "args": ["--transport", "stdio", "--port", "8000"]
    }
  }
}
```

## Running Tests

```powershell
.\.venv\Scripts\pytest
```

## Building an Executable (`.exe`)

This repository includes a preconfigured PyInstaller spec (`UnifiedMCP.spec`) for packaging `UnifiedMCP.pyw` as a Windows desktop application.

### 1. Install PyInstaller (if not already installed)

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
```

### 2. Build using the spec file (one-folder, recommended)

```powershell
.\.venv\Scripts\pyinstaller.exe UnifiedMCP.spec --clean --noconfirm
```

- **Output**: `dist\UnifiedMCP\UnifiedMCP.exe` (alongside its `_internal` directory).
- Bundles `src/unified_mcp/static` along with `uvicorn`, `webview`, and `pystray` in windowed mode (`console=False`).

### 3. Optional: Build a single-file `.exe` (`--onefile`)

If you prefer a single standalone executable instead of a folder build:

```powershell
.\.venv\Scripts\pyinstaller.exe --onefile --windowed --name UnifiedMCP `
  --paths src `
  --add-data "src/unified_mcp/static;unified_mcp/static" `
  --collect-all uvicorn --collect-all webview --collect-all pystray `
  --exclude-module mcp.cli `
  UnifiedMCP.pyw
```

- **Output**: `dist\UnifiedMCP.exe`.
- Note: `mcp_servers.json` is not bundled into the executable; keep or create it alongside the `.exe` if needed.
