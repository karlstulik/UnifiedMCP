from __future__ import annotations

import json
import threading
from pathlib import Path

from unified_mcp.models import AppConfigFile, ServerConfig


class ConfigStore:
    """Thread-safe JSON persistence for downstream MCP server configurations."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        self._lock = threading.RLock()
        self._servers: dict[str, ServerConfig] = {}
        self.load()

    def load(self) -> list[ServerConfig]:
        with self._lock:
            if not self.path.exists():
                self._servers = {}
                return []
            raw = self.path.read_text(encoding="utf-8")
            if not raw.strip():
                self._servers = {}
                return []
            data = json.loads(raw)
            parsed = AppConfigFile.model_validate(data)
            self._servers = {s.id: s for s in parsed.servers}
            return list(self._servers.values())

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = AppConfigFile(servers=list(self._servers.values()))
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
