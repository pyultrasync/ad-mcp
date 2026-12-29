"""An upstream tools/call answered input_required ends with a typed reason after one request.

Hermetic: the stub child is ``sys.executable -I`` only, all paths are under tmp_path, and
the data is synthetic. The tools/call count comes from the stub's own log file.
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import Client
from mcp.client._input_required import DEFAULT_INPUT_REQUIRED_MAX_ROUNDS
from mcp.types import CallToolResult, InputRequiredResult

from ad_mcp import cli, external_config, http_transport, mcp_server, record, upstream_session
from ad_mcp.external_admission import ExternalCallError, TransportKind
from ad_mcp.external_config import StdioCommand

REPO = Path(__file__).resolve().parents[1]
STUB = REPO / "tests" / "fixtures" / "stdio_upstream_stub.py"
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
MARK = "8675309"  # in the stub's server text; must never reach a result, record or capture
MODES = ("input_required", "input_required_state_only")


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


def _tools_file(tmp_path, tools):
    path = tmp_path / "tools.json"
    path.write_text(json.dumps(tools), encoding="utf-8")
    return path


def _capture_lines(capture):
    return [json.loads(line) for line in capture.read_text(encoding="utf-8").splitlines()]


def _call_count(log):
    return log.read_text(encoding="utf-8").splitlines().count("tools/call fetch")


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
                        "credential": {"env": "SYN_IR_TOKEN"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    monkeypatch.setenv("SYN_IR_TOKEN", "synthetic-input-required-token")
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(tmp_path / "pins.json"))
    out = []

    async def run(server):
        async with Client(server) as client:
            out.append(await client.call_tool(exposed, {"n": 1}))

    monkeypatch.setattr(mcp_server, "_run_stdio", run)
    cli.main(["serve-stdio", "--record", str(tmp_path / "r.jsonl")])
    (result,) = out
    return result


def test_kind_is_typed():
    """Fails if the input-required kind is missing or its error text is not the kind value."""
    assert TransportKind.INPUT_REQUIRED.value == "transport_input_required"
    assert str(ExternalCallError(TransportKind.INPUT_REQUIRED)) == "transport_input_required"


def test_bound_is_stated_and_below_sdk_default():
    """Fails if the request bound is not one or not below the SDK's default retry rounds."""
    assert http_transport.INPUT_REQUIRED_MAX_REQUESTS == 1
    assert http_transport.INPUT_REQUIRED_MAX_REQUESTS < DEFAULT_INPUT_REQUIRED_MAX_ROUNDS


def test_typed_end_passes_through_failure_kind():
    """Fails if a raised input-required end is remapped to another kind, bare or grouped."""
    kind = TransportKind.INPUT_REQUIRED
    for fn in (http_transport._call_failure_kind, upstream_session._call_failure_kind):
        assert fn(ExternalCallError(kind)) is kind
        assert fn(ExceptionGroup("g", [ExternalCallError(kind)])) is kind


def _fake_client(answer, calls):
    async def call_tool(name, args, **kw):
        calls.append(kw)
        return answer

    return SimpleNamespace(session=SimpleNamespace(call_tool=call_tool))


def test_call_tool_once_bounds_requests():
    """Fails if call_tool_once resends past the bound, leaks server text, or alters results."""
    calls = []
    fake = _fake_client(InputRequiredResult(request_state=MARK), calls)
    with pytest.raises(ExternalCallError) as info:
        asyncio.run(http_transport.call_tool_once(fake, "fetch", {"n": 1}))
    assert info.value.kind is TransportKind.INPUT_REQUIRED
    assert len(calls) == http_transport.INPUT_REQUIRED_MAX_REQUESTS
    assert all(kw["allow_input_required"] is True for kw in calls)
    assert MARK not in str(info.value)
    assert MARK not in repr(info.value.args)

    ok_calls = []
    ok = CallToolResult(content=[])
    result = asyncio.run(http_transport.call_tool_once(_fake_client(ok, ok_calls), "fetch", {}))
    assert result is ok
    assert len(ok_calls) == 1


@pytest.mark.parametrize("mode", MODES)
def test_stdio_session_ends_input_required(tmp_path, monkeypatch, mode):
    """Fails if a stdio call answered input_required is resent, not typed, or leaks text."""
    tools = _tools_file(tmp_path, {"fetch": {"inputSchema": SCHEMA}})
    log = tmp_path / "stub.log"
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("AD_MCP_CAPTURE_FILE", str(capture))
    command = StdioCommand(
        sys.executable,
        ("-I", str(STUB), str(tmp_path / "pid"), mode, str(tools), str(log)),
        (),
    )
    with upstream_session.open_stdio_session(command) as session:
        session.list_tools()
        with pytest.raises(ExternalCallError) as info:
            session.call("fetch", {"n": 1})
    assert info.value.kind is TransportKind.INPUT_REQUIRED
    count = _call_count(log)
    assert count == 1
    assert count <= http_transport.INPUT_REQUIRED_MAX_REQUESTS
    assert MARK not in str(info.value)
    assert MARK not in repr(info.value.args)
    (line,) = _capture_lines(capture)
    assert line["outcome"] == "error"
    assert line["error"] == "transport_input_required"
    assert MARK not in capture.read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", MODES)
def test_serve_stdio_returns_and_records_typed_reason(tmp_path, monkeypatch, mode):
    """Fails if serve-stdio does not end an input_required call with the typed reason."""
    tools = _tools_file(tmp_path, {"fetch": {"inputSchema": SCHEMA}})
    log = tmp_path / "stub.log"
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("AD_MCP_CAPTURE_FILE", str(capture))
    args = ["-I", str(STUB), str(tmp_path / "pid"), mode, str(tools), str(log)]
    result = _serve_stdio_call(tmp_path, monkeypatch, args, "fetch", "alpha__fetch")
    assert result.is_error is True
    assert result.content[0].text == "transport_input_required"
    assert MARK not in result.model_dump_json()
    calls = [e for e in record.read(tmp_path / "r.jsonl") if e["kind"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["tool"] == "alpha/fetch"
    assert calls[0]["outcome"] == "error"
    assert calls[0]["error_type"] == "transport_input_required"
    assert MARK not in (tmp_path / "r.jsonl").read_text(encoding="utf-8")
    assert 1 <= _call_count(log) <= http_transport.INPUT_REQUIRED_MAX_REQUESTS


@pytest.mark.parametrize("mode", MODES)
def test_serve_stdio_input_required_one_request_one_error_no_refusal(tmp_path, monkeypatch, mode):
    """Fails if one input_required call is resent, records other than one error, or refuses."""
    tools = _tools_file(tmp_path, {"fetch": {"inputSchema": SCHEMA}})
    log = tmp_path / "stub.log"
    args = ["-I", str(STUB), str(tmp_path / "pid"), mode, str(tools), str(log)]
    result = _serve_stdio_call(tmp_path, monkeypatch, args, "fetch", "alpha__fetch")
    assert result.is_error is True
    assert _call_count(log) == 1
    events = record.read(tmp_path / "r.jsonl")
    calls = [e for e in events if e["kind"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["outcome"] == "error"
    assert calls[0]["error_type"] == "transport_input_required"
    assert [e for e in events if e["kind"] == "refusal"] == []
