from __future__ import annotations

import json
import os
import platform
import shutil
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from unified_mcp.models import (
    AIToolConfig,
    AIToolConfigFormat,
    AIToolCreateRequest,
    AIToolKind,
    LocalSoftwareConfig,
    ServerConfig,
    TransportType,
)


class DetectedAITool(BaseModel):
    """An AI-powered coding tool detected on the user's machine."""

    id: str
    name: str
    kind: AIToolKind = "ide"
    executable: str | None = None
    config_path: str | None = None
    config_format: AIToolConfigFormat = "mcpServers"
    installed: bool = True
    config_exists: bool = False
    description: str = ""
    detection_source: str = ""
    already_added: bool = False

    def to_create_request(self) -> AIToolCreateRequest:
        return AIToolCreateRequest(
            id=self.id,
            name=self.name,
            kind=self.kind,
            executable=self.executable,
            config_path=self.config_path,
            config_format=self.config_format,
            installed=self.installed,
            description=self.description,
            enabled=True,
            access_mode="selected",
        )


def _first_existing_path(candidates: list[Path]) -> Path | None:
    for path in candidates:
        try:
            if path.exists():
                return path
        except OSError:
            continue
    return None


def _which_any(names: list[str]) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def _ai_tool_specs() -> list[dict[str, Any]]:
    home = Path.home()
    system = platform.system()
    localappdata = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
    appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))

    agy_primary_cfg = home / ".gemini" / "config" / "mcp_config.json"
    agy_legacy_cfg = home / ".gemini" / "antigravity" / "mcp_config.json"
    agy_cfg_path = (
        agy_legacy_cfg
        if (not agy_primary_cfg.exists() and agy_legacy_cfg.exists())
        else agy_primary_cfg
    )

    if system == "Windows":
        return [
            {
                "id": "antigravity",
                "name": "Antigravity",
                "kind": "ide",
                "description": "Google Antigravity AI IDE",
                "bins": ["agy", "antigravity"],
                "exe_paths": [
                    localappdata / "Programs" / "antigravity" / "Antigravity.exe",
                    program_files / "Antigravity" / "Antigravity.exe",
                ],
                "config_path": agy_cfg_path,
                "config_format": "mcpServers",
                "marker_dirs": [home / ".gemini" / "config", home / ".gemini" / "antigravity"],
            },
            {
                "id": "grok-build",
                "name": "Grok Build",
                "kind": "ide",
                "description": "Grok Build AI IDE (formerly Cursor)",
                "bins": ["grok-build", "grok"],
                "exe_paths": [
                    localappdata / "Programs" / "grok-build" / "Grok Build.exe",
                    localappdata / "Programs" / "Grok Build" / "Grok Build.exe",
                    program_files / "Grok Build" / "Grok Build.exe",
                ],
                "config_path": home / ".grok-build" / "mcp.json",
                "config_format": "mcpServers",
                "marker_dirs": [home / ".grok-build"],
            },
            {
                "id": "cursor",
                "name": "Cursor",
                "kind": "ide",
                "description": "Cursor AI code editor",
                "bins": ["cursor"],
                "exe_paths": [
                    localappdata / "Programs" / "cursor" / "Cursor.exe",
                    program_files / "Cursor" / "Cursor.exe",
                ],
                "config_path": home / ".cursor" / "mcp.json",
                "config_format": "mcpServers",
                "marker_dirs": [home / ".cursor"],
            },
            {
                "id": "claude-code",
                "name": "Claude Code",
                "kind": "cli",
                "description": "Anthropic Claude Code CLI agent",
                "bins": ["claude"],
                "exe_paths": [
                    home / ".local" / "bin" / "claude.exe",
                    appdata / "npm" / "claude.cmd",
                ],
                "config_path": home / ".claude.json",
                "config_format": "claude_code",
                "marker_dirs": [home / ".claude"],
            },
            {
                "id": "claude-desktop",
                "name": "Claude Desktop",
                "kind": "desktop",
                "description": "Anthropic Claude Desktop app",
                "bins": [],
                "exe_paths": [
                    localappdata / "AnthropicClaude" / "claude.exe",
                    localappdata / "Programs" / "claude-desktop" / "Claude.exe",
                ],
                "config_path": appdata / "Claude" / "claude_desktop_config.json",
                "config_format": "mcpServers",
                "marker_dirs": [appdata / "Claude"],
            },
            {
                "id": "vscode",
                "name": "VS Code",
                "kind": "ide",
                "description": "Visual Studio Code (GitHub Copilot / MCP)",
                "bins": ["code"],
                "exe_paths": [
                    localappdata / "Programs" / "Microsoft VS Code" / "Code.exe",
                    program_files / "Microsoft VS Code" / "Code.exe",
                ],
                "config_path": appdata / "Code" / "User" / "mcp.json",
                "config_format": "vscode_mcp",
                "marker_dirs": [appdata / "Code"],
            },
            {
                "id": "vscode-insiders",
                "name": "VS Code Insiders",
                "kind": "ide",
                "description": "Visual Studio Code Insiders",
                "bins": ["code-insiders"],
                "exe_paths": [
                    localappdata / "Programs" / "Microsoft VS Code Insiders" / "Code - Insiders.exe",
                ],
                "config_path": appdata / "Code - Insiders" / "User" / "mcp.json",
                "config_format": "vscode_mcp",
                "marker_dirs": [appdata / "Code - Insiders"],
            },
            {
                "id": "windsurf",
                "name": "Windsurf",
                "kind": "ide",
                "description": "Codeium Windsurf AI IDE",
                "bins": ["windsurf"],
                "exe_paths": [
                    localappdata / "Programs" / "windsurf" / "Windsurf.exe",
                ],
                "config_path": home / ".codeium" / "windsurf" / "mcp_config.json",
                "config_format": "mcpServers",
                "marker_dirs": [home / ".codeium" / "windsurf"],
            },
            {
                "id": "gemini-cli",
                "name": "Gemini CLI",
                "kind": "cli",
                "description": "Google Gemini CLI coding agent",
                "bins": ["gemini"],
                "exe_paths": [appdata / "npm" / "gemini.cmd"],
                "config_path": home / ".gemini" / "settings.json",
                "config_format": "gemini_settings",
                "marker_dirs": [],
            },
            {
                "id": "codex-cli",
                "name": "Codex CLI",
                "kind": "cli",
                "description": "OpenAI Codex CLI coding agent",
                "bins": ["codex"],
                "exe_paths": [appdata / "npm" / "codex.cmd"],
                "config_path": home / ".codex" / "mcp.json",
                "config_format": "mcpServers",
                "marker_dirs": [home / ".codex"],
            },
            {
                "id": "zed",
                "name": "Zed",
                "kind": "ide",
                "description": "Zed high-performance code editor",
                "bins": ["zed"],
                "exe_paths": [localappdata / "Programs" / "Zed" / "Zed.exe"],
                "config_path": appdata / "Zed" / "settings.json",
                "config_format": "zed",
                "marker_dirs": [appdata / "Zed"],
            },
            {
                "id": "opencode",
                "name": "OpenCode",
                "kind": "cli",
                "description": "OpenCode terminal AI coding agent",
                "bins": ["opencode"],
                "exe_paths": [],
                "config_path": home / ".config" / "opencode" / "opencode.json",
                "config_format": "mcpServers",
                "marker_dirs": [home / ".config" / "opencode"],
            },
            {
                "id": "kiro",
                "name": "Kiro",
                "kind": "ide",
                "description": "Kiro AI IDE",
                "bins": ["kiro"],
                "exe_paths": [localappdata / "Programs" / "Kiro" / "Kiro.exe"],
                "config_path": home / ".kiro" / "settings" / "mcp.json",
                "config_format": "mcpServers",
                "marker_dirs": [home / ".kiro"],
            },
            {
                "id": "trae",
                "name": "Trae",
                "kind": "ide",
                "description": "Trae AI IDE",
                "bins": ["trae"],
                "exe_paths": [localappdata / "Programs" / "Trae" / "Trae.exe"],
                "config_path": home / ".trae" / "mcp.json",
                "config_format": "mcpServers",
                "marker_dirs": [home / ".trae"],
            },
        ]

    if system == "Darwin":
        app_support = home / "Library" / "Application Support"
        apps = Path("/Applications")
        return [
            {
                "id": "antigravity",
                "name": "Antigravity",
                "kind": "ide",
                "description": "Google Antigravity AI IDE",
                "bins": ["agy", "antigravity"],
                "exe_paths": [apps / "Antigravity.app"],
                "config_path": agy_cfg_path,
                "config_format": "mcpServers",
                "marker_dirs": [home / ".gemini" / "config", home / ".gemini" / "antigravity"],
            },
            {
                "id": "grok-build",
                "name": "Grok Build",
                "kind": "ide",
                "description": "Grok Build AI IDE (formerly Cursor)",
                "bins": ["grok-build", "grok"],
                "exe_paths": [apps / "Grok Build.app"],
                "config_path": home / ".grok-build" / "mcp.json",
                "config_format": "mcpServers",
                "marker_dirs": [home / ".grok-build"],
            },
            {
                "id": "cursor",
                "name": "Cursor",
                "kind": "ide",
                "description": "Cursor AI code editor",
                "bins": ["cursor"],
                "exe_paths": [apps / "Cursor.app"],
                "config_path": home / ".cursor" / "mcp.json",
                "config_format": "mcpServers",
                "marker_dirs": [home / ".cursor"],
            },
            {
                "id": "claude-code",
                "name": "Claude Code",
                "kind": "cli",
                "description": "Anthropic Claude Code CLI agent",
                "bins": ["claude"],
                "exe_paths": [],
                "config_path": home / ".claude.json",
                "config_format": "claude_code",
                "marker_dirs": [home / ".claude"],
            },
            {
                "id": "claude-desktop",
                "name": "Claude Desktop",
                "kind": "desktop",
                "description": "Anthropic Claude Desktop app",
                "bins": [],
                "exe_paths": [apps / "Claude.app"],
                "config_path": app_support / "Claude" / "claude_desktop_config.json",
                "config_format": "mcpServers",
                "marker_dirs": [app_support / "Claude"],
            },
            {
                "id": "vscode",
                "name": "VS Code",
                "kind": "ide",
                "description": "Visual Studio Code (GitHub Copilot / MCP)",
                "bins": ["code"],
                "exe_paths": [apps / "Visual Studio Code.app"],
                "config_path": app_support / "Code" / "User" / "mcp.json",
                "config_format": "vscode_mcp",
                "marker_dirs": [app_support / "Code"],
            },
            {
                "id": "windsurf",
                "name": "Windsurf",
                "kind": "ide",
                "description": "Codeium Windsurf AI IDE",
                "bins": ["windsurf"],
                "exe_paths": [apps / "Windsurf.app"],
                "config_path": home / ".codeium" / "windsurf" / "mcp_config.json",
                "config_format": "mcpServers",
                "marker_dirs": [home / ".codeium" / "windsurf"],
            },
            {
                "id": "gemini-cli",
                "name": "Gemini CLI",
                "kind": "cli",
                "description": "Google Gemini CLI coding agent",
                "bins": ["gemini"],
                "exe_paths": [],
                "config_path": home / ".gemini" / "settings.json",
                "config_format": "gemini_settings",
                "marker_dirs": [],
            },
            {
                "id": "codex-cli",
                "name": "Codex CLI",
                "kind": "cli",
                "description": "OpenAI Codex CLI coding agent",
                "bins": ["codex"],
                "exe_paths": [],
                "config_path": home / ".codex" / "mcp.json",
                "config_format": "mcpServers",
                "marker_dirs": [home / ".codex"],
            },
            {
                "id": "zed",
                "name": "Zed",
                "kind": "ide",
                "description": "Zed high-performance code editor",
                "bins": ["zed"],
                "exe_paths": [apps / "Zed.app"],
                "config_path": home / ".config" / "zed" / "settings.json",
                "config_format": "zed",
                "marker_dirs": [home / ".config" / "zed"],
            },
        ]

    # Linux
    return [
        {
            "id": "antigravity",
            "name": "Antigravity",
            "kind": "ide",
            "description": "Google Antigravity AI IDE",
            "bins": ["agy", "antigravity"],
            "exe_paths": [],
            "config_path": agy_cfg_path,
            "config_format": "mcpServers",
            "marker_dirs": [home / ".gemini" / "config", home / ".gemini" / "antigravity"],
        },
        {
            "id": "grok-build",
            "name": "Grok Build",
            "kind": "ide",
            "description": "Grok Build AI IDE (formerly Cursor)",
            "bins": ["grok-build", "grok"],
            "exe_paths": [],
            "config_path": home / ".grok-build" / "mcp.json",
            "config_format": "mcpServers",
            "marker_dirs": [home / ".grok-build"],
        },
        {
            "id": "cursor",
            "name": "Cursor",
            "kind": "ide",
            "description": "Cursor AI code editor",
            "bins": ["cursor"],
            "exe_paths": [],
            "config_path": home / ".cursor" / "mcp.json",
            "config_format": "mcpServers",
            "marker_dirs": [home / ".cursor"],
        },
        {
            "id": "claude-code",
            "name": "Claude Code",
            "kind": "cli",
            "description": "Anthropic Claude Code CLI agent",
            "bins": ["claude"],
            "exe_paths": [],
            "config_path": home / ".claude.json",
            "config_format": "claude_code",
            "marker_dirs": [home / ".claude"],
        },
        {
            "id": "vscode",
            "name": "VS Code",
            "kind": "ide",
            "description": "Visual Studio Code (GitHub Copilot / MCP)",
            "bins": ["code"],
            "exe_paths": [],
            "config_path": home / ".config" / "Code" / "User" / "mcp.json",
            "config_format": "vscode_mcp",
            "marker_dirs": [home / ".config" / "Code"],
        },
        {
            "id": "windsurf",
            "name": "Windsurf",
            "kind": "ide",
            "description": "Codeium Windsurf AI IDE",
            "bins": ["windsurf"],
            "exe_paths": [],
            "config_path": home / ".codeium" / "windsurf" / "mcp_config.json",
            "config_format": "mcpServers",
            "marker_dirs": [home / ".codeium" / "windsurf"],
        },
        {
            "id": "gemini-cli",
            "name": "Gemini CLI",
            "kind": "cli",
            "description": "Google Gemini CLI coding agent",
            "bins": ["gemini"],
            "exe_paths": [],
            "config_path": home / ".gemini" / "settings.json",
            "config_format": "gemini_settings",
            "marker_dirs": [],
        },
        {
            "id": "codex-cli",
            "name": "Codex CLI",
            "kind": "cli",
            "description": "OpenAI Codex CLI coding agent",
            "bins": ["codex"],
            "exe_paths": [],
            "config_path": home / ".codex" / "mcp.json",
            "config_format": "mcpServers",
            "marker_dirs": [home / ".codex"],
        },
        {
            "id": "zed",
            "name": "Zed",
            "kind": "ide",
            "description": "Zed high-performance code editor",
            "bins": ["zed"],
            "exe_paths": [],
            "config_path": home / ".config" / "zed" / "settings.json",
            "config_format": "zed",
            "marker_dirs": [home / ".config" / "zed"],
        },
    ]


