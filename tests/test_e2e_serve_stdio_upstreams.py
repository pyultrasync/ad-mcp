"""End-to-end: a real MCP client over stdio drives ``python -m ad_mcp.cli serve-stdio``.

serve-stdio runs as a subprocess. The config names the existing stdio stub
(tests/fixtures/stdio_upstream_stub.py, mode serve_tools) and the loopback HTTP stub.
Hermetic: loopback only, every path under tmp_path.
"""

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters, stdio_client

from ad_mcp import external_config, mcp_server, record, synthetic_tools

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
STDIO_STUB = Path(__file__).parent / "fixtures" / "stdio_upstream_stub.py"
HTTP_STUB = Path(__file__).parent / "fixtures" / "http_upstream_stub.py"
BASELINE = Path(__file__).parent / "fixtures" / "serve_stdio_no_config_tools.json"
SCHEMA = OUTPUT = {"type": "object", "properties": {"n": {"type": "integer"}}}
TOKEN_ENV = "SYN_E2E_TOKEN"
TOKEN = "synthetic-e2e-token"
MISSING_COMMAND = "/nonexistent/ad-mcp-e2e-stub-command"
FAILED_LINE = "ad-mcp: serve-stdio: upstream_failed: gone: stdio_spawn_failed"
TIMEOUT_S = 60.0


def _tool(description):
    return {
        "description": description,
        "inputSchema": SCHEMA,
        "outputSchema": OUTPUT,
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    }


STDIO_TOOLS = {"fetch": _tool("synthetic stdio fetch")}
HTTP_TOOLS = {"lookup": _tool("synthetic http lookup")}


@pytest.fixture
def http_stub(tmp_path):
    folder = tmp_path / "http"
    folder.mkdir()
    tools_file = folder / "tools.json"
    tools_file.write_text(json.dumps(HTTP_TOOLS), encoding="utf-8")
    port_file = folder / "port"
    proc = subprocess.Popen(
        [sys.executable, "-I", str(HTTP_STUB), str(port_file), str(tools_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={},
    )
    try:
        deadline = time.monotonic() + 20
        while not port_file.exists():
            if time.monotonic() > deadline:
                pytest.fail("the HTTP stub wrote no port file within 20 s")
            time.sleep(0.05)
        port = port_file.read_text(encoding="utf-8")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _config(tmp_path, url, extra=None):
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
            "tools": {"fetch": {"read_only": True}},
            "error_marker": "SYNTHETIC_ERROR",
            "credential": {"env": TOKEN_ENV},
        },
        "beta": {
            "transport": "streamable_http",
            "url": url,
            "tools": {"lookup": {"read_only": True}},
            "error_marker": "SYNTHETIC_ERROR",
            "credential": {"env": TOKEN_ENV},
        },
        **(extra or {}),
    }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": servers}), encoding="utf-8")
    return path


def _serve(tmp_path, scenario, config=None):
    env = {
        "PYTHONPATH": str(SRC),
        "HOME": str(tmp_path / "home"),
        TOKEN_ENV: TOKEN,
        "AD_MCP_TOOL_PIN_PATH": str(tmp_path / "pins.json"),
    }
    if config is not None:
        env[external_config.CONFIG_ENV] = str(config)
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


async def _two_calls(client):
    tools = (await client.list_tools()).tools
    names = [t.name for t in tools]
    listed = {t.name: t for t in tools}
    a = await client.call_tool("alpha__fetch", {"n": 424242})
    b = await client.call_tool("beta__lookup", {"n": 515151})
    return names, listed, a, b


def _assert_served(tmp_path, names, listed, a, b):
    assert names == ["alpha__fetch", "beta__lookup", *mcp_server.KEPT_TOOLS]
    assert set(names).isdisjoint(synthetic_tools.TOOLS)
    for exposed, stub in (
        ("alpha__fetch", STDIO_TOOLS["fetch"]),
        ("beta__lookup", HTTP_TOOLS["lookup"]),
    ):
        tool = listed[exposed]
        assert tool.description == stub["description"]
        assert tool.input_schema == stub["inputSchema"]
        assert tool.output_schema == stub["outputSchema"]
        annotations = tool.annotations.model_dump(by_alias=True, exclude_none=True, mode="json")
        assert annotations == stub["annotations"]
    assert not a.is_error
    assert a.structured_content == {"n": 424242}
    assert a.content[0].text == "fetch"
    assert not b.is_error
    assert b.structured_content == {"n": 515151}
    assert b.content[0].text == "lookup"
    assert (tmp_path / "stubs" / "alpha" / "calls.log").read_text() == "fetch\n"
    events = record.read(tmp_path / "r.jsonl")
    assert [e["kind"] for e in events] == ["tool_call", "tool_call"]
    assert [(e["tool"], e["outcome"]) for e in events] == [
        ("alpha/fetch", "ok"),
        ("beta/lookup", "ok"),
    ]
    text = (tmp_path / "r.jsonl").read_text()
    for value in ("424242", "515151", TOKEN):
        assert value not in text


def test_lists_and_calls_stdio_and_http_upstreams(tmp_path, http_stub):
    """Fails if serve-stdio does not list and forward both upstreams, or leaks a value."""
    served, err = _serve(tmp_path, _two_calls, _config(tmp_path, http_stub))
    _assert_served(tmp_path, *served)
    assert FAILED_LINE not in err.splitlines()
    assert TOKEN not in err


def test_unreachable_third_upstream_reported_others_served(tmp_path, http_stub):
    """Fails if an upstream that cannot start is not reported once or stops the others."""
    gone = {
        "transport": "stdio",
        "command": MISSING_COMMAND,
        "tools": {"x": {"read_only": True}},
        "error_marker": "SYNTHETIC_ERROR",
    }
    config = _config(tmp_path, http_stub, extra={"gone": gone})
    served, err = _serve(tmp_path, _two_calls, config)
    _assert_served(tmp_path, *served)
    prefix = "ad-mcp: serve-stdio: upstream_failed: "
    assert [ln for ln in err.splitlines() if ln.startswith(prefix)] == [FAILED_LINE]


def test_no_config_lists_baseline(tmp_path):
    """Fails if serve-stdio with no config lists other than the baseline or writes pins."""

    async def listing(client):
        tools = (await client.list_tools()).tools
        return [t.model_dump(by_alias=True, exclude_none=True, mode="json") for t in tools]

    served, _err = _serve(tmp_path, listing)
    assert served == json.loads(BASELINE.read_text(encoding="utf-8"))
    assert not (tmp_path / "pins.json").exists()
