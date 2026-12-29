"""Serve one written invented database over MCP stdio with one read-only query tool.

The written file is a SQL load script, not a SQLite file: it is read once into an in-memory
SQLite database and never opened again. An engine authorizer refuses everything but reads;
the SQL text is never matched against words.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

from mcp.server import Server, ServerRequestContext
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
    ToolAnnotations,
)

from ad_mcp import mcp_server

MAX_ROWS = 1000
MAX_SECONDS = 5.0
_READ_ACTIONS = frozenset(
    {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
)
_TOOL = Tool(
    name="query",
    description=(
        "Run one read-only SELECT in the SQLite dialect and return its columns and rows. "
        "`SELECT sql FROM sqlite_master` gives the tables. "
        f"More than {MAX_ROWS} rows or more than {MAX_SECONDS:g} seconds is an error."
    ),
    input_schema={
        "type": "object",
        "properties": {"sql": {"type": "string"}},
        "required": ["sql"],
        "additionalProperties": False,
    },
    # A cell is never bytes or a boolean: SQLite has no boolean and a BLOB fails the query.
    output_schema={
        "type": "object",
        "properties": {
            "columns": {"type": "array", "items": {"type": "string"}},
            "rows": {
                "type": "array",
                "items": {"type": "array", "items": {"type": ["null", "number", "string"]}},
            },
        },
        "required": ["columns", "rows"],
        "additionalProperties": False,
    },
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
)


def serve(path: Path) -> None:
    """Load the script at ``path`` and serve it over stdio until the client disconnects."""
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.executescript(path.read_text(encoding="utf-8"))
    connection.set_authorizer(
        lambda action, *_: sqlite3.SQLITE_OK if action in _READ_ACTIONS else sqlite3.SQLITE_DENY
    )

    def query(sql: str) -> CallToolResult:
        deadline = time.monotonic() + MAX_SECONDS
        connection.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
        cursor = connection.execute(sql)
        rows = cursor.fetchmany(MAX_ROWS + 1)
        if len(rows) > MAX_ROWS:
            raise ValueError(f"more than {MAX_ROWS} rows; aggregate or add a LIMIT")
        payload = {"columns": [column[0] for column in cursor.description], "rows": rows}
        text = json.dumps(payload, allow_nan=False)
        return CallToolResult(
            content=[TextContent(type="text", text=text)], structured_content=json.loads(text)
        )

    async def list_tools(
        ctx: ServerRequestContext, params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(tools=[_TOOL])

    async def call_tool(
        ctx: ServerRequestContext, params: CallToolRequestParams
    ) -> CallToolResult:
        try:
            if params.name != _TOOL.name:
                raise ValueError(f"unknown tool: {params.name}")
            return query((params.arguments or {})["sql"])
        except Exception as error:  # noqa: BLE001 - every failure is an error result
            text = f"{type(error).__name__}: {error}"
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                text = f"query stopped after {MAX_SECONDS:g} seconds"
            return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)

    server = Server("invented-database", on_list_tools=list_tools, on_call_tool=call_tool)
    asyncio.run(mcp_server._run_stdio(server))