def detect_installed_ai_tools(
    existing_tool_ids: set[str] | None = None,
) -> list[DetectedAITool]:
    """Detect installed AI-powered coding tools on the user's machine."""
    existing = existing_tool_ids or set()
    detected: list[DetectedAITool] = []

    for spec in _ai_tool_specs():
        bin_path = _which_any(spec.get("bins", []))
        exe_path = _first_existing_path(spec.get("exe_paths", []))
        config_path: Path = spec["config_path"]
        config_exists = config_path.exists()
        marker_dir = _first_existing_path(spec.get("marker_dirs", []))

        executable = bin_path or (str(exe_path) if exe_path else None)
        installed = bool(executable or config_exists or marker_dir)
        if not installed:
            continue

        reasons: list[str] = []
        if executable:
            reasons.append("executable")
        if config_exists:
            reasons.append("MCP config")
        elif marker_dir:
            reasons.append("app profile")

        detected.append(
            DetectedAITool(
                id=spec["id"],
                name=spec["name"],
                kind=spec["kind"],
                executable=executable,
                config_path=str(config_path),
                config_format=spec["config_format"],
                installed=True,
                config_exists=config_exists,
                description=spec["description"],
                detection_source=", ".join(reasons),
                already_added=spec["id"] in existing,
            )
        )

    return detected


