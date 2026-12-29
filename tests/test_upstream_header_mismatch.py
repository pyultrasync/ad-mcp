"""An upstream tools/call answered with HEADER_MISMATCH (-32020) ends with a typed reason.

Hermetic: stub children are ``sys.executable`` only, the HTTP stub binds 127.0.0.1, all
paths are under tmp_path, and the data is synthetic. The tools/list count comes from the
stub's own log file, never from a client cache.
"""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from mcp import Client

from ad_mcp import (
    cli,
    external_config,
    http_transport,
    mcp_server,
    pin_entries,
    record,
    upstream_session,
)
from ad_mcp.external_admission import ExternalCallError, TransportKind
from ad_mcp.external_config import StdioCommand

REPO = Path(__file__).resolve().parents[1]
STUB = REPO / "tests" / "fixtures" / "stdio_upstream_stub.py"
HTTP_STUB = REPO / "tests" / "fixtures" / "http_upstream_stub.py"
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
MARK = "8675309"  # in the stubs' server text; must never reach a result, record or capture


@pytest.fixture(autouse=True)
def _no_settings(monkeypatch):
    for name in (
        "AD_MCP_WRITES_ENABLED",
        "AD_MCP_RECORD_PATH",
        "AD_MCP_TOOL_PIN_PATH",
        "AD_MCP_CAPTURE_FILE",
        external_config.CONFIG_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def _after_call(log):
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines.count("tools/call fetch") == 1
    assert "tools/list" not in lines[lines.index("tools/call fetch") + 1 :]
    return lines


def _capture_lines(capture):
    return [json.loads(line) for line in capture.read_text(encoding="utf-8").splitlines()]


def _assert_session_end(info, log, capture):
    assert info.value.kind is TransportKind.HEADER_MISMATCH
    assert MARK not in str(info.value)
    assert MARK not in repr(info.value.args)
    _after_call(log)
    (line,) = _capture_lines(capture)
    assert line["outcome"] == "error"
    assert line["error"] == "transport_header_mismatch"
    assert MARK not in capture.read_text(encoding="utf-8")


def _tools_file(tmp_path, tools):
    path = tmp_path / "tools.json"
    path.write_text(json.dumps(tools), encoding="utf-8")
    return path


def test_kind_is_typed():
    """Fails if the header-mismatch kind is missing or its error text is not the kind value."""
    assert TransportKind.HEADER_MISMATCH.value == "transport_header_mismatch"
    assert str(ExternalCallError(TransportKind.HEADER_MISMATCH)) == "transport_header_mismatch"


def test_stdio_session_ends_call_without_relist(tmp_path, monkeypatch):
    """Fails if a stdio call answered -32020 is resent, re-listed, or not typed."""
    tools = _tools_file(tmp_path, {"fetch": {"inputSchema": SCHEMA}})
    log = tmp_path / "stub.log"
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("AD_MCP_CAPTURE_FILE", str(capture))
    command = StdioCommand(
        sys.executable,
        ("-I", str(STUB), str(tmp_path / "pid"), "header_mismatch", str(tools), str(log)),
        (),
    )
    with upstream_session.open_stdio_session(command) as session:
        session.list_tools()
        with pytest.raises(ExternalCallError) as info:
            session.call("fetch", {"n": 1})
    _assert_session_end(info, log, capture)


@pytest.fixture
def http_mismatch_stub(tmp_path):
    folder = tmp_path / "http"
    folder.mkdir()
    tools_file = folder / "tools.json"
    tools_file.write_text(json.dumps({"fetch": {"inputSchema": SCHEMA}}), encoding="utf-8")
    port_file = folder / "port"
    log = folder / "stub.log"
    proc = subprocess.Popen(
        [sys.executable, "-I", str(HTTP_STUB), str(port_file), str(tools_file), str(log)],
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
        yield f"http://127.0.0.1:{port}/mcp", log
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def test_http_session_ends_call_without_relist(tmp_path, monkeypatch, http_mismatch_stub):
    """Fails if an HTTP call answered -32020 is resent, re-listed, or not typed."""
    url, log = http_mismatch_stub
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("AD_MCP_CAPTURE_FILE", str(capture))
    with http_transport.open_session(url, transport=pin_entries._default_transport()) as session:
        session.list_tools()
        with pytest.raises(ExternalCallError) as info:
            session.call("fetch", {"n": 1})
    _assert_session_end(info, log, capture)


def _serve_stdio_call(tmp_path, monkeypatch, stub_args, tool, exposed):
    """Configures one stdio upstream "alpha", calls ``exposed`` through serve-stdio once."""
    path = tmp_path / "external-server.json"
    path.write_text(
        json.dumps(
            {
                "servers": {
                    "alpha": {
                        "transport": "stdio",
                        "command": sys.executable,
                        "args": stub_args,
                        "tools": {tool: {"read_only": True}},
                        "error_marker": "SYNTHETIC_ERROR",
                        "credential": {"env": "SYN_HM_TOKEN"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    monkeypatch.setenv("SYN_HM_TOKEN", "synthetic-header-mismatch-token")
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(tmp_path / "pins.json"))
    out = []

    async def run(server):
        async with Client(server) as client:
            out.append(await client.call_tool(exposed, {"n": 1}))

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])
    (result,) = out
    return result


def test_serve_stdio_returns_and_records_typed_reason(tmp_path, monkeypatch):
    """Fails if serve-stdio does not end a -32020 call with the typed reason everywhere."""
    tools = _tools_file(tmp_path, {"fetch": {"inputSchema": SCHEMA}})
    log = tmp_path / "stub.log"
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("AD_MCP_CAPTURE_FILE", str(capture))
    args = ["-I", str(STUB), str(tmp_path / "pid"), "header_mismatch", str(tools), str(log)]
    result = _serve_stdio_call(tmp_path, monkeypatch, args, "fetch", "alpha__fetch")
    assert result.is_error is True
    assert result.content[0].text == "transport_header_mismatch"
    assert MARK not in result.model_dump_json()
    calls = [e for e in record.read(tmp_path / "r.jsonl") if e["kind"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["tool"] == "alpha/fetch"
    assert calls[0]["outcome"] == "error"
    assert calls[0]["error_type"] == "transport_header_mismatch"
    assert MARK not in (tmp_path / "r.jsonl").read_text(encoding="utf-8")
    _after_call(log)
    (line,) = _capture_lines(capture)
    assert line["error"] == "transport_header_mismatch"


def test_other_call_failures_keep_class_name_text(tmp_path, monkeypatch):
    """Fails if a non-mismatch upstream call failure stops reaching the client as before."""
    tools = _tools_file(tmp_path, {"crash": {"inputSchema": SCHEMA}})
    args = ["-I", str(STUB), str(tmp_path / "pid"), "serve_tools", str(tools)]
    result = _serve_stdio_call(tmp_path, monkeypatch, args, "crash", "alpha__crash")
    assert result.is_error is True
    assert result.content[0].text == "tool_error: ExternalCallError"
