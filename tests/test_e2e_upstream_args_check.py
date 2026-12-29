"""End-to-end: serve-stdio refuses discovered-tool calls whose arguments break the pinned schema.

A real MCP client over stdio drives ``python -m ad_mcp.cli serve-stdio``, whose one
upstream is the existing stdio stub (tests/fixtures/stdio_upstream_stub.py, mode
serve_tools). Hermetic: stdio only, every path under tmp_path.
"""

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

from mcp import Client, StdioServerParameters, stdio_client

from ad_mcp import bounded_validation, external_config, mcp_server, record

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
STDIO_STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
TOKEN_ENV = "SYN_E2E_ARGS_TOKEN"
TOKEN = "synthetic-e2e-args-token"
TIMEOUT_S = 60.0
_ANNOTATIONS = {"readOnlyHint": True}
STDIO_TOOLS = {
    "coded": {
        "description": "synthetic coded lookup",
        "inputSchema": {
            "type": "object",
            "properties": {
                "n": {"type": "integer"},
                "code": {"type": "string", "pattern": "^[A-Z]{3}[0-9]{5}$", "minLength": 8},
            },
            "required": ["code"],
        },
        "annotations": _ANNOTATIONS,
    },
    "dangling": {
        "description": "synthetic dangling ref",
        "inputSchema": {"type": "object", "properties": {"n": {"$ref": "#/$defs/missing"}}},
        "annotations": _ANNOTATIONS,
    },
    "remote": {
        "description": "synthetic remote ref",
        "inputSchema": {
            "type": "object",
            "properties": {"n": {"$ref": "https://schemas.example.invalid/n.json"}},
        },
        "annotations": _ANNOTATIONS,
    },
}


def _calls_file(tmp_path):
    return tmp_path / "stubs" / "alpha" / "calls.log"


def _config(tmp_path):
    d = tmp_path / "stubs" / "alpha"
    d.mkdir(parents=True)
    (d / "tools.json").write_text(json.dumps(STDIO_TOOLS), encoding="utf-8")
    (d / "results.json").write_text(json.dumps({}), encoding="utf-8")
    args = ["-I", str(STDIO_STUB), str(d / "pid"), "serve_tools"]
    args += [str(d / "tools.json"), str(d / "results.json"), str(d / "calls.log")]
    servers = {
        "alpha": {
            "transport": "stdio",
            "command": sys.executable,
            "args": args,
            "tools": {name: {"read_only": True} for name in STDIO_TOOLS},
            "error_marker": "SYNTHETIC_ERROR",
            "credential": {"env": TOKEN_ENV},
        },
    }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": servers}), encoding="utf-8")
    return path


def _serve(tmp_path, scenario, config, extra_env=None):
    env = {
        "PYTHONPATH": str(SRC),
        "HOME": str(tmp_path / "home"),
        TOKEN_ENV: TOKEN,
        "AD_MCP_TOOL_PIN_PATH": str(tmp_path / "pins.json"),
        external_config.CONFIG_ENV: str(config),
        **(extra_env or {}),
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "ad_mcp.cli", "serve-stdio", "--record", str(tmp_path / "r.jsonl")],
        env=env,
        cwd=str(tmp_path),
    )
    with tempfile.TemporaryFile("w+") as errlog:

        async def run():
            transport = stdio_client(params, errlog=errlog)
            async with Client(transport, read_timeout_seconds=30.0, cache=None) as client:
                return await scenario(client)

        result = asyncio.run(asyncio.wait_for(run(), TIMEOUT_S))
        errlog.seek(0)
        return result, errlog.read()


_REFUSED_CALLS = [
    ("alpha__coded", {"code": "zz-919191"}, "upstream_invalid_args", "alpha/coded"),
    ("alpha__coded", {"code": "AB12345"}, "upstream_invalid_args", "alpha/coded"),
    ("alpha__dangling", {"n": 828282}, "upstream_schema_unevaluable", "alpha/dangling"),
    ("alpha__remote", {"n": 737373}, "upstream_schema_unevaluable", "alpha/remote"),
]


