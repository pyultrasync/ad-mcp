"""Hermetic invented stdio upstream for tests/test_concurrent_upstream_startup.py.

Run as ``sys.executable -I rendezvous_upstream_stub.py MARKER_DIR SELF PEER WAIT_S``.
Before serving, it creates the empty file MARKER_DIR/SELF and, unless PEER is SELF, waits up to
WAIT_S seconds for MARKER_DIR/PEER; if that is still absent it exits 3 without reading stdin.
Invented tools only; no network, no credential.
"""

import sys
import time
from pathlib import Path
from typing import Any

import anyio
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

_POLL_S = 0.02


def _rendezvous(marker_dir: Path, own: str, peer: str, wait_s: float) -> None:
    (marker_dir / own).touch()
    if peer == own:
        return
    deadline = time.monotonic() + wait_s
    while not (marker_dir / peer).exists():
        if time.monotonic() >= deadline:
            sys.exit(3)
        time.sleep(_POLL_S)


async def _on_list_tools(ctx: Any, params: Any) -> ListToolsResult:
    return ListToolsResult(
        tools=[
            Tool(
                name="probe",
                description="an invented rendezvous probe",
                input_schema={"type": "object", "properties": {"n": {"type": "integer"}}},
                annotations={"readOnlyHint": True},
            )
        ]
    )


async def _on_call_tool(ctx: Any, params: Any) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=params.name)], is_error=False)


async def _serve() -> None:
    server = Server(
        "rendezvous-upstream-stub", on_list_tools=_on_list_tools, on_call_tool=_on_call_tool
    )
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    _rendezvous(Path(sys.argv[1]), sys.argv[2], sys.argv[3], float(sys.argv[4]))
    anyio.run(_serve)
