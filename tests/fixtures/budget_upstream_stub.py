"""Hermetic invented stdio upstream for tests/test_upstream_call_count_budget.py and the
later upstream timing harness.

Run as ``sys.executable -I budget_upstream_stub.py LOG_FILE``.
Appends one line per request it receives: ``tools/list`` or ``tools/call NAME``.
Invented read-only tools only; no network, no credential.
"""

import sys
from pathlib import Path
from typing import Any

import anyio
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

TOOLS: dict[str, dict] = {
    "count_widgets": {"type": "object", "properties": {"n": {"type": "integer"}}},
    "find_widget": {
        "type": "object",
        "properties": {"code": {"type": "string", "pattern": "^W[0-9]{3}$"}},
    },
}


def _log(line: str) -> None:
    with Path(sys.argv[1]).open("a", encoding="utf-8") as log:
        log.write(line + "\n")


async def _on_list_tools(ctx: Any, params: Any) -> ListToolsResult:
    _log("tools/list")
    return ListToolsResult(
        tools=[
            Tool(
                name=n,
                description="an invented widget tool",
                input_schema=s,
                annotations={"readOnlyHint": True},
            )
            for n, s in TOOLS.items()
        ]
    )


async def _on_call_tool(ctx: Any, params: Any) -> CallToolResult:
    _log("tools/call " + params.name)
    return CallToolResult(
        content=[TextContent(type="text", text=params.name)],
        structured_content={"tool": params.name},
        is_error=False,
    )


async def _serve() -> None:
    server = Server(
        "budget-upstream-stub", on_list_tools=_on_list_tools, on_call_tool=_on_call_tool
    )
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    anyio.run(_serve)