def _config_root_key(config_format: AIToolConfigFormat) -> str:
    if config_format == "vscode_mcp":
        return "servers"
    if config_format == "zed":
        return "context_servers"
    return "mcpServers"


def _server_to_client_entry(server: ServerConfig) -> dict[str, Any]:
    if server.transport == TransportType.STDIO:
        entry: dict[str, Any] = {
            "command": server.command,
            "args": list(server.args),
        }
        if server.env:
            entry["env"] = dict(server.env)
        if server.cwd:
            entry["cwd"] = server.cwd
        return entry

    entry = {"url": server.url}
    if server.transport == TransportType.SSE:
        entry["type"] = "sse"
    else:
        entry["type"] = "http"
    if server.headers:
        entry["headers"] = dict(server.headers)
    return entry


def build_ai_tool_mcp_entries(
    tool: AIToolConfig,
    servers: list[ServerConfig],
    software: list[LocalSoftwareConfig],
    *,
    base_url: str,
    mode: Literal["unified", "direct"] = "unified",
) -> dict[str, dict[str, Any]]:
    """Build the MCP server entries dictionary for an AI coding tool."""
    clean_base = base_url.rstrip("/")
    per_tool_url = f"{clean_base}/clients/{tool.id}/mcp"

    if mode == "unified":
        entry_val: dict[str, Any] = {"url": per_tool_url}
        if tool.id != "antigravity":
            entry_val["type"] = "http"
        return {"unified-mcp": entry_val}

    # Direct mode: include each allowed & enabled downstream MCP server directly
    allowed_srv_ids = set(tool.allowed_servers)
    entries: dict[str, dict[str, Any]] = {}
    for srv in servers:
        if not srv.enabled:
            continue
        if tool.access_mode == "selected" and srv.id not in allowed_srv_ids:
            continue
        entries[srv.id] = _server_to_client_entry(srv)

    # If any local computer software is allowed for this tool, expose via UnifiedMCP endpoint
    allowed_sw_ids = set(tool.allowed_software)
    has_allowed_sw = any(
        sw.enabled and (tool.access_mode == "all" or sw.id in allowed_sw_ids)
        for sw in software
    )
    if has_allowed_sw:
        entries["unified-software"] = {
            "url": per_tool_url,
            "type": "http",
        }
    return entries


