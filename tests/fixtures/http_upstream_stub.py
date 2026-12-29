"""Hermetic stub MCP server over Streamable HTTP.

Run as ``sys.executable -I http_upstream_stub.py PORT_FILE TOOLS_FILE [LOG_FILE]``; with
LOG_FILE every tools/call answers HEADER_MISMATCH.
Synthetic tools only; binds 127.0.0.1 only.
"""

import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

import uvicorn
from mcp.server import Server
from mcp.shared.exceptions import MCPError
from mcp.types import HEADER_MISMATCH, CallToolResult, ListToolsResult, TextContent, Tool

_MISMATCH_TEXT = "synthetic header mismatch 8675309"


def _log_line(text: str) -> None:
    # Optional sys.argv[3] LOG_FILE: one line per protocol request, and every call answers
    # HEADER_MISMATCH.
    with Path(sys.argv[3]).open("a", encoding="utf-8") as log:
        log.write(text + "\n")


async def _on_list_tools(ctx: Any, params: Any) -> ListToolsResult:
    if len(sys.argv) >= 4:
        _log_line("tools/list")
    # TOOLS_FILE is a JSON object mapping tool name to its listed fields
    # (inputSchema; optional description, outputSchema, annotations).
    tools = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
    return ListToolsResult(
        tools=[Tool.model_validate({"name": n, **tools[n]}) for n in sorted(tools)],
        next_cursor=None,
    )


async def _on_call_tool(ctx: Any, params: Any) -> CallToolResult:
    if len(sys.argv) >= 4:
        _log_line("tools/call " + params.name)
        raise MCPError(code=HEADER_MISMATCH, message=_MISMATCH_TEXT)
    return CallToolResult(
        content=[TextContent(type="text", text=params.name)],
        structured_content={"n": (params.arguments or {}).get("n")},
        is_error=False,
    )


def main() -> None:
    server = Server("http-upstream-stub", on_list_tools=_on_list_tools, on_call_tool=_on_call_tool)
    app = server.streamable_http_app(host="127.0.0.1")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    # Listening before the port file appears; the replace keeps a reader from a partial port.
    port_file = sys.argv[1]
    Path(port_file + ".tmp").write_text(str(sock.getsockname()[1]), encoding="utf-8")
    os.replace(port_file + ".tmp", port_file)
    uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on")).run(sockets=[sock])


if __name__ == "__main__":
    main()
