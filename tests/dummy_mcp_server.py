"""Minimal stdio MCP server used by automated tests."""

from __future__ import annotations

import asyncio
from typing import Any

import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


async def handle_list_tools(
    ctx: Any, params: types.PaginatedRequestParams | None
) -> types.ListToolsResult:
    return types.ListToolsResult(
        tools=[
            types.Tool(
                name="add",
                description="Add two numbers.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "a": {"type": "number"},
                        "b": {"type": "number"},
                    },
                    "required": ["a", "b"],
                },
            ),
            types.Tool(
                name="echo",
                description="Echo text back.",
                input_schema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            ),
        ]
    )


async def handle_call_tool(
    ctx: Any, params: types.CallToolRequestParams
) -> types.CallToolResult:
    args = params.arguments or {}
    if params.name == "add":
        total = args["a"] + args["b"]
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=str(total))]
        )
    if params.name == "echo":
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=str(args.get("text", "")))]
        )
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=f"Unknown tool: {params.name}")],
        is_error=True,
    )


async def handle_list_resources(
    ctx: Any, params: types.PaginatedRequestParams | None
) -> types.ListResourcesResult:
    return types.ListResourcesResult(
        resources=[
            types.Resource(
                uri="demo://greeting",
                name="greeting",
                description="A friendly greeting resource.",
                mime_type="text/plain",
            )
        ]
    )


async def handle_read_resource(
    ctx: Any, params: types.ReadResourceRequestParams
) -> types.ReadResourceResult:
    if str(params.uri) == "demo://greeting":
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri="demo://greeting",
                    mime_type="text/plain",
                    text="Hello from dummy MCP server!",
                )
            ]
        )
    raise ValueError(f"Unknown resource: {params.uri}")


async def handle_list_prompts(
    ctx: Any, params: types.PaginatedRequestParams | None
) -> types.ListPromptsResult:
    return types.ListPromptsResult(
        prompts=[
            types.Prompt(
                name="welcome",
                description="Generate a welcome message.",
                arguments=[
                    types.PromptArgument(
                        name="user",
                        description="Name of the user",
                        required=True,
                    )
                ],
            )
        ]
    )


async def handle_get_prompt(
    ctx: Any, params: types.GetPromptRequestParams
) -> types.GetPromptResult:
    if params.name == "welcome":
        user = (params.arguments or {}).get("user", "world")
        return types.GetPromptResult(
            description="Welcome prompt",
            messages=[
                types.PromptMessage(
                    role="user",
                    content=types.TextContent(type="text", text=f"Welcome, {user}!"),
                )
            ],
        )
    raise ValueError(f"Unknown prompt: {params.name}")


async def main() -> None:
    server = Server(
        name="dummy-mcp",
        version="0.1.0",
        on_list_tools=handle_list_tools,
        on_call_tool=handle_call_tool,
        on_list_resources=handle_list_resources,
        on_read_resource=handle_read_resource,
        on_list_prompts=handle_list_prompts,
        on_get_prompt=handle_get_prompt,
    )
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