def test_bad_args_and_unevaluable_schemas_refused_before_upstream(tmp_path):
    """Fails if a schema-breaking or unevaluable call is forwarded, mistyped or leaks a value."""

    async def scenario(client):
        names = [t.name for t in (await client.list_tools()).tools]
        results = [await client.call_tool(name, args) for name, args, _r, _t in _REFUSED_CALLS]
        return names, results

    (names, results), _err = _serve(tmp_path, scenario, _config(tmp_path))

    assert names == ["alpha__coded", "alpha__dangling", "alpha__remote", *mcp_server.KEPT_TOOLS]
    texts = [r.content[0].text for r in results]
    assert all(r.is_error for r in results)
    assert texts == [
        'upstream_invalid_args: {"field":["code"],"rule":"pattern"}',
        'upstream_invalid_args: {"field":["code"],"rule":"minLength"}',
        "upstream_schema_unevaluable",
        "upstream_schema_unevaluable",
    ]
    assert all(t.startswith(r) for t, (_n, _a, r, _t) in zip(texts, _REFUSED_CALLS))
    assert not {"invalid_args", "external_invalid_args"} & set(texts)
    calls = _calls_file(tmp_path)
    assert not calls.exists() or calls.read_text() == ""
    events = record.read(tmp_path / "r.jsonl")
    assert len(events) == 4
    assert [e["kind"] for e in events] == ["refusal"] * 4
    assert [e["error_type"] for e in events] == [r for _n, _a, r, _t in _REFUSED_CALLS]
    assert [(e["detail"].get("rule"), e["detail"].get("field")) for e in events] == [
        ("pattern", ["code"]),
        ("minLength", ["code"]),
        (None, None),
        (None, None),
    ]
    assert [set(e["detail"]) for e in events[2:]] == [{"tool", "execution_id"}] * 2
    assert [e["detail"]["tool"] for e in events] == [t for _n, _a, _r, t in _REFUSED_CALLS]
    text = (tmp_path / "r.jsonl").read_text()
    sent = ["zz-919191", "AB12345", "828282", "737373"]
    validator_text = ["does not match", "is too short", "is a required property", "Unresolvable"]
    for value in sent + validator_text:
        assert value not in text


def test_valid_args_forwarded_unchanged(tmp_path):
    """Fails if a schema-valid call is refused, altered on the way upstream or mis-recorded."""
    sent = {"n": 717171, "code": "ABC12345"}
    capture = tmp_path / "capture.jsonl"

    async def scenario(client):
        return await client.call_tool("alpha__coded", sent)

    result, _err = _serve(
        tmp_path, scenario, _config(tmp_path), {"AD_MCP_CAPTURE_FILE": str(capture)}
    )

    assert not result.is_error
    assert result.structured_content == {"n": 717171}
    assert _calls_file(tmp_path).read_text() == "coded\n"
    lines = capture.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["arguments"] == sent
    events = record.read(tmp_path / "r.jsonl")
    assert [(e["kind"], e["outcome"]) for e in events] == [("tool_call", "ok")]


_REDOS_TOOL = {
    "description": "synthetic backtracking pattern",
    "inputSchema": {
        "type": "object",
        "properties": {"s": {"type": "string", "pattern": "^(a+)+$"}},
        "required": ["s"],
    },
    "annotations": _ANNOTATIONS,
}


def test_overrun_args_check_refused_in_time_then_next_call_served(tmp_path, monkeypatch):
    """Fails if an overrunning check is forwarded, slow, mis-recorded or stalls the next call."""
    monkeypatch.setitem(STDIO_TOOLS, "redos", _REDOS_TOOL)
    stuck = "a" * 40 + "!"

    async def scenario(client):
        # The first call also waits for the detector load, which is not what is timed here.
        await client.call_tool("alpha__coded", {"n": 717171, "code": "ABC12345"})
        start = time.monotonic()
        refused = await client.call_tool("alpha__redos", {"s": stuck})
        elapsed = time.monotonic() - start
        served = await client.call_tool("alpha__coded", {"n": 717171, "code": "ABC12345"})
        return refused, elapsed, served

    (refused, elapsed, served), _err = _serve(tmp_path, scenario, _config(tmp_path))

    assert refused.is_error
    assert refused.content[0].text == "upstream_args_check_timeout"
    assert elapsed < bounded_validation.ARGS_CHECK_TIME_LIMIT_S + 2.0
    assert not served.is_error
    assert _calls_file(tmp_path).read_text() == "coded\n" * 2
    events = record.read(tmp_path / "r.jsonl")
    assert [(e["kind"], e["outcome"]) for e in events] == [
        ("tool_call", "ok"),
        ("refusal", "refused"),
        ("tool_call", "ok"),
    ]
    assert events[1]["error_type"] == "upstream_args_check_timeout"
    text = (tmp_path / "r.jsonl").read_text()
    for leaked in (stuck, "a" * 40, "^(a+)+$", "(a+)+", "does not match", "Traceback"):
        assert leaked not in text
