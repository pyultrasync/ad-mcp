"""Hermetic stub MCP server over stdio for tests/test_upstream_session.py.

Run as ``sys.executable -I stdio_upstream_stub.py PID_FILE MODE [SCHEMA_FILE [RESULTS_FILE [CALLS_FILE]]]``.
Mode header_mismatch takes TOOLS_FILE LOG_FILE and answers every tools/call with HEADER_MISMATCH.
Modes input_required and input_required_state_only take TOOLS_FILE LOG_FILE and answer every
tools/call input_required.
Mode hang_on_call lists like serve and never answers a tools/call.
Mode serve_tools_controlled takes TOOLS_FILE RESULTS_FILE CALLS_FILE CONTROL_FILE and serves like
serve_tools; each tools/list raises when CONTROL_FILE reads list_raise and never answers when it
reads list_hang; a call to the tool named block is logged on arrival and waits until
CONTROL_FILE reads release.
Synthetic tools only; no network, no credential.
"""

import json
import os
import sys
from pathlib import Path
from typing import Any

import anyio
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError
from mcp.types import (
    HEADER_MISMATCH,
    INTERNAL_ERROR,
    CallToolResult,
    InputRequiredResult,
    ListToolsResult,
    TextContent,
    Tool,
)

# Read before serving: exactly the names the child was given.
_ENV_KEYS = sorted(os.environ)
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
PAGES = {
    None: (("alpha", "beta"), "page-2"),
    "page-2": (("gamma", "env_keys", "crash"), None),
}


async def _on_list_tools(ctx: Any, params: Any) -> ListToolsResult:
    cursor = params.cursor if params else None
    names, nxt = PAGES[cursor]
    return ListToolsResult(
        tools=[Tool(name=n, input_schema=SCHEMA) for n in names], next_cursor=nxt
    )


async def _on_list_schemas(ctx: Any, params: Any) -> ListToolsResult:
    # Mode serve_schemas: sys.argv[3] names a JSON file mapping tool name to input schema.
    schemas = json.loads(Path(sys.argv[3]).read_text(encoding="utf-8"))
    return ListToolsResult(
        tools=[Tool(name=n, input_schema=schemas[n]) for n in sorted(schemas)], next_cursor=None
    )


async def _on_list_tools_file(ctx: Any, params: Any) -> ListToolsResult:
    # Mode serve_tools: sys.argv[3] names a JSON file mapping tool name to its listed fields
    # (inputSchema; optional description, outputSchema, annotations).
    tools = json.loads(Path(sys.argv[3]).read_text(encoding="utf-8"))
    return ListToolsResult(
        tools=[Tool.model_validate({"name": n, **tools[n]}) for n in sorted(tools)],
        next_cursor=None,
    )


def _control() -> str:
    # Mode serve_tools_controlled: sys.argv[6] names the control file, read on every request.
    path = Path(sys.argv[6])
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8").strip()


async def _on_list_controlled(ctx: Any, params: Any) -> ListToolsResult:
    control = _control()
    if control == "list_raise":
        raise MCPError(code=INTERNAL_ERROR, message="stub list refused")
    if control == "list_hang":
        await anyio.sleep_forever()
    return await _on_list_tools_file(ctx, params)


async def _on_call_controlled(ctx: Any, params: Any) -> CallToolResult:
    if params.name != "block":
        return await _on_call_tool(ctx, params)
    # Logged on arrival, so a test can see the call is in flight before it releases it.
    with Path(sys.argv[5]).open("a", encoding="utf-8") as log:  # noqa: ASYNC230
        log.write(params.name + "\n")
    while _control() != "release":
        await anyio.sleep(0.02)
    return CallToolResult(content=[TextContent(type="text", text="block")], is_error=False)


async def _hang_list(ctx: Any, params: Any) -> ListToolsResult:
    await anyio.sleep_forever()


async def _hang_call(ctx: Any, params: Any) -> CallToolResult:
    # Mode hang_on_call: lists like serve, then never answers a tools/call.
    await anyio.sleep_forever()


_MISMATCH_TEXT = "synthetic header mismatch 8675309"


def _log_line(text: str) -> None:
    # Mode header_mismatch: sys.argv[4] gets one line per protocol request.
    with Path(sys.argv[4]).open("a", encoding="utf-8") as log:
        log.write(text + "\n")


