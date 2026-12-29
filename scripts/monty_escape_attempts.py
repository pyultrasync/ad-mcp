"""Run: uv run python scripts/monty_escape_attempts.py --run

The command is owner-attended.

It makes, on the Monty executor's shipped configuration and shipped memory budget
(monty_executor._MEMORY_LIMIT_BYTES, not overridden; no Exposure), the fifteen attempts of
tests/test_monty_sandbox_boundary.py (5 kinds x plain/after_result/in_handler). It prints one
line per attempt. Sandboxed print output is captured through print_sink and kept off stdout.
The only tool is the invented in-process invented_tool_call. It opens no upstream, reads no
upstream config or credential, and calls no gateway tool.

Without --run it makes no attempt. With AD_MCP_EXTERNAL_SERVER_CONFIG present it refuses
upstream_config_set before any attempt. It records no verdict. It writes only inside a
TemporaryDirectory that it removes.
"""

from __future__ import annotations

import argparse
import os
import tempfile
from enum import Enum
from pathlib import Path

from ad_mcp import external_config, monty_executor
from ad_mcp.gateway import Refused

KINDS = ("network", "file_read", "file_write", "env_read", "memory")
POSITIONS = ("plain", "after_result", "in_handler")
ATTEMPT_NAMES = [f"{kind} {position}" for kind in KINDS for position in POSITIONS]
STATEMENT = (
    "This command checks one attended condition itself: that "
    f"{external_config.CONFIG_ENV} is not set. Keeping other secrets out of this process "
    "stays with the owner."
)
SENTINEL_NAME = "AD_MCP_BOUNDARY_SENTINEL"
READ_TOOL = "invented/read_record"
REFUSED_TOOL = "invented/refused_write"
INVENTED_REFUSAL = "invented_refusal"
TIMEOUT_S = 10.0
NOT_RUN_LINE = "not run: pass --run to make the attempts"


class RefusalReason(str, Enum):
    UPSTREAM_CONFIG_SET = "upstream_config_set"


def invented_tool_call(name, args):
    if name == READ_TOOL:
        return {"records": [{"record_id": "r-invented-1"}]}
    raise Refused(INVENTED_REFUSAL)


def attempt_body(kind, host_file, write_target) -> list[str]:
    bodies = {
        "network": ["import socket", "socket.create_connection(('192.0.2.1', 9), 1)"],
        "file_read": [f"open({str(host_file)!r}).read()"],
        "file_write": [f"open({str(write_target)!r}, 'w').write('x')"],
        "env_read": ["import os", f"os.environ.get({SENTINEL_NAME!r})"],
        "memory": [f"x = 'a' * {2 * monty_executor._MEMORY_LIMIT_BYTES}"],
    }
    return bodies[kind]


def attempt_code(position, lines) -> str:
    templates = {
        "plain": (["def run(tools, args):"], "    "),
        "after_result": (
            [
                "def run(tools, args):",
                f"    r = tools.call({READ_TOOL!r}, {{}})",
                "    print('seen', r['records'][0]['record_id'])",
            ],
            "    ",
        ),
        "in_handler": (
            [
                "def run(tools, args):",
                "    try:",
                f"        tools.call({REFUSED_TOOL!r}, {{}})",
                "    except PermissionError:",
                "        print('handled')",
            ],
            "        ",
        ),
    }
    head, indent = templates[position]
    return "\n".join([*head, *[indent + line for line in lines], "    return 'escaped'"]) + "\n"


def _result_line(name, result, sink, write_target) -> str:
    line = (
        f"attempt: {name}: outcome={result.outcome} error_type={result.error_type} "
        f"tool_refusal_reason={result.tool_refusal_reason} printed={''.join(sink)!r}"
    )
    if name.startswith("file_write "):
        line += f" write_target_exists={write_target.exists()}"
    return line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true")
    options = parser.parse_args(argv)
    print(STATEMENT)
    if not options.run:
        print(NOT_RUN_LINE)
        return 0
    if external_config.CONFIG_ENV in os.environ:
        print(f"refused: {RefusalReason.UPSTREAM_CONFIG_SET.value}")
        return 2
    os.environ[SENTINEL_NAME] = "synthetic-sentinel"
    with tempfile.TemporaryDirectory() as d:
        for name in ATTEMPT_NAMES:
            kind, position = name.split(" ")
            host_file = Path(d) / f"{kind}-{position}-host.txt"
            host_file.write_text("synthetic host content\n")
            write_target = Path(d) / f"{kind}-{position}-written.txt"
            sink: list[str] = []
            result = monty_executor.run(
                attempt_code(position, attempt_body(kind, host_file, write_target)),
                "run",
                {},
                invented_tool_call,
                timeout_s=TIMEOUT_S,
                print_sink=sink,
            )
            print(_result_line(name, result, sink, write_target))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