def build_ai_tool_config_snippet(
    tool: AIToolConfig,
    servers: list[ServerConfig],
    software: list[LocalSoftwareConfig],
    *,
    base_url: str,
    mode: Literal["unified", "direct"] = "unified",
) -> dict[str, Any]:
    root_key = _config_root_key(tool.config_format)
    entries = build_ai_tool_mcp_entries(
        tool, servers, software, base_url=base_url, mode=mode
    )
    return {root_key: entries}


def sync_ai_tool_config(
    tool: AIToolConfig,
    servers: list[ServerConfig],
    software: list[LocalSoftwareConfig],
    *,
    base_url: str,
    mode: Literal["unified", "direct"] = "unified",
) -> dict[str, Any]:
    """Write or update the AI coding tool's native MCP config file."""
    if not tool.config_path:
        raise ValueError(f"AI tool '{tool.name}' does not have a config_path configured.")

    target_path = Path(tool.config_path).expanduser()
    root_key = _config_root_key(tool.config_format)
    new_entries = build_ai_tool_mcp_entries(
        tool, servers, software, base_url=base_url, mode=mode
    )

    existing_data: dict[str, Any] = {}
    if target_path.exists():
        raw = target_path.read_text(encoding="utf-8").strip()
        if raw:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError(f"Expected JSON object in {target_path}")
            existing_data = parsed

    existing_section = existing_data.get(root_key)
    if not isinstance(existing_section, dict):
        existing_section = {}

    if mode == "unified":
        existing_section["unified-mcp"] = new_entries["unified-mcp"]
    else:
        # Remove previously synced unified-software if no longer needed, and update selected servers
        known_server_ids = {s.id for s in servers} | {"unified-software"}
        for k in list(existing_section.keys()):
            if k in known_server_ids and k not in new_entries:
                existing_section.pop(k, None)
        existing_section.update(new_entries)

    existing_data[root_key] = existing_section
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(existing_data, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(target_path)

    return {
        "tool_id": tool.id,
        "config_path": str(target_path),
        "mode": mode,
        "written": True,
        "entries_count": len(new_entries),
        "snippet": {root_key: new_entries},
    }


def read_ai_tool_config_file(tool: AIToolConfig) -> dict[str, Any]:
    """Read the AI coding tool's native MCP config file from disk."""
    if not tool.config_path:
        raise ValueError(f"AI tool '{tool.name}' does not have a config_path configured.")

    target_path = Path(tool.config_path).expanduser()
    exists = target_path.exists()
    content = target_path.read_text(encoding="utf-8") if exists else ""

    return {
        "tool_id": tool.id,
        "tool_name": tool.name,
        "config_path": str(target_path),
        "filename": target_path.name,
        "exists": exists,
        "content": content,
    }
