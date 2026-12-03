# Unified MCP Server

**Unified MCP Server** combines multiple Model Context Protocol (MCP) servers into one. Instead of configuring every MCP server separately in each AI app (Claude Desktop, Cursor, IDEs, etc.), you add your servers once here and point your AI clients to a single endpoint.

It includes a local **Web UI** and an optional **Windows desktop/tray app** to manage your servers, toggle them on or off, and inspect their tools and errors.

## What It Does

- **One Endpoint for All Servers**: Aggregates tools, resources, and prompts from multiple downstream MCP servers (`stdio`, `streamable_http`, and `sse`).
- **Cheap Router Mode by Default**: AI clients default to `tool_exposure: "router"` (`unified__list_servers`, `unified__describe_server`, `unified__find_tools`, `unified__describe_tool`, `unified__call_tool`, `unified__call_tools`) so large servers (e.g. PdfCraft with 200+ tools) do not flood agent context.
- **Direct Exposure for CAD-Heavy Clients**: Set `expose_directly: true` on a server (such as SolidCraft) to expose its tools directly alongside the router meta-tools, avoiding an extra hop on `solidcraft__batch`.
- **Native MCP Path First**: Agents should use native MCP `batch` / command tools rather than generating Python or CLI wrapper scripts; Python/CLI is for CI/replay only.
- **Prevents Name Collisions**: Automatically namespaces tools and prompts as `<server_id>__<name>`.
- **Visual Management**: Add, edit, enable/disable, and reconnect servers from the dashboard, with configuration saved to `mcp_servers.json`.
- **Flexible Transports**: Supports Streamable HTTP (`/mcp`), legacy SSE (`/sse`), and `stdio`.

## Quick Start

### 1. Install

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

### 2. Run

**Native Desktop App (with System Tray):**

```powershell
.\.venv\Scripts\unified-mcp-app.exe
```

Or via CLI: `.\.venv\Scripts\unified-mcp --native` (add `--minimized` to start in the tray, or use `--tray-only` to open the dashboard in your browser).

**HTTP Mode (Streamable HTTP + SSE + Web UI):**

```powershell
.\.venv\Scripts\unified-mcp --transport http --host 127.0.0.1 --port 8000
```

- Web UI: `http://127.0.0.1:8000/`
- Streamable HTTP: `http://127.0.0.1:8000/mcp`
- Legacy SSE: `http://127.0.0.1:8000/sse`

**stdio Mode (for local MCP clients, with background Web UI):**

```powershell
.\.venv\Scripts\unified-mcp --transport stdio --port 8000
```

Example client config (e.g., Claude Desktop or Cursor):

```json
{
  "mcpServers": {
    "unified": {
      "command": "<path-to-repo>\\.venv\\Scripts\\unified-mcp.exe",
      "args": ["--transport", "stdio", "--port", "8000"]
    }
  }
}
```

## Tests & Building

Run tests:

```powershell
.\.venv\Scripts\pytest
```

Build the Windows `.exe` (`dist\UnifiedMCP\UnifiedMCP.exe`) and installer (`dist\UnifiedMCP-Setup-<version>.exe`) using [`scripts/build.py`](scripts/build.py) (requires `pyinstaller` and Inno Setup):

```powershell
.\.venv\Scripts\python.exe scripts/build.py
```

Each build automatically bumps the patch version in `src/unified_mcp/__init__.py` beforehand. Pass `--bump minor|major` or `--version X.Y.Z` to set a different version, `--no-bump` to keep the current version, or `--skip-installer` to build only the portable bundle.
