from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from unified_mcp.models import (
    AIToolConfig,
    AppConfigFile,
    AppSettings,
    AppSettingsUpdateRequest,
    AutoDetectResponse,
    LocalSoftwareConfig,
    ServerConfig,
)

TModel = TypeVar("TModel", bound=BaseModel)


class ConfigStore:
    """Thread-safe JSON persistence for downstream MCP servers, local software, and AI agents."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        self._lock = threading.RLock()
        self._servers: dict[str, ServerConfig] = {}
        self._software: dict[str, LocalSoftwareConfig] = {}
        self._ai_tools: dict[str, AIToolConfig] = {}
        self._discovery_cache: AutoDetectResponse | None = None
        self._settings: AppSettings = AppSettings()
        self.load()

    def load(self) -> list[ServerConfig]:
        with self._lock:
            if not self.path.exists():
                self._servers = {}
                self._software = {}
                self._ai_tools = {}
                self._discovery_cache = None
                self._settings = AppSettings()
                return []
            raw = self.path.read_text(encoding="utf-8")
            if not raw.strip():
                self._servers = {}
                self._software = {}
                self._ai_tools = {}
                self._discovery_cache = None
                self._settings = AppSettings()
                return []
            parsed = AppConfigFile.model_validate(json.loads(raw))
            self._servers = {s.id: s for s in parsed.servers}
            self._software = {a.id: a for a in parsed.software}
            self._ai_tools = {t.id: t for t in parsed.ai_tools}
            self._discovery_cache = (
                parsed.discovery_cache.model_copy(deep=True)
                if parsed.discovery_cache is not None
                else None
            )
            self._settings = parsed.settings.model_copy(deep=True)
            return list(self._servers.values())

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = AppConfigFile(
            servers=list(self._servers.values()),
            software=list(self._software.values()),
            ai_tools=list(self._ai_tools.values()),
            discovery_cache=(
                self._discovery_cache.model_copy(deep=True)
                if self._discovery_cache is not None
                else None
            ),
            settings=self._settings.model_copy(deep=True),
        )
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(payload.model_dump(mode="json"), indent=2) + "\n",
            encoding="utf-8",
        )
        tmp_path.replace(self.path)

    # ------------------------------------------------------------------
    # Generic CRUD helpers
    # ------------------------------------------------------------------

    def _list(self, store: dict[str, TModel]) -> list[TModel]:
        with self._lock:
            return [item.model_copy(deep=True) for item in store.values()]

    def _get(self, store: dict[str, TModel], item_id: str) -> TModel | None:
        with self._lock:
            item = store.get(item_id)
            return item.model_copy(deep=True) if item else None

    def _add(self, store: dict[str, TModel], config: TModel, label: str) -> TModel:
        item_id = getattr(config, "id")
        with self._lock:
            if item_id in store:
                raise ValueError(f"{label} with id '{item_id}' already exists.")
            store[item_id] = config.model_copy(deep=True)
            self._save_locked()
            return config.model_copy(deep=True)

    def _update(
        self, store: dict[str, TModel], item_id: str, updated: TModel, label: str
    ) -> TModel:
        with self._lock:
            if item_id not in store:
                raise KeyError(f"{label} '{item_id}' not found.")
            if getattr(updated, "id") != item_id:
                raise ValueError(f"{label} id cannot be changed during update.")
            store[item_id] = updated.model_copy(deep=True)
            self._save_locked()
            return updated.model_copy(deep=True)

    def _delete(self, store: dict[str, TModel], item_id: str, label: str) -> TModel:
        with self._lock:
            if item_id not in store:
                raise KeyError(f"{label} '{item_id}' not found.")
            removed = store.pop(item_id)
            self._save_locked()
            return removed

    # ------------------------------------------------------------------
    # Downstream MCP servers
    # ------------------------------------------------------------------

    def list_servers(self) -> list[ServerConfig]:
        return self._list(self._servers)

    def get_server(self, server_id: str) -> ServerConfig | None:
        return self._get(self._servers, server_id)

    def add_server(self, config: ServerConfig) -> ServerConfig:
        return self._add(self._servers, config, "Server")

    def update_server(self, server_id: str, updated: ServerConfig) -> ServerConfig:
        return self._update(self._servers, server_id, updated, "Server")

    def delete_server(self, server_id: str) -> ServerConfig:
        return self._delete(self._servers, server_id, "Server")

    # ------------------------------------------------------------------
    # Managed local computer software
    # ------------------------------------------------------------------

    def list_software(self) -> list[LocalSoftwareConfig]:
        return self._list(self._software)

    def get_software(self, app_id: str) -> LocalSoftwareConfig | None:
        return self._get(self._software, app_id)

    def add_software(self, config: LocalSoftwareConfig) -> LocalSoftwareConfig:
        return self._add(self._software, config, "Software")

    def update_software(
        self, app_id: str, updated: LocalSoftwareConfig
    ) -> LocalSoftwareConfig:
        return self._update(self._software, app_id, updated, "Software")

    def delete_software(self, app_id: str) -> LocalSoftwareConfig:
        return self._delete(self._software, app_id, "Software")

    # ------------------------------------------------------------------
    # Managed AI agents
    # ------------------------------------------------------------------

    def list_ai_tools(self) -> list[AIToolConfig]:
        return self._list(self._ai_tools)

    def get_ai_tool(self, tool_id: str) -> AIToolConfig | None:
        return self._get(self._ai_tools, tool_id)

    def add_ai_tool(self, config: AIToolConfig) -> AIToolConfig:
        return self._add(self._ai_tools, config, "AI tool")

    def update_ai_tool(self, tool_id: str, updated: AIToolConfig) -> AIToolConfig:
        return self._update(self._ai_tools, tool_id, updated, "AI tool")

    def delete_ai_tool(self, tool_id: str) -> AIToolConfig:
        return self._delete(self._ai_tools, tool_id, "AI tool")

    # ------------------------------------------------------------------
    # Discovered software cache
    # ------------------------------------------------------------------

    def get_discovery_cache(self) -> AutoDetectResponse | None:
        """Return a copy of the stored software discovery list, if any."""
        with self._lock:
            return (
                self._discovery_cache.model_copy(deep=True)
                if self._discovery_cache is not None
                else None
            )

    def set_discovery_cache(self, cache: AutoDetectResponse) -> AutoDetectResponse:
        """Persist the discovered software list to disk."""
        with self._lock:
            self._discovery_cache = cache.model_copy(deep=True)
            self._save_locked()
            return self._discovery_cache.model_copy(deep=True)

    def clear_discovery_cache(self) -> None:
        """Clear the stored discovery list."""
        with self._lock:
            if self._discovery_cache is not None:
                self._discovery_cache = None
                self._save_locked()

    # ------------------------------------------------------------------
    # General application settings
    # ------------------------------------------------------------------

    def get_settings(self) -> AppSettings:
        """Return a copy of the stored application settings."""
        with self._lock:
            return self._settings.model_copy(deep=True)

    def update_settings(self, update: AppSettingsUpdateRequest | AppSettings) -> AppSettings:
        """Merge partial updates (or replace settings) and persist to disk."""
        with self._lock:
            if isinstance(update, AppSettings):
                self._settings = update.model_copy(deep=True)
            else:
                patch = update.model_dump(exclude_none=True)
                self._settings = self._settings.model_copy(update=patch)
            self._save_locked()
            return self._settings.model_copy(deep=True)
