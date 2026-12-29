"""An upstream result that fails the tool's declared output schema ends with a typed reason.

Hermetic: the stub child is ``sys.executable -I``, all paths are under tmp_path, there is no
network, and the data is synthetic.
"""

import json
import sys
from pathlib import Path

import jsonschema
import pytest
from mcp import Client

from ad_mcp import cli, external_config, http_transport, mcp_server, record, upstream_session
from ad_mcp.external_admission import ExternalCallError, TransportKind
from ad_mcp.external_config import StdioCommand

REPO = Path(__file__).resolve().parents[1]
STUB = REPO / "tests" / "fixtures" / "stdio_upstream_stub.py"
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
OUT = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
SENTINEL = "SYN-OUT-5551212"  # in the scripted results; must never reach a refused call's output
LEAKS = (
    SENTINEL,
    "Invalid structured content",
    "did not return structured content",
    "is not of type",
    "output schema",
)
KIND = "transport_output_schema_mismatch"
TOOLS = {
    "bad": {"inputSchema": SCHEMA, "outputSchema": OUT},
    "bare": {"inputSchema": SCHEMA, "outputSchema": OUT},
    "good": {"inputSchema": SCHEMA, "outputSchema": OUT},
    "free": {"inputSchema": SCHEMA},
}
RESULTS = {
    "bad": {
        "content": [{"type": "text", "text": SENTINEL}],
        "structuredContent": {"n": SENTINEL},
    },
    "bare": {"content": [{"type": "text", "text": SENTINEL}]},
    "good": {"content": [{"type": "text", "text": "ok"}], "structuredContent": {"n": 7}},
    "free": {
        "content": [{"type": "text", "text": "ok"}],
        "structuredContent": {"n": SENTINEL},
    },
}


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


def _stub_args(tmp_path):
    tools = tmp_path / "tools.json"
    tools.write_text(json.dumps(TOOLS), encoding="utf-8")
    results = tmp_path / "results.json"
    results.write_text(json.dumps(RESULTS), encoding="utf-8")
    return ["-I", str(STUB), str(tmp_path / "pid"), "serve_tools", str(tools), str(results)]


def _assert_no_leak(text):
    for leak in LEAKS:
        assert leak not in text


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
                        "credential": {"env": "SYN_OS_TOKEN"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    monkeypatch.setenv("SYN_OS_TOKEN", "synthetic-output-schema-token")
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
    """Fails if the output-schema kind is missing or its error text is not the kind value."""
    assert TransportKind.OUTPUT_SCHEMA_MISMATCH.value == KIND
    assert str(ExternalCallError(TransportKind.OUTPUT_SCHEMA_MISMATCH)) == KIND


@pytest.mark.parametrize("tool", ["bad", "bare"])
def test_stdio_session_violation_is_typed(tmp_path, monkeypatch, tool):
    """Fails if a refused result is not typed, or its text reaches the error or the capture."""
    capture = tmp_path / "capture.jsonl"
    monkeypatch.setenv("AD_MCP_CAPTURE_FILE", str(capture))
    command = StdioCommand(sys.executable, tuple(_stub_args(tmp_path)), ())
    with upstream_session.open_stdio_session(command) as session:
        session.list_tools()
        with pytest.raises(ExternalCallError) as info:
            session.call(tool, {"n": 1})
    assert info.value.kind is TransportKind.OUTPUT_SCHEMA_MISMATCH
    _assert_no_leak(str(info.value))
    _assert_no_leak(repr(info.value.args))
    text = capture.read_text(encoding="utf-8")
    (line,) = [json.loads(row) for row in text.splitlines()]
    assert line["outcome"] == "error"
    assert line["error"] == KIND
    _assert_no_leak(text)


@pytest.mark.parametrize("tool", ["bad", "bare"])
def test_serve_stdio_returns_and_records_typed_reason(tmp_path, monkeypatch, tool):
    """Fails if serve-stdio does not end a refused result with the typed reason everywhere."""
    args = _stub_args(tmp_path)
    result = _serve_stdio_call(tmp_path, monkeypatch, args, tool, f"alpha__{tool}")
    assert result.is_error is True
    assert result.content[0].text == KIND
    _assert_no_leak(result.model_dump_json())
    calls = [e for e in record.read(tmp_path / "r.jsonl") if e["kind"] == "tool_call"]
    assert len(calls) == 1
    assert calls[0]["tool"] == f"alpha/{tool}"
    assert calls[0]["outcome"] == "error"
    assert calls[0]["error_type"] == KIND
    _assert_no_leak((tmp_path / "r.jsonl").read_text(encoding="utf-8"))


@pytest.mark.parametrize("tool", ["good", "free"])
def test_conforming_and_schemaless_results_unchanged(tmp_path, tool):
    """Fails if a conforming result, or one from a tool with no output schema, is refused."""
    command = StdioCommand(sys.executable, tuple(_stub_args(tmp_path)), ())
    with upstream_session.open_stdio_session(command) as session:
        session.list_tools()
        raw = session.call(tool, {"n": 1})
    assert isinstance(raw, http_transport.RawCallResult)
    assert raw.is_error is False
    assert raw.structured_content == RESULTS[tool]["structuredContent"]


def _raise_chained():
    raise RuntimeError(SENTINEL) from jsonschema.exceptions.ValidationError(SENTINEL)


def test_other_runtime_errors_stay_unknown():
    """Fails if a RuntimeError raised outside the SDK's check is typed as a schema failure."""
    assert http_transport._is_output_schema_failure(RuntimeError(SENTINEL)) is False
    with pytest.raises(RuntimeError) as info:
        _raise_chained()
    assert http_transport._is_output_schema_failure(info.value) is False
    assert http_transport._call_failure_kind(RuntimeError(SENTINEL)) is TransportKind.UNKNOWN
