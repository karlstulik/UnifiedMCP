from __future__ import annotations

import json
import threading
from pathlib import Path

from unified_mcp.models import AIToolConfig, AppConfigFile, LocalSoftwareConfig, ServerConfig


class ConfigStore:
    """Thread-safe JSON persistence for downstream MCP servers, local software, and AI tools."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        self._lock = threading.RLock()
        self._servers: dict[str, ServerConfig] = {}
        self._software: dict[str, LocalSoftwareConfig] = {}
        self._ai_tools: dict[str, AIToolConfig] = {}
        self.load()

    def load(self) -> list[ServerConfig]:
        with self._lock:
            if not self.path.exists():
                self._servers = {}
                self._software = {}
                self._ai_tools = {}
                return []
            raw = self.path.read_text(encoding="utf-8")
            if not raw.strip():
                self._servers = {}
                self._software = {}
                self._ai_tools = {}
                return []
            data = json.loads(raw)
            parsed = AppConfigFile.model_validate(data)
            self._servers = {s.id: s for s in parsed.servers}
            self._software = {a.id: a for a in parsed.software}
            self._ai_tools = {t.id: t for t in parsed.ai_tools}
            return list(self._servers.values())

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = AppConfigFile(
            servers=list(self._servers.values()),
            software=list(self._software.values()),
            ai_tools=list(self._ai_tools.values()),
        )
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(payload.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )
        tmp_path.replace(self.path)

    def list_servers(self) -> list[ServerConfig]:
        with self._lock:
            return [s.model_copy(deep=True) for s in self._servers.values()]

    def get_server(self, server_id: str) -> ServerConfig | None:
        with self._lock:
            srv = self._servers.get(server_id)
            return srv.model_copy(deep=True) if srv else None

    def add_server(self, config: ServerConfig) -> ServerConfig:
        with self._lock:
            if config.id in self._servers:
                raise ValueError(f"Server with id '{config.id}' already exists.")
            self._servers[config.id] = config.model_copy(deep=True)
            self._save_locked()
            return config.model_copy(deep=True)

    def update_server(self, server_id: str, updated: ServerConfig) -> ServerConfig:
        with self._lock:
            if server_id not in self._servers:
                raise KeyError(f"Server '{server_id}' not found.")
            if updated.id != server_id:
                raise ValueError("Server id cannot be changed during update.")
            self._servers[server_id] = updated.model_copy(deep=True)
            self._save_locked()
            return updated.model_copy(deep=True)

    def delete_server(self, server_id: str) -> ServerConfig:
        with self._lock:
            if server_id not in self._servers:
                raise KeyError(f"Server '{server_id}' not found.")
            removed = self._servers.pop(server_id)
            self._save_locked()
            return removed

    # ------------------------------------------------------------------
    # Managed local computer software CRUD
    # ------------------------------------------------------------------

    def list_software(self) -> list[LocalSoftwareConfig]:
        with self._lock:
            return [a.model_copy(deep=True) for a in self._software.values()]

    def get_software(self, app_id: str) -> LocalSoftwareConfig | None:
        with self._lock:
            app = self._software.get(app_id)
            return app.model_copy(deep=True) if app else None

    def add_software(self, config: LocalSoftwareConfig) -> LocalSoftwareConfig:
        with self._lock:
            if config.id in self._software:
                raise ValueError(f"Software with id '{config.id}' already exists.")
            self._software[config.id] = config.model_copy(deep=True)
            self._save_locked()
            return config.model_copy(deep=True)

    def update_software(
        self, app_id: str, updated: LocalSoftwareConfig
    ) -> LocalSoftwareConfig:
        with self._lock:
            if app_id not in self._software:
                raise KeyError(f"Software '{app_id}' not found.")
            if updated.id != app_id:
                raise ValueError("Software id cannot be changed during update.")
            self._software[app_id] = updated.model_copy(deep=True)
            self._save_locked()
            return updated.model_copy(deep=True)

    def delete_software(self, app_id: str) -> LocalSoftwareConfig:
        with self._lock:
            if app_id not in self._software:
                raise KeyError(f"Software '{app_id}' not found.")
            removed = self._software.pop(app_id)
            self._save_locked()
            return removed

    # ------------------------------------------------------------------
    # Managed AI coding tools CRUD
    # ------------------------------------------------------------------

    def list_ai_tools(self) -> list[AIToolConfig]:
        with self._lock:
            return [t.model_copy(deep=True) for t in self._ai_tools.values()]

    def get_ai_tool(self, tool_id: str) -> AIToolConfig | None:
        with self._lock:
            tool = self._ai_tools.get(tool_id)
            return tool.model_copy(deep=True) if tool else None

    def add_ai_tool(self, config: AIToolConfig) -> AIToolConfig:
        with self._lock:
            if config.id in self._ai_tools:
                raise ValueError(f"AI tool with id '{config.id}' already exists.")
            self._ai_tools[config.id] = config.model_copy(deep=True)
            self._save_locked()
            return config.model_copy(deep=True)

    def update_ai_tool(self, tool_id: str, updated: AIToolConfig) -> AIToolConfig:
        with self._lock:
            if tool_id not in self._ai_tools:
                raise KeyError(f"AI tool '{tool_id}' not found.")
            if updated.id != tool_id:
                raise ValueError("AI tool id cannot be changed during update.")
            self._ai_tools[tool_id] = updated.model_copy(deep=True)
            self._save_locked()
            return updated.model_copy(deep=True)

    def delete_ai_tool(self, tool_id: str) -> AIToolConfig:
        with self._lock:
            if tool_id not in self._ai_tools:
                raise KeyError(f"AI tool '{tool_id}' not found.")
            removed = self._ai_tools.pop(tool_id)
            self._save_locked()
            return removed
