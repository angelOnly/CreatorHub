"""独立 stdio MCP 桥接，仅使用个人 API Key 调用工作台白名单查询。"""
from __future__ import annotations

import asyncio
import json
import os
from urllib.parse import urlsplit

import httpx

ALLOWED_TOOLS = frozenset({
    "list_accounts",
    "list_tasks",
    "get_task",
    "get_metrics",
    "get_risk_events",
    "list_media_transcripts",
    "get_media_transcript",
    "get_research_context",
    "list_research_items",
    "get_research_item",
    "get_research_media",
})


def validate_base(value: str) -> str:
    value = value.rstrip("/")
    parsed = urlsplit(value)
    if (not parsed.hostname or parsed.scheme not in {"http", "https"} or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
        raise ValueError("CREATORHUB_URL 须为工作台根地址，不含路径或凭据")
    parsed.port  # Validate malformed ports before creating a client.
    return value


async def local_request(base: str, method: str, path: str, arguments=None):
    try:
        token = os.environ.get("CREATORHUB_API_KEY", "").strip()
        if not token:
            raise ValueError("请在工作台设置中创建个人 API Key，设置 CREATORHUB_API_KEY")
        async with httpx.AsyncClient(base_url=validate_base(base), timeout=20,
                                     headers={"Authorization": "Bearer " + token},
                                     follow_redirects=False, trust_env=False) as client:
            response = await client.request(method, path, json=arguments)
        if response.status_code != 200:
            raise ValueError(f"CreatorHub 返回 HTTP {response.status_code}；检查工作台地址、CREATORHUB_API_KEY 和工具参数")
        return response.json()
    except httpx.HTTPError as exc:
        raise ValueError("连接 CreatorHub 失败，请检查 CREATORHUB_URL 和工作台服务") from exc


def build_server(base: str):
    import mcp.types as types
    from mcp.server.lowlevel import Server

    base = validate_base(base)
    server = Server("creatorhub-readonly")

    @server.list_tools()
    async def list_tools():
        definitions = await local_request(base, "GET", "/api/agent/tools")
        return [types.Tool(name=tool["name"], description=tool["description"],
                           inputSchema=tool["inputSchema"],
                           annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                                             idempotentHint=True, openWorldHint=False))
                for tool in definitions if tool["name"] in ALLOWED_TOOLS]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        if name not in ALLOWED_TOOLS:
            raise ValueError("MCP 仅开放业务查询工具")
        result = await local_request(base, "POST", "/api/agent/tools/" + name, arguments)
        return [types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]

    return server


async def serve():
    from mcp.server.stdio import stdio_server

    server = build_server(os.environ.get("CREATORHUB_URL", "http://127.0.0.1:18766"))
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(serve())
