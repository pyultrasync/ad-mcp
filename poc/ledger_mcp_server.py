"""Minimal stdio MCP server exposing the synthetic ledger tools through ad-mcp's Gateway.

POC only (condition A, direct tool calls). Every call goes through gateway.Gateway.call, so
tool_call / refusal events land in the same execution record as condition B's. Speaks
newline-delimited JSON-RPC 2.0: initialize, tools/list, tools/call.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixture_override

from ad_mcp import catalog, synthetic_tools
from ad_mcp.gateway import Capability, Gateway, Refused

fixture_override.apply()

TASK_ID = os.environ.get("POC_TASK_ID", "poc-task")
SESSION_ID = os.environ.get("POC_SESSION_ID", "poc-session")

_catalog = catalog.build_catalog()
_gateway: Gateway | None = None
_capability = Capability(
    execution_id=str(uuid.uuid4()),
    allowed_tools={key: entry.schema_sha256 for key, entry in _catalog.items()},
    allowed_effects=frozenset({"read_only"}),
    deadline=time.monotonic() + 600,
)


def _tool_list() -> list[dict]:
    return [
        {"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]}
        for t in synthetic_tools.TOOLS.values()
    ]


def _call(name: str, args: dict) -> dict:
    try:
        result = _gateway.call(_capability, f"{synthetic_tools.SERVER_NAME}/{name}", args)
    except Refused as refused:
        return {
            "content": [{"type": "text", "text": f"refused: {refused.reason}"}],
            "isError": True,
        }
    except LookupError as error:  # the tool itself raised; report it as an MCP tool error
        text = f"{type(error).__name__}: {error}"
        return {"content": [{"type": "text", "text": text}], "isError": True}
    return {"content": [{"type": "text", "text": json.dumps(result)}], "isError": False}


def _handle(msg: dict) -> dict | None:
    method, params = msg.get("method"), msg.get("params") or {}
    if "id" not in msg:
        return None  # notification
    if method == "initialize":
        result = {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ledger", "version": "0.0.1"},
        }
    elif method == "tools/list":
        result = {"tools": _tool_list()}
    elif method == "tools/call":
        result = _call(params["name"], params.get("arguments") or {})
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": method}}
    return {"jsonrpc": "2.0", "id": msg["id"], "result": result}


def main() -> None:
    global _gateway
    record = os.environ.get("POC_RECORD_PATH")
    if not record:
        sys.exit("ledger_mcp_server: POC_RECORD_PATH is not set")
    _gateway = Gateway(_catalog, Path(record), SESSION_ID, TASK_ID, "local")
    for line in sys.stdin:
        if not line.strip():
            continue
        reply = _handle(json.loads(line))
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
