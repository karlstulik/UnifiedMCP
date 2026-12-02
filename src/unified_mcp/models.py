from __future__ import annotations

import re
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

_SLUG_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]*")


def _validate_slug(value: str, label: str) -> str:
    cleaned = value.strip()
    if not _SLUG_RE.fullmatch(cleaned):
        raise ValueError(
            f"{label} id must start with a letter or digit and contain only letters, digits, '-' or '_'."
        )
    return cleaned


def _slugify_name(name: str, fallback: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip().lower()).strip("-_")
    if not slug or not slug[0].isalnum():
        slug = f"{fallback}-{slug}" if slug else fallback
    return slug[:64]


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
    expose_directly: bool = Field(
        default=False,
        description="Expose this server's tools directly in router/Smart Discovery mode",
    )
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
        return _validate_slug(v, "Server")

    @model_validator(mode="after")
    def validate_transport_fields(self) -> "ServerConfig":
        if self.transport == TransportType.STDIO:
            if not self.command or not self.command.strip():
                raise ValueError("stdio transport requires a non-empty 'command'.")
        elif not self.url or not self.url.strip():
            raise ValueError(f"{self.transport.value} transport requires a non-empty 'url'.")
        return self


class ServerCreateRequest(BaseModel):
    """Payload for creating a new downstream MCP server."""

    id: str | None = None
    name: str = Field(..., min_length=1, max_length=120)
    transport: TransportType = Field(default=TransportType.STDIO)
    enabled: bool = Field(default=True)
    expose_directly: bool = Field(
        default=False,
        description="Expose this server's tools directly in router/Smart Discovery mode",
    )
    description: str = Field(default="")
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)

    def to_server_config(self) -> ServerConfig:
        return ServerConfig(
            id=self.id or _slugify_name(self.name, "server"),
            name=self.name.strip(),
            transport=self.transport,
            enabled=self.enabled,
            expose_directly=self.expose_directly,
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
    expose_directly: bool | None = None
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


class LocalSoftwareConfig(BaseModel):
    """Persistent configuration for an installed desktop application exposed via MCP."""

    id: str = Field(..., min_length=1, max_length=64, description="Unique slug identifier")
    name: str = Field(..., min_length=1, max_length=160, description="Display name")
    executable: str = Field(..., min_length=1, description="Executable path or command")
    cli_executable: str | None = Field(
        default=None,
        description="Optional companion CLI executable (e.g. blender.exe, 7z.exe, ffmpeg.exe)",
    )
    default_args: list[str] = Field(default_factory=list)
    cwd: str | None = Field(default=None)
    publisher: str = Field(default="")
    version: str = Field(default="")
    description: str = Field(default="")
    enabled: bool = Field(default=True)
    expose_directly: bool = Field(
        default=False,
        description="Expose this app's tools directly in router/Smart Discovery mode",
    )

    @field_validator("id")
    @classmethod
    def validate_software_id(cls, v: str) -> str:
        return _validate_slug(v, "Software")

    @field_validator("executable")
    @classmethod
    def validate_executable(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Executable path must be non-empty.")
        return cleaned


class LocalSoftwareCreateRequest(BaseModel):
    id: str | None = None
    name: str = Field(..., min_length=1, max_length=160)
    executable: str = Field(..., min_length=1)
    cli_executable: str | None = None
    default_args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    publisher: str = Field(default="")
    version: str = Field(default="")
    description: str = Field(default="")
    enabled: bool = Field(default=True)
    expose_directly: bool = Field(
        default=False,
        description="Expose this app's tools directly in router/Smart Discovery mode",
    )

    def to_software_config(self) -> LocalSoftwareConfig:
        return LocalSoftwareConfig(
            id=self.id or _slugify_name(self.name, "app"),
            name=self.name.strip(),
            executable=self.executable.strip(),
            cli_executable=self.cli_executable.strip() if self.cli_executable else None,
            default_args=self.default_args,
            cwd=self.cwd.strip() if self.cwd else None,
            publisher=self.publisher.strip(),
            version=self.version.strip(),
            description=self.description.strip(),
            enabled=self.enabled,
            expose_directly=self.expose_directly,
        )


class LocalSoftwareUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    executable: str | None = Field(default=None, min_length=1)
    cli_executable: str | None = None
    default_args: list[str] | None = None
    cwd: str | None = None
    publisher: str | None = None
    version: str | None = None
    description: str | None = None
    enabled: bool | None = None
    expose_directly: bool | None = None


AIToolKind = Literal["ide", "cli", "desktop"]
AIToolConfigFormat = Literal["mcpServers", "vscode_mcp", "gemini_settings", "claude_code", "zed"]
AIToolAccessMode = Literal["all", "selected"]
AIToolExposureMode = Literal["flat", "router"]


class AIToolConfig(BaseModel):
    """Persistent configuration for an AI Agent and its assigned software/MCP servers."""

    id: str = Field(..., min_length=1, max_length=64, description="Unique slug identifier")
    name: str = Field(..., min_length=1, max_length=120, description="Display name")
    kind: AIToolKind = Field(default="ide")
    executable: str | None = Field(default=None)
    config_path: str | None = Field(default=None)
    config_format: AIToolConfigFormat = Field(default="mcpServers")
    installed: bool = Field(default=True)
    description: str = Field(default="")
    enabled: bool = Field(default=True)
    expose_directly: bool = Field(
        default=False,
        description="Expose this app's tools directly in router/Smart Discovery mode",
    )
    access_mode: AIToolAccessMode = Field(default="selected")
    tool_exposure: AIToolExposureMode = Field(default="router")
    allowed_servers: list[str] = Field(default_factory=list)
    allowed_software: list[str] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def validate_ai_tool_id(cls, v: str) -> str:
        return _validate_slug(v, "AI tool")


class AIToolCreateRequest(BaseModel):
    id: str | None = None
    name: str = Field(..., min_length=1, max_length=120)
    kind: AIToolKind = Field(default="ide")
    executable: str | None = None
    config_path: str | None = None
    config_format: AIToolConfigFormat = Field(default="mcpServers")
    installed: bool = Field(default=True)
    description: str = Field(default="")
    enabled: bool = Field(default=True)
    expose_directly: bool = Field(
        default=False,
        description="Expose this app's tools directly in router/Smart Discovery mode",
    )
    access_mode: AIToolAccessMode = Field(default="selected")
    tool_exposure: AIToolExposureMode = Field(default="router")
    allowed_servers: list[str] = Field(default_factory=list)
    allowed_software: list[str] = Field(default_factory=list)

    def to_ai_tool_config(self) -> AIToolConfig:
        return AIToolConfig(
            id=self.id or _slugify_name(self.name, "tool"),
            name=self.name.strip(),
            kind=self.kind,
            executable=self.executable.strip() if self.executable else None,
            config_path=self.config_path.strip() if self.config_path else None,
            config_format=self.config_format,
            installed=self.installed,
            description=self.description.strip(),
            enabled=self.enabled,
            access_mode=self.access_mode,
            tool_exposure=self.tool_exposure,
            allowed_servers=list(dict.fromkeys(self.allowed_servers)),
            allowed_software=list(dict.fromkeys(self.allowed_software)),
        )


class AIToolUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    kind: AIToolKind | None = None
    executable: str | None = None
    config_path: str | None = None
    config_format: AIToolConfigFormat | None = None
    installed: bool | None = None
    description: str | None = None
    enabled: bool | None = None
    expose_directly: bool | None = None
    access_mode: AIToolAccessMode | None = None
    tool_exposure: AIToolExposureMode | None = None
    allowed_servers: list[str] | None = None
    allowed_software: list[str] | None = None


class DetectedRuntime(BaseModel):
    name: str
    available: bool
    path: str | None = None


class DetectedServer(BaseModel):
    """A candidate MCP server discovered from existing configs or installed software."""

    id: str
    name: str
    category: Literal["existing_config", "installed_software"]
    source: str  # e.g. "Claude Desktop", "Git", "Google Chrome"
    source_detail: str = ""  # e.g. config file path or detected executable path
    description: str = ""
    transport: TransportType = TransportType.STDIO
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    already_added: bool = False
    runtime_ready: bool = True
    missing_runtime: str | None = None
    needs_configuration: bool = False
    configuration_hint: str = ""

    def to_create_request(self, *, enabled: bool = True) -> ServerCreateRequest:
        return ServerCreateRequest(
            id=self.id,
            name=self.name,
            transport=self.transport,
            enabled=enabled,
            description=self.description,
            command=self.command,
            args=list(self.args),
            env=dict(self.env),
            cwd=self.cwd,
            url=self.url,
            headers=dict(self.headers),
        )


class DetectedComputerApp(BaseModel):
    """An installed application detected directly on the user's computer."""

    id: str
    name: str
    executable: str
    cli_executable: str | None = None
    publisher: str = ""
    version: str = ""
    source: str = "Installed Software"
    already_added: bool = False
    has_native_mcp: bool = False
    mcp_command: str | None = None
    mcp_args: list[str] = Field(default_factory=list)
    is_system_utility: bool = False


class AutoDetectResponse(BaseModel):
    runtimes: list[DetectedRuntime]
    computer_apps: list[DetectedComputerApp] = Field(default_factory=list)
    existing_configs: list[DetectedServer]
    software_suggestions: list[DetectedServer]
    cached: bool = False
    last_scanned_at: str | None = None


class AppSettings(BaseModel):
    """Persistent general application options."""

    start_on_boot: bool = Field(default=False)
    start_minimized: bool = Field(default=False)
    auto_sync_ai_tools: bool = Field(default=True)
    confirm_before_delete: bool = Field(default=True)
    auto_refresh_interval_sec: int = Field(default=0, ge=0, le=3600)


class AppSettingsUpdateRequest(BaseModel):
    """Partial update payload for application options."""

    start_on_boot: bool | None = None
    start_minimized: bool | None = None
    auto_sync_ai_tools: bool | None = None
    confirm_before_delete: bool | None = None
    auto_refresh_interval_sec: int | None = Field(default=None, ge=0, le=3600)


class AppConfigFile(BaseModel):
    version: int = 1
    servers: list[ServerConfig] = Field(default_factory=list)
    software: list[LocalSoftwareConfig] = Field(default_factory=list)
    ai_tools: list[AIToolConfig] = Field(default_factory=list)
    discovery_cache: AutoDetectResponse | None = Field(default=None)
    settings: AppSettings = Field(default_factory=AppSettings)
