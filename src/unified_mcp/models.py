from __future__ import annotations

import re
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class TransportType(str, Enum):
    STDIO = "stdio"
    STREAMABLE_HTTP = "streamable_http"
    SSE = "sse"


class ServerConfig(BaseModel):
    """Persistent configuration for a downstream MCP server."""

    id: str = Field(..., min_length=1, max_length=64, description="Unique slug identifier")
    name: str = Field(..., min_length=1, max_length=120, description="Display name")
    transport: TransportType = Field(default=TransportType.STDIO)
    enabled: bool = Field(default=True)
    description: str = Field(default="")

    # stdio transport fields
    command: str | None = Field(default=None)
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = Field(default=None)

    # HTTP / SSE transport fields
    url: str | None = Field(default=None)
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def validate_id(cls, v: str) -> str:
        cleaned = v.strip()
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", cleaned):
            raise ValueError(
                "Server id must start with a letter or digit and contain only letters, digits, '-' or '_'."
            )
        return cleaned

    @model_validator(mode="after")
    def validate_transport_fields(self) -> "ServerConfig":
        if self.transport == TransportType.STDIO:
            if not self.command or not self.command.strip():
                raise ValueError("stdio transport requires a non-empty 'command'.")
        else:
            if not self.url or not self.url.strip():
                raise ValueError(f"{self.transport.value} transport requires a non-empty 'url'.")
        return self


class ServerCreateRequest(BaseModel):
    """Payload for creating a new downstream MCP server."""

    id: str | None = None
    name: str = Field(..., min_length=1, max_length=120)
    transport: TransportType = Field(default=TransportType.STDIO)
    enabled: bool = Field(default=True)
    description: str = Field(default="")
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)

    def to_server_config(self) -> ServerConfig:
        server_id = self.id
        if not server_id:
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", self.name.strip().lower()).strip("-_")
            server_id = slug or "server"
        return ServerConfig(
            id=server_id,
            name=self.name.strip(),
            transport=self.transport,
            enabled=self.enabled,
            description=self.description.strip(),
            command=self.command.strip() if self.command else None,
            args=self.args,
            env=self.env,
            cwd=self.cwd.strip() if self.cwd else None,
            url=self.url.strip() if self.url else None,
            headers=self.headers,
        )


class ServerUpdateRequest(BaseModel):
    """Payload for updating an existing downstream MCP server."""

    name: str | None = Field(default=None, min_length=1, max_length=120)
    transport: TransportType | None = None
    enabled: bool | None = None
    description: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] | None = None


class ToolSummary(BaseModel):
    name: str
    unified_name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)


class ResourceSummary(BaseModel):
    uri: str
    name: str = ""
    description: str = ""
    mime_type: str | None = None


class PromptSummary(BaseModel):
    name: str
    unified_name: str
    description: str = ""
    arguments: list[dict[str, Any]] = Field(default_factory=list)


ServerStatus = Literal["disabled", "disconnected", "connecting", "connected", "error"]


class ServerStateResponse(BaseModel):
    config: ServerConfig
    status: ServerStatus
    error: str | None = None
    last_connected_at: str | None = None
    tools: list[ToolSummary] = Field(default_factory=list)
    resources: list[ResourceSummary] = Field(default_factory=list)
    prompts: list[PromptSummary] = Field(default_factory=list)


class AppConfigFile(BaseModel):
    version: int = 1
    servers: list[ServerConfig] = Field(default_factory=list)