async def _on_list_logged(ctx: Any, params: Any) -> ListToolsResult:
    _log_line("tools/list")
    return await _on_list_tools_file(ctx, params)


_INPUT_REQUIRED_TEXT = "synthetic input required 8675309"


async def _on_call_input_required(ctx: Any, params: Any) -> InputRequiredResult:
    # Mode input_required: an elicitation request plus state, both carrying the marker.
    _log_line("tools/call " + params.name)
    return InputRequiredResult.model_validate(
        {
            "inputRequests": {
                "q": {
                    "method": "elicitation/create",
                    "params": {
                        "mode": "form",
                        "message": _INPUT_REQUIRED_TEXT,
                        "requestedSchema": {"type": "object", "properties": {}},
                    },
                }
            },
            "requestState": _INPUT_REQUIRED_TEXT,
        }
    )


async def _on_call_input_required_state_only(ctx: Any, params: Any) -> InputRequiredResult:
    # Mode input_required_state_only: state only, the variant the SDK driver retries with backoff.
    _log_line("tools/call " + params.name)
    return InputRequiredResult(request_state=_INPUT_REQUIRED_TEXT)


async def _on_call_mismatch(ctx: Any, params: Any) -> CallToolResult:
    _log_line("tools/call " + params.name)
    raise MCPError(code=HEADER_MISMATCH, message=_MISMATCH_TEXT)


def _scripted(name: str) -> dict[str, Any] | None:
    # serve_schemas only: optional sys.argv[4] names a JSON file mapping tool name to the
    # {"content": [...], "structuredContent": ..., "isError": <optional bool>} result to
    # return; read on every call.
    if len(sys.argv) < 5:
        return None
    return json.loads(Path(sys.argv[4]).read_text(encoding="utf-8")).get(name)


async def _on_call_tool(ctx: Any, params: Any) -> CallToolResult:
    # serve_tools and serve_tools_controlled only: optional sys.argv[5] names a file that gets
    # one line per call's tool name.
    if sys.argv[2] in ("serve_tools", "serve_tools_controlled") and len(sys.argv) >= 6:
        with Path(sys.argv[5]).open("a", encoding="utf-8") as log:  # noqa: ASYNC230
            log.write(params.name + "\n")
    if params.name == "crash":
        os._exit(3)
    scripted = _scripted(params.name)
    if scripted is not None:
        return CallToolResult.model_validate({"isError": False, **scripted})
    if params.name == "env_keys":
        data: dict[str, Any] = {"keys": _ENV_KEYS}
    else:
        data = {"n": (params.arguments or {}).get("n")}
    return CallToolResult(
        content=[TextContent(type="text", text=params.name)],
        structured_content=data,
        is_error=False,
    )


async def _serve(list_handler: Any, call_handler: Any = _on_call_tool) -> None:
    server = Server("stdio-upstream-stub", on_list_tools=list_handler, on_call_tool=call_handler)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def _error_every_request() -> None:
    for line in sys.stdin:
        message = json.loads(line)
        if "id" in message:
            reply = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32600, "message": "stub refuses"},
            }
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


def _exit_during_init() -> None:
    sys.stdin.readline()
    sys.exit(3)


MODES = {
    "serve": lambda: anyio.run(_serve, _on_list_tools),
    "serve_schemas": lambda: anyio.run(_serve, _on_list_schemas),
    "serve_tools": lambda: anyio.run(_serve, _on_list_tools_file),
    "serve_tools_controlled": lambda: anyio.run(_serve, _on_list_controlled, _on_call_controlled),
    "header_mismatch": lambda: anyio.run(_serve, _on_list_logged, _on_call_mismatch),
    "input_required": lambda: anyio.run(_serve, _on_list_logged, _on_call_input_required),
    "input_required_state_only": lambda: anyio.run(
        _serve, _on_list_logged, _on_call_input_required_state_only
    ),
    "hang_on_list": lambda: anyio.run(_serve, _hang_list),
    "hang_on_call": lambda: anyio.run(_serve, _on_list_tools, _hang_call),
    "init_error": _error_every_request,
    "exit_during_init": _exit_during_init,
    "exit_before_init": lambda: sys.exit(3),
}

if __name__ == "__main__":
    Path(sys.argv[1]).write_text(str(os.getpid()), encoding="utf-8")
    MODES[sys.argv[2]]()
