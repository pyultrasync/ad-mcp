"""The ``ad-mcp run-operation`` command and its operation-file loader.

Hermetic: an in-process ASGI stub behind the one transport seam
(``pin_entries._default_transport``), no socket, no sleeps, synthetic values only.
Popen is not refused: Monty's worker and pgrep need it. Child liveness is read only from
``pgrep -P <pid>``, as in tests/test_monty_worker_lifecycle.py.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.server import Server
from mcp.shared.exceptions import MCPError
from mcp.types import (
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    CallToolResult,
    ListToolsResult,
    TextContent,
    Tool,
)

from ad_mcp import (
    bounded_validation,
    cli,
    container_executor,
    error_detail,
    executor,
    external_admission,
    http_transport,
    operation_file,
    pin_entries,
    record,
    runner,
    settings,
    store,
)
from ad_mcp.external_config import CONFIG_ENV
from ad_mcp.operation_file import OperationFileError, OperationFileReason

_REPO = Path(__file__).resolve().parents[1]
_EXAMPLE_NAME = "invoices.sum_open_amount_by_customer.json"
_EXAMPLE = _REPO / "examples" / "operations" / _EXAMPLE_NAME
_SECRET = "planted-credential-run-5d2e"
_SECRET_ENV = "SYN_RUN_OP_TOKEN"
# The host:port form is required by the SDK's localhost DNS-rebinding check.
_URL = "http://127.0.0.1:8000/mcp"

_KEY_SCHEMA = {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}
_SCHEMAS = {"lookup": _KEY_SCHEMA, "other": {"type": "object", "properties": {}}}
_LOOKUP_CODE = (
    "def run(tools, args):\n"
    '    result = tools.call("external/lookup", {"key": args["key"]})\n'
    '    return {"key": args["key"], "value": result["value"]}\n'
)
_OTHER_CODE = (
    "def run(tools, args):\n"
    '    tools.call("external/lookup", {"key": args["key"]})\n'
    '    tools.call("external/other", {})\n'
    '    return {"key": args["key"], "value": 0}\n'
)
_MARKED = json.dumps({"SYNTHETIC_ERROR": "synthetic failure", "value": 7})
_FAILURE_SENTINEL = "srv-text-sentinel-8b31d7"
_MODEL_KNOBS = (
    "AD_MCP_MONTY_EXECUTOR",
    "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",
    "AD_MCP_CONTAINER_EXECUTOR",
)


def _children() -> set[str]:
    return set(
        subprocess.run(
            ["pgrep", "-P", str(os.getpid())], check=False, capture_output=True, text=True
        ).stdout.split()
    )


class _Stub:
    """A real SDK server behind ASGI listing ``lookup`` and ``other``.

    With ``text`` set, a call returns that text as its only content and no structured content.
    With ``transport_failure`` set ("http_500", "not_json" or "app_raises"), a ``tools/call``
    request fails in transport that way instead of reaching the server.
    """

    def __init__(
        self, fail_call: bool = False, text: str | None = None, transport_failure: str | None = None
    ) -> None:
        self.fail_call = fail_call
        self.text = text
        self.transport_failure = transport_failure
        self.calls: list[str] = []
        self.children: set[str] = set()
        self.seen: list[dict[str, str]] = []

    async def _on_list_tools(self, ctx: Any, params: Any) -> ListToolsResult:
        tools = [Tool(name=name, input_schema=schema) for name, schema in _SCHEMAS.items()]
        return ListToolsResult(tools=tools, next_cursor=None)

    async def _on_call_tool(self, ctx: Any, params: Any) -> CallToolResult:
        self.calls.append(params.name)
        self.children |= _children()  # positive control: the worker is alive mid-call
        if self.text is not None:
            return CallToolResult(
                content=[TextContent(type="text", text=self.text)],
                structured_content=None,
                is_error=self.fail_call,
            )
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps({"value": 7}))],
            structured_content={"value": 7},
            is_error=self.fail_call,
        )

    async def asgi(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        self.seen.append({k.decode().lower(): v.decode() for k, v in scope["headers"]})
        if (
            self.transport_failure is not None
            and body
            and json.loads(body).get("method") == "tools/call"
        ):
            if self.transport_failure == "app_raises":
                raise RuntimeError(_FAILURE_SENTINEL)
            status, content_type = (
                (500, b"text/plain")
                if self.transport_failure == "http_500"
                else (200, b"application/json")
            )
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [(b"content-type", content_type)],
                }
            )
            await send({"type": "http.response.body", "body": _FAILURE_SENTINEL.encode()})
            return
        replayed = False

        async def receive2() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        server = Server("stub", on_list_tools=self._on_list_tools, on_call_tool=self._on_call_tool)
        app = server.streamable_http_app(json_response=True, stateless_http=True)
        async with server.session_manager.run():
            await app(scope, receive2, send)


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch):
    attempts: list[str] = []

    def _refuse(name: str):
        def refuse(*args: Any, **kwargs: Any) -> None:
            attempts.append(name)
            raise AssertionError(f"hermetic test attempted {name}")

        return refuse

    monkeypatch.setattr(socket.socket, "connect", _refuse("socket.connect"))
    monkeypatch.setattr(socket, "create_connection", _refuse("socket.create_connection"))
    yield
    assert attempts == []


def _raiser(log: list[str], name: str):
    def raiser(*args: Any, **kwargs: Any) -> None:
        log.append(name)
        raise AssertionError(f"{name} reached")

    return raiser


def _configure(monkeypatch, tmp_path: Path, tools: dict[str, bool], stub: _Stub | None = None):
    stub = stub if stub is not None else _Stub()
    monkeypatch.setenv(_SECRET_ENV, _SECRET)
    config = {
        "endpoint": _URL,
        "tools": {name: {"read_only": read_only} for name, read_only in tools.items()},
        "error_marker": "SYNTHETIC_ERROR",
        "credential": {"env": _SECRET_ENV},
    }
    config_path = tmp_path / "external-server.json"
    config_path.write_text(json.dumps(config))
    monkeypatch.setenv(CONFIG_ENV, str(config_path))
    monkeypatch.setattr(
        pin_entries, "_default_transport", lambda: httpx2.ASGITransport(app=stub.asgi)
    )
    return stub


def _write_op(tmp_path: Path, code: str = _LOOKUP_CODE, **overrides: Any) -> Path:
    operation = json.loads(_EXAMPLE.read_text())
    operation.update(
        name="records.get_lookup_value",
        summary="Read the value the external lookup tool holds for a key.",
        docstring="Calls external/lookup once with the given key and returns its value.",
        code=code,
        dependencies=[
            {
                "tool": "external/lookup",
                "schema_sha256": external_admission.listed_schema_sha256(_KEY_SCHEMA),
                "effect_class": "read_only",
            }
        ],
        inputs={"type": "object", "required": ["key"], "properties": {"key": {"type": "string"}}},
        outputs={
            "type": "object",
            "required": ["key", "value"],
            "properties": {"key": {"type": "string"}, "value": {"type": "integer"}},
        },
        errors=[{"type": "KeyError", "when": "args is missing key"}],
        preconditions=["key names a record the external server holds"],
        examples=[{"args": {"key": "k-1"}, "expected": {"key": "k-1", "value": 7}}],
    )
    operation.update(overrides)
    operation["code_sha256"] = hashlib.sha256(operation["code"].encode("utf-8")).hexdigest()
    path = tmp_path / "op.json"
    path.write_text(json.dumps(operation))
    return path


def _model_written(tmp_path: Path) -> Path:
    operation = json.loads(_EXAMPLE.read_text())
    provenance = {**operation["provenance"], "session_id": "s1"}
    return _write_op(
        tmp_path, trust_tier="generated_unreviewed", visibility="session:s1", provenance=provenance
    )


def _argv(op_path: Path, record_path: Path, *args: str) -> list[str]:
    return ["run-operation", str(op_path), "--record", str(record_path), *args]


def _events(record_path: Path, kind: str) -> list[dict[str, Any]]:
    if not record_path.exists():
        return []
    return [e for e in record.read(record_path) if e["kind"] == kind]


def _exit_code(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as caught:
        cli.main(argv)
    return caught.value.code


def test_operation_inside_repository_is_refused(tmp_path, monkeypatch):
    """Fails if an operation file inside the repository loads by any spelling of its path,
    or a file outside it does not load unchanged."""
    link = tmp_path / "linked.json"
    link.symlink_to(_EXAMPLE)
    dotted = _REPO / "tests" / ".." / "examples" / "operations" / _EXAMPLE_NAME
    spellings = [_EXAMPLE, link, dotted]
    for path in spellings:
        with pytest.raises(OperationFileError) as caught:
            operation_file.load_operation(path)
        assert caught.value.reason is OperationFileReason.INSIDE_REPOSITORY
        assert caught.value.field == "operation"
    monkeypatch.chdir(_REPO)
    with pytest.raises(OperationFileError) as caught:
        operation_file.load_operation(Path("examples") / "operations" / _EXAMPLE_NAME)
    assert caught.value.reason is OperationFileReason.INSIDE_REPOSITORY

    outside = _write_op(tmp_path)
    assert operation_file.load_operation(outside) == json.loads(outside.read_text())


def test_unusable_operation_files_give_typed_reasons(tmp_path):
    """Fails if an unreadable, non-JSON, non-object or non-read-only file loads or gives
    an untyped error."""
    not_json = tmp_path / "not_json.json"
    not_json.write_text("{not json")
    a_list = tmp_path / "list.json"
    a_list.write_text("[1]")
    writes = tmp_path / "writes"
    writes.mkdir()
    cases = [
        (tmp_path / "absent.json", OperationFileReason.UNREADABLE, "operation"),
        (not_json, OperationFileReason.NOT_JSON, "operation"),
        (a_list, OperationFileReason.NOT_AN_OBJECT, "operation"),
        (
            _write_op(writes, effect_class="external_effect"),
            OperationFileReason.NOT_READ_ONLY,
            "effect_class",
        ),
    ]
    for path, reason, field in cases:
        with pytest.raises(OperationFileError) as caught:
            operation_file.load_operation(path)
        assert caught.value.reason is reason
        assert str(caught.value) == f"{reason.value}: {field}"


def test_model_written_operation_is_refused_with_every_knob_on(tmp_path, monkeypatch, capsys):
    """Fails if any setting lets a model-written operation load, open a session or run."""
    for knob in _MODEL_KNOBS:
        monkeypatch.setenv(knob, "1")
    op_path = _model_written(tmp_path)
    with pytest.raises(OperationFileError) as caught:
        operation_file.load_operation(op_path)
    assert caught.value.reason is OperationFileReason.MODEL_WRITTEN
    assert caught.value.field == "trust_tier"

    stub = _configure(monkeypatch, tmp_path, {"lookup": True})
    record_path = tmp_path / "record.jsonl"
    assert _exit_code(_argv(op_path, record_path, '--arg=key="k-1"')) == 2
    assert "model_written" in capsys.readouterr().err
    assert stub.seen == []
    assert not record_path.exists()


def test_model_written_operation_past_the_loader_is_refused_by_the_runner(
    tmp_path, monkeypatch, capsys
):
    """Fails if a model-written operation that bypasses the loader reaches a tool."""
    for knob in _MODEL_KNOBS:
        monkeypatch.setenv(knob, "1")
    op_path = _model_written(tmp_path)
    stub = _configure(monkeypatch, tmp_path, {"lookup": True})
    monkeypatch.setattr(operation_file, "load_operation", lambda p: json.loads(p.read_text()))
    record_path = tmp_path / "record.jsonl"
    assert _exit_code(_argv(op_path, record_path, '--arg=key="k-1"')) == 1
    assert "model_written_code" in capsys.readouterr().err
    assert _events(record_path, "tool_call") == []
    assert stub.calls == []


def test_parse_arguments_takes_one_json_value_per_name():
    """Fails if an argument is not parsed as one JSON value or a bad one is accepted."""
    parsed = operation_file.parse_arguments(['key="k-1"', "n=3", "flag=true", 'obj={"a":1}'])
    assert parsed == {"key": "k-1", "n": 3, "flag": True, "obj": {"a": 1}}
    cases = [
        (["novalue"], OperationFileReason.MALFORMED_ARGUMENT, "arg 0"),
        (["=1"], OperationFileReason.MALFORMED_ARGUMENT, "arg 0"),
        (["1x=2"], OperationFileReason.MALFORMED_ARGUMENT, "arg 0"),
        (["k=notjson"], OperationFileReason.ARGUMENT_NOT_JSON, "arg 0"),
        (["k=1", "k=2"], OperationFileReason.DUPLICATE_ARGUMENT, "arg 1"),
    ]
    for pairs, reason, field in cases:
        with pytest.raises(OperationFileError) as caught:
            operation_file.parse_arguments(pairs)
        assert caught.value.reason is reason
        assert caught.value.field == field
        assert "notjson" not in str(caught.value)


def test_malformed_argument_exits_two_before_any_session(tmp_path, monkeypatch, capsys):
    """Fails if a malformed --arg is not refused typed before a session is opened."""
    stub = _configure(monkeypatch, tmp_path, {"lookup": True})
    opened: list[str] = []
    monkeypatch.setattr(http_transport, "open_session", _raiser(opened, "open_session"))
    record_path = tmp_path / "record.jsonl"
    assert _exit_code(_argv(_write_op(tmp_path), record_path, "--arg", "novalue")) == 2
    assert "malformed_argument" in capsys.readouterr().err
    assert opened == []
    assert stub.seen == []
    assert not record_path.exists()


def test_run_operation_end_to_end_on_monty(tmp_path, monkeypatch, capsys):
    """Fails if a read-only operation does not run once on Monty through the gateway and
    print its value, or its record does not show exactly that."""
    stub = _configure(monkeypatch, tmp_path, {"lookup": True})
    record_path = tmp_path / "record.jsonl"
    assert cli.main(_argv(_write_op(tmp_path), record_path, '--arg=key="k-1"')) is None
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"key": "k-1", "value": 7}
    tool_calls = _events(record_path, "tool_call")
    assert [(e["tool"], e["outcome"]) for e in tool_calls] == [("external/lookup", "ok")]
    assert [e["outcome"] for e in _events(record_path, "result")] == ["ok"]
    attempts = _events(record_path, "attempt")
    assert attempts
    assert all(e["executor"] == "monty_executor" for e in attempts)
    assert len(stub.calls) == 1
    assert all(headers["authorization"] == f"Bearer {_SECRET}" for headers in stub.seen)
    assert _SECRET not in record_path.read_text()
    assert _SECRET not in captured.out + captured.err


_PRINT_SENTINEL = "printed-by-operation-3c9e"


def test_run_operation_stdout_is_the_result_alone_when_the_operation_prints(
    tmp_path, monkeypatch, capfd
):
    """Fails if text printed by reviewed operation code reaches run-operation's stdout."""
    _configure(monkeypatch, tmp_path, {"lookup": True})
    code = _LOOKUP_CODE.replace(
        "def run(tools, args):\n", f"def run(tools, args):\n    print({_PRINT_SENTINEL!r})\n"
    )
    record_path = tmp_path / "record.jsonl"
    capfd.readouterr()
    assert cli.main(_argv(_write_op(tmp_path, code=code), record_path, '--arg=key="k-1"')) is None
    out = capfd.readouterr().out
    assert out == json.dumps({"key": "k-1", "value": 7}) + "\n"
    assert _PRINT_SENTINEL not in out


def test_run_operation_record_keeps_no_input_or_output_value(tmp_path, monkeypatch, capsys):
    """Fails if a successful run-operation record holds its input or output value."""
    _IN_SENTINEL = "in-sentinel-4f8c1e"
    _OUT_SENTINEL = 73910264815
    stub = _Stub(text=json.dumps({"value": _OUT_SENTINEL}))
    _configure(monkeypatch, tmp_path, {"lookup": True}, stub)
    record_path = tmp_path / "record.jsonl"
    cli.main(_argv(_write_op(tmp_path), record_path, f'--arg=key="{_IN_SENTINEL}"'))
    assert json.loads(capsys.readouterr().out) == {"key": _IN_SENTINEL, "value": _OUT_SENTINEL}
    raw = record_path.read_bytes()
    assert _IN_SENTINEL.encode() not in raw
    assert str(_OUT_SENTINEL).encode() not in raw
    demands = _events(record_path, "demand")
    assert [e["intent_key"] for e in demands] == [
        {"family": "records.get_lookup_value", "parameters": {}}
    ]
    results = _events(record_path, "result")
    assert [(e["outcome"], e["detail"]) for e in results] == [("ok", {})]
    assert [e["outcome"] for e in _events(record_path, "tool_call")] == ["ok"]


def test_run_operation_invalid_arg_refusal_keeps_no_value(tmp_path, monkeypatch, capsys):
    """Fails if an invalid_args refusal on run-operation records the offending value."""
    sentinel = 739102648150371
    stub = _configure(monkeypatch, tmp_path, {"lookup": True})
    key_schema = {"type": "object", "properties": {"key": {"type": "string"}}}
    assert str(sentinel) in runner._validate_args(key_schema, {"key": sentinel})
    record_path = tmp_path / "record.jsonl"
    assert _exit_code(_argv(_write_op(tmp_path), record_path, f"--arg=key={sentinel}")) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ad-mcp: run-operation failed: invalid_args" in captured.err
    refusals = _events(record_path, "refusal")
    assert [(e["error_type"], e["detail"]) for e in refusals] == [
        ("invalid_args", {"invalid": [{"arg": "key", "keyword": "type"}]})
    ]
    assert str(sentinel).encode() not in record_path.read_bytes()
    assert stub.calls == []


_REACH_CODE = (
    "def run(tools, args):\n"
    '    result = tools.call("external/lookup", {"key": args["key"], "x": 1})\n'
    '    return {"key": args["key"], "value": result["value"]}\n'
)
_CYCLE_DEFS = {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}}
_UNEVALUABLE_FAULTS = {
    "dangling": {"$ref": "#/$defs/missing"},
    "remote": {"$ref": "https://example.invalid/s.json"},
    "local_file": {"$ref": "other.json"},
    "cycle": {"$ref": "#/$defs/a"},
    "bad_keyword": {"type": 5},
}


@pytest.mark.parametrize("code", [_LOOKUP_CODE, _REACH_CODE], ids=["not_reaching", "reaching"])
@pytest.mark.parametrize("fault", list(_UNEVALUABLE_FAULTS))
def test_run_operation_refuses_unevaluable_pinned_schema(
    tmp_path, monkeypatch, capsys, fault, code
):
    """Fails if a pinned schema that cannot be evaluated lets a call reach the server."""
    schema = {
        "type": "object",
        "properties": {"key": {"type": "string"}, "x": _UNEVALUABLE_FAULTS[fault]},
        "required": ["key"],
    }
    if fault == "cycle":
        schema["$defs"] = _CYCLE_DEFS
    monkeypatch.setitem(_SCHEMAS, "lookup", schema)
    stub = _configure(monkeypatch, tmp_path, {"lookup": True})
    dependency = {
        "tool": "external/lookup",
        "schema_sha256": external_admission.listed_schema_sha256(schema),
        "effect_class": "read_only",
    }
    op_path = _write_op(tmp_path, code=code, dependencies=[dependency])
    record_path = tmp_path / "record.jsonl"
    assert _exit_code(_argv(op_path, record_path, '--arg=key="k-1"')) == 1
    assert [e["error_type"] for e in _events(record_path, "refusal")] == [
        "external_unevaluable_schema"
    ]
    assert _events(record_path, "tool_call") == []
    assert stub.calls == []
    capsys.readouterr()


def test_run_example_and_demo_records_keep_their_values(tmp_path, monkeypatch, capsys):
    """Fails if run-example or demo stops recording its input and output values."""
    monkeypatch.delenv(CONFIG_ENV, raising=False)
    example_path = tmp_path / "example.jsonl"
    cli.main(["run-example", "--record", str(example_path)])
    assert [e["intent_key"] for e in _events(example_path, "demand")] == [
        {"family": "invoices.sum_open_amount_by_customer", "parameters": {"customer_id": "c-001"}}
    ]
    assert [e["detail"] for e in _events(example_path, "result")] == [
        {"value": {"customer_id": "c-001", "open_amount_cents": 134999}}
    ]
    demo_path = tmp_path / "demo.jsonl"
    cli.main(["demo", "--store", str(tmp_path / "demo"), "--record", str(demo_path)])
    capsys.readouterr()
    demands = _events(demo_path, "demand")
    assert demands
    assert all("customer_id" in e["intent_key"]["parameters"] for e in demands)
    ok_results = [e for e in _events(demo_path, "result") if e["outcome"] == "ok"]
    assert ok_results
    assert all("value" in e["detail"] for e in ok_results)


def test_no_setting_or_flag_restores_values():
    """Fails if a setting or a run-operation flag appears that could restore recorded values."""
    assert not any("value" in f.name for f in dataclasses.fields(settings.Settings))
    ns = cli._build_parser().parse_args(["run-operation", "/x.json", "--record", "r.jsonl"])
    assert not any("value" in key for key in vars(ns))


def test_other_executor_settings_are_ignored(tmp_path, monkeypatch, capsys):
    """Fails if a setting selects any executor but Monty on this path."""
    monkeypatch.setenv("AD_MCP_CONTAINER_EXECUTOR", "1")
    used: list[str] = []
    monkeypatch.setattr(container_executor, "run", _raiser(used, "container_executor"))
    monkeypatch.setattr(executor, "run", _raiser(used, "executor"))
    _configure(monkeypatch, tmp_path, {"lookup": True})
    record_path = tmp_path / "record.jsonl"
    cli.main(_argv(_write_op(tmp_path), record_path, '--arg=key="k-1"'))
    assert json.loads(capsys.readouterr().out) == {"key": "k-1", "value": 7}
    assert used == []
    attempts = _events(record_path, "attempt")
    assert attempts
    assert all(e["executor"] == "monty_executor" for e in attempts)


def test_tool_listing_record_never_changes_run_operation(tmp_path, monkeypatch, capsys):
    """Fails if the tool-listing record, off, on or unwritable, changes run-operation's exit
    status, stdout or recorded outcomes, or an unwritable record costs more than one line."""
    observed: dict[str, tuple[int, str, list[tuple[Any, ...]]]] = {}
    stderr: dict[str, str] = {}
    for mode in ("off", "on", "unwritable"):
        sub = tmp_path / mode
        sub.mkdir()
        _configure(monkeypatch, sub, {"lookup": True, "other": True})
        if mode == "off":
            monkeypatch.delenv("AD_MCP_TOOL_LISTING_RECORD_PATH", raising=False)
        elif mode == "on":
            monkeypatch.setenv("AD_MCP_TOOL_LISTING_RECORD_PATH", str(sub / "tools.json"))
        else:
            (sub / "f").write_text("x")
            monkeypatch.setenv("AD_MCP_TOOL_LISTING_RECORD_PATH", str(sub / "f" / "tools.json"))
        code = _exit_code(
            _argv(_write_op(sub, code=_OTHER_CODE), sub / "r.jsonl", '--arg=key="k-1"')
        )
        captured = capsys.readouterr()
        outcomes = [
            (e["kind"], e.get("tool"), e.get("outcome"), e.get("error_type"))
            for e in record.read(sub / "r.jsonl")
            if e["kind"] in ("tool_call", "refusal", "result")
        ]
        observed[mode] = (code, captured.out, outcomes)
        stderr[mode] = captured.err
    assert observed["off"] == observed["on"] == observed["unwritable"]
    baseline = observed["off"][2]
    assert ("tool_call", "external/lookup", "ok", None) in baseline
    assert any(o[0] == "refusal" and o[3] == "external_pin_missing" for o in baseline)
    failed = {
        mode: [line for line in err.splitlines() if "tool_listing_record_failed" in line]
        for mode, err in stderr.items()
    }
    assert failed["off"] == []
    assert failed["on"] == []
    assert failed["unwritable"] == [
        "ad-mcp: tool_listing_record_failed: write_failed: NotADirectoryError"
    ]
    rest = [line for line in stderr["unwritable"].splitlines() if "tool_listing_record" not in line]
    assert rest == stderr["off"].splitlines()
    assert [m for m in ("off", "on", "unwritable") if (tmp_path / m / "tools.json").exists()] == [
        "on"
    ]



@pytest.mark.parametrize("where", ["path", "parent"])
def test_tool_listing_record_symlink_loop_never_changes_run_operation(
    tmp_path, monkeypatch, capsys, where
):
    """Fails if a symlink loop at the tool-listing record changes run-operation's exit status,
    stdout or recorded events, or costs more than one fixed stderr line."""
    observed: dict[str, tuple[int, str, list[tuple[Any, ...]]]] = {}
    stderr: dict[str, str] = {}
    for mode in ("off", "loop"):
        sub = tmp_path / mode
        sub.mkdir()
        _configure(monkeypatch, sub, {"lookup": True, "other": True})
        if mode == "off":
            monkeypatch.delenv("AD_MCP_TOOL_LISTING_RECORD_PATH", raising=False)
        else:
            (sub / "a").symlink_to(sub / "b")
            (sub / "b").symlink_to(sub / "a")
            location = sub / "a" if where == "path" else sub / "a" / "tools.json"
            monkeypatch.setenv("AD_MCP_TOOL_LISTING_RECORD_PATH", str(location))
        code = _exit_code(
            _argv(_write_op(sub, code=_OTHER_CODE), sub / "r.jsonl", '--arg=key="k-1"')
        )
        captured = capsys.readouterr()
        outcomes = [
            (e["kind"], e.get("tool"), e.get("outcome"), e.get("error_type"))
            for e in record.read(sub / "r.jsonl")
        ]
        observed[mode] = (code, captured.out, outcomes)
        stderr[mode] = captured.err
    assert observed["off"] == observed["loop"]
    failed = {
        mode: [line for line in err.splitlines() if "tool_listing_record_failed" in line]
        for mode, err in stderr.items()
    }
    assert failed["off"] == []
    assert failed["loop"] == ["ad-mcp: tool_listing_record_failed: symlink_loop"]
    assert "Traceback" not in stderr["loop"]
    assert str(tmp_path) not in failed["loop"][0]
    rest = [line for line in stderr["loop"].splitlines() if "tool_listing_record" not in line]
    assert rest == stderr["off"].splitlines()

def test_marked_result_is_an_error_tool_call_and_a_tool_error_to_the_operation(
    tmp_path, monkeypatch, capsys
):
    """Fails if a result carrying the error marker as a top-level key is not recorded as an
    error_marker_present tool call, or reaches the operation by another route than a
    server-flagged error."""
    flagged = tmp_path / "flagged"
    flagged.mkdir()
    _configure(monkeypatch, flagged, {"lookup": True}, _Stub(fail_call=True))
    assert _exit_code(_argv(_write_op(flagged), flagged / "r.jsonl", '--arg=key="k-1"')) == 1
    capsys.readouterr()
    flagged_results = [
        (e["outcome"], e.get("error_type")) for e in _events(flagged / "r.jsonl", "result")
    ]

    marked = tmp_path / "marked"
    marked.mkdir()
    stub = _configure(monkeypatch, marked, {"lookup": True}, _Stub(text=_MARKED))
    record_path = marked / "r.jsonl"
    assert _exit_code(_argv(_write_op(marked), record_path, '--arg=key="k-1"')) == 1
    assert capsys.readouterr().out == ""
    tool_calls = _events(record_path, "tool_call")
    assert [(e["tool"], e["outcome"], e.get("error_type")) for e in tool_calls] == [
        ("external/lookup", "error", "error_marker_present")
    ]
    assert len(stub.calls) == 1
    results = [(e["outcome"], e.get("error_type")) for e in _events(record_path, "result")]
    assert flagged_results == [("error", "server_flagged_error")]
    assert results == [("error", "error_marker_present")]
    assert results
    assert all(outcome != "ok" for outcome, _ in results)


@pytest.mark.parametrize(
    "make_stub",
    [lambda: _Stub(), lambda: _Stub(text=json.dumps({"value": 7}))],
    ids=["structured", "text"],
)
def test_unmarked_json_object_is_unchanged(tmp_path, monkeypatch, capsys, make_stub):
    """Fails if a result object without the error marker is not returned and recorded ok."""
    _configure(monkeypatch, tmp_path, {"lookup": True}, make_stub())
    record_path = tmp_path / "record.jsonl"
    assert cli.main(_argv(_write_op(tmp_path), record_path, '--arg=key="k-1"')) is None
    assert json.loads(capsys.readouterr().out) == {"key": "k-1", "value": 7}
    tool_calls = _events(record_path, "tool_call")
    assert [(e["tool"], e["outcome"], e.get("error_type")) for e in tool_calls] == [
        ("external/lookup", "ok", None)
    ]
    assert [e["outcome"] for e in _events(record_path, "result")] == ["ok"]


@pytest.mark.parametrize(
    ("text", "fail_call", "expected_outcome", "expected_error_type"),
    [
        (json.dumps({"value": 7, "inner": {"SYNTHETIC_ERROR": 1}}), False, "ok", None),
        (json.dumps(["SYNTHETIC_ERROR"]), False, "error", "json_text_not_object"),
        ("SYNTHETIC_ERROR: not json", False, "error", "non_json_text"),
        (json.dumps("SYNTHETIC_ERROR"), False, "error", "json_text_not_object"),
        (_MARKED, True, "error", "server_flagged_error"),
    ],
    ids=["nested", "list", "non_json", "json_string", "flagged"],
)
def test_marker_counts_only_as_a_top_level_object_key(
    tmp_path, monkeypatch, capsys, text, fail_call, expected_outcome, expected_error_type
):
    """Fails if the marker reclassifies anything but a top-level key of a result object, or
    displaces an earlier reason."""
    _configure(monkeypatch, tmp_path, {"lookup": True}, _Stub(fail_call=fail_call, text=text))
    record_path = tmp_path / "record.jsonl"
    argv = _argv(_write_op(tmp_path), record_path, '--arg=key="k-1"')
    if expected_outcome == "ok":
        assert cli.main(argv) is None
        assert json.loads(capsys.readouterr().out) == {"key": "k-1", "value": 7}
    else:
        assert _exit_code(argv) == 1
        assert capsys.readouterr().out == ""
    tool_calls = _events(record_path, "tool_call")
    assert [(e["tool"], e["outcome"], e.get("error_type")) for e in tool_calls] == [
        ("external/lookup", expected_outcome, expected_error_type)
    ]


_DETAIL_LOCATIONS = {
    "code": ["error", "code"],
    "status": ["error", "status"],
    "retryable": ["error", "retryable"],
}
_DETAIL_ERROR = {"code": "RATE_LIMITED", "status": 429, "retryable": True}


def _detail_text(error: Any = None) -> str:
    return json.dumps(
        {
            "SYNTHETIC_ERROR": _FAILURE_SENTINEL,
            "error": _DETAIL_ERROR if error is None else error,
            "code": "TOP_LEVEL",
            "status": 500,
            "retryable": False,
            "sibling": {"code": "SIBLING", "status": 503, "retryable": False},
        }
    )


def _add_error_detail(tmp_path: Path, locations: dict[str, list[str]]) -> None:
    config_path = tmp_path / "external-server.json"
    data = json.loads(config_path.read_text())
    data["error_detail"] = locations
    config_path.write_text(json.dumps(data))


def _run_marked(tmp_path, monkeypatch, capsys, text: str, with_detail: bool):
    _configure(monkeypatch, tmp_path, {"lookup": True}, _Stub(text=text))
    if with_detail:
        _add_error_detail(tmp_path, _DETAIL_LOCATIONS)
    record_path = tmp_path / "record.jsonl"
    assert _exit_code(_argv(_write_op(tmp_path), record_path, '--arg=key="k-1"')) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    return captured, record_path


def _detail_line(carried: dict[str, Any]) -> str:
    return "ad-mcp: run-operation: error_detail: " + json.dumps(carried, sort_keys=True)


def test_error_detail_reaches_output_and_record(tmp_path, monkeypatch, capsys):
    """Fails if the configured code, status and retry flag of a marked result do not reach
    stderr and its tool_call event, or if any other result value reaches either."""
    captured, record_path = _run_marked(tmp_path, monkeypatch, capsys, _detail_text(), True)
    carried = {"excluded": {}, "values": {"code": "RATE_LIMITED", "retryable": True, "status": 429}}
    assert captured.err.splitlines() == [
        _detail_line(carried),
        "ad-mcp: run-operation failed: error_marker_present",
    ]
    tool_calls = _events(record_path, "tool_call")
    assert len(tool_calls) == 1
    assert tool_calls[0]["detail"]["error_detail"] == carried
    record_text = record_path.read_text()
    for absent in ("TOP_LEVEL", "SIBLING", _FAILURE_SENTINEL):
        assert absent not in captured.err
        assert absent not in record_text
    # Ids, timestamps and latencies may hold any digits, so the numbers are checked only
    # where the carried detail is written.
    for absent in ("500", "503"):
        assert absent not in captured.err
        assert absent not in json.dumps(tool_calls[0]["detail"]["error_detail"])


def test_error_detail_keeps_the_operation_view(tmp_path, monkeypatch, capsys):
    """Fails if carrying the detail changes the tool_call or result classification."""
    _, record_path = _run_marked(tmp_path, monkeypatch, capsys, _detail_text(), True)
    tool_calls = _events(record_path, "tool_call")
    assert [(e["outcome"], e.get("error_type")) for e in tool_calls] == [
        ("error", "error_marker_present")
    ]
    results = [(e["outcome"], e.get("error_type")) for e in _events(record_path, "result")]
    assert results == [("error", "error_marker_present")]


_EXCLUSION_CASES = {
    "missing": (
        {"status": 429, "retryable": True},
        "code",
        error_detail.ExclusionReason.MISSING,
    ),
    "status_string": (
        {**_DETAIL_ERROR, "status": _FAILURE_SENTINEL},
        "status",
        error_detail.ExclusionReason.WRONG_TYPE,
    ),
    "retry_string": (
        {**_DETAIL_ERROR, "retryable": "true"},
        "retryable",
        error_detail.ExclusionReason.WRONG_TYPE,
    ),
    "oversize_code": (
        {**_DETAIL_ERROR, "code": "A" * 65},
        "code",
        error_detail.ExclusionReason.OUT_OF_BOUNDS,
    ),
    "non_identifier_code": (
        {**_DETAIL_ERROR, "code": "rate-limited"},
        "code",
        error_detail.ExclusionReason.NOT_IDENTIFIER,
    ),
    "credential_code": (
        {**_DETAIL_ERROR, "code": _SECRET},
        "code",
        error_detail.ExclusionReason.CONTAINS_CREDENTIAL,
    ),
}


@pytest.mark.parametrize("case", list(_EXCLUSION_CASES), ids=list(_EXCLUSION_CASES))
def test_error_detail_exclusions_are_typed(tmp_path, monkeypatch, capsys, case):
    """Fails if an unusable value is carried, or is not named by its typed reason in stderr
    and the record, or if the server's text or the credential reaches either."""
    error, name, reason = _EXCLUSION_CASES[case]
    captured, record_path = _run_marked(tmp_path, monkeypatch, capsys, _detail_text(error), True)
    prefix = "ad-mcp: run-operation: error_detail: "
    lines = [line for line in captured.err.splitlines() if line.startswith(prefix)]
    assert len(lines) == 1
    printed = json.loads(lines[0][len(prefix) :])
    (tool_call,) = _events(record_path, "tool_call")
    recorded = tool_call["detail"]["error_detail"]
    for carried in (printed, recorded):
        assert carried["excluded"][name] == reason.value
        assert name not in carried["values"]
    record_text = record_path.read_text()
    for absent in (_FAILURE_SENTINEL, _SECRET):
        assert absent not in captured.err + captured.out
        assert absent not in record_text


def _normalized(record_path: Path) -> list[tuple[Any, ...]]:
    return [
        (e["kind"], e.get("outcome"), e.get("error_type"), e.get("tool"))
        for e in record.read(record_path)
    ]


def test_error_detail_absent_is_unchanged(tmp_path, monkeypatch, capsys):
    """Regression lock: fails if a config without error_detail changes stderr, stdout, the
    exit code, the tool_call detail or the event sequence of a marked result."""
    off = tmp_path / "off"
    off.mkdir()
    captured, off_record = _run_marked(off, monkeypatch, capsys, _detail_text(), False)
    assert captured.err == "ad-mcp: run-operation failed: error_marker_present\n"
    (tool_call,) = _events(off_record, "tool_call")
    assert set(tool_call["detail"]) == {"execution_id"}

    on = tmp_path / "on"
    on.mkdir()
    _, on_record = _run_marked(on, monkeypatch, capsys, _detail_text(), True)
    assert _normalized(off_record) == _normalized(on_record)


def test_error_detail_on_leaves_success_unchanged(tmp_path, monkeypatch, capsys):
    """Fails if the field changes the output or the record of an unmarked result."""
    _configure(monkeypatch, tmp_path, {"lookup": True})
    _add_error_detail(tmp_path, _DETAIL_LOCATIONS)
    record_path = tmp_path / "record.jsonl"
    assert cli.main(_argv(_write_op(tmp_path), record_path, '--arg=key="k-1"')) is None
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"key": "k-1", "value": 7}
    assert "error_detail" not in captured.err
    (tool_call,) = _events(record_path, "tool_call")
    assert set(tool_call["detail"]) == {"execution_id"}


def test_no_child_is_left_behind(tmp_path, monkeypatch, capsys):
    """Fails if a success, a gateway refusal or an execution error leaves a child process."""
    before = _children()

    success = tmp_path / "success"
    success.mkdir()
    stub = _configure(monkeypatch, success, {"lookup": True})
    cli.main(_argv(_write_op(success), success / "r.jsonl", '--arg=key="k-1"'))
    assert _children() - before == set()
    assert stub.children - before

    refused = tmp_path / "refused"
    refused.mkdir()
    _configure(monkeypatch, refused, {"lookup": True, "other": True})
    op_path = _write_op(refused, code=_OTHER_CODE)
    assert _exit_code(_argv(op_path, refused / "r.jsonl", '--arg=key="k-1"')) == 1
    refusals = _events(refused / "r.jsonl", "refusal")
    assert [e["error_type"] for e in refusals] == ["external_pin_missing"]
    assert _children() - before == set()

    failed = tmp_path / "failed"
    failed.mkdir()
    stub = _configure(monkeypatch, failed, {"lookup": True}, _Stub(fail_call=True))
    assert _exit_code(_argv(_write_op(failed), failed / "r.jsonl", '--arg=key="k-1"')) == 1
    assert stub.calls == ["lookup"]
    assert _children() - before == set()
    capsys.readouterr()


def test_not_configured_exits_two_and_opens_nothing(tmp_path, monkeypatch, capsys):
    """Fails if run-operation without a config does anything but exit 2 with not_configured."""
    monkeypatch.delenv(CONFIG_ENV, raising=False)
    opened: list[str] = []
    monkeypatch.setattr(pin_entries, "_default_transport", _raiser(opened, "transport"))
    monkeypatch.setattr(http_transport, "open_session", _raiser(opened, "open_session"))
    record_path = tmp_path / "record.jsonl"
    assert _exit_code(_argv(_write_op(tmp_path), record_path, '--arg=key="k-1"')) == 2
    captured = capsys.readouterr()
    assert "not_configured" in captured.err
    assert captured.out == ""
    assert opened == []
    assert not record_path.exists()


def test_other_commands_never_reach_run_operation(tmp_path, monkeypatch, capsys):
    """Fails if run-example, list-operations, demo or pin-entries changes behaviour or
    reaches the run-operation loader or transport."""
    monkeypatch.delenv(CONFIG_ENV, raising=False)
    reached: list[str] = []
    monkeypatch.setattr(operation_file, "load_operation", _raiser(reached, "load_operation"))
    monkeypatch.setattr(operation_file, "parse_arguments", _raiser(reached, "parse_arguments"))
    monkeypatch.setattr(pin_entries, "_default_transport", _raiser(reached, "transport"))

    cli.main(["run-example", "--record", str(tmp_path / "example.jsonl")])
    assert json.loads(capsys.readouterr().out) == {
        "customer_id": "c-001",
        "open_amount_cents": 134999,
    }

    store_root = tmp_path / "store"
    operation = json.loads(_EXAMPLE.read_text())
    store.put(store_root, operation)
    cli.main(["list-operations", "--store", str(store_root), "--session", "me"])
    assert json.loads(capsys.readouterr().out) == store.find(store_root, "me")

    demo_argv = ["demo", "--store", str(tmp_path / "demo"), "--record"]
    assert cli.main([*demo_argv, str(tmp_path / "demo.jsonl")]) is None
    assert type(json.loads(capsys.readouterr().out)) is dict

    assert _exit_code(["pin-entries"]) == 2
    assert "not_configured" in capsys.readouterr().err
    assert reached == []


_FAILURE_CASES = {
    "flagged": (lambda: _Stub(fail_call=True, text=_FAILURE_SENTINEL), "server_flagged_error"),
    "marked": (
        lambda: _Stub(text=json.dumps({"SYNTHETIC_ERROR": _FAILURE_SENTINEL, "value": 7})),
        "error_marker_present",
    ),
    "http_500": (lambda: _Stub(transport_failure="http_500"), "transport_http_error"),
    "not_json": (lambda: _Stub(transport_failure="not_json"), "transport_unparseable_response"),
    "app_raises": (lambda: _Stub(transport_failure="app_raises"), "transport_connection_closed"),
}
_TRANSPORT_CASES = {"http_500", "not_json", "app_raises"}


@pytest.mark.parametrize("case", list(_FAILURE_CASES), ids=list(_FAILURE_CASES))
def test_tool_failure_reason_reaches_message_and_events(tmp_path, monkeypatch, capsys, case):
    """Fails if a failed tool call's typed reason does not reach the failure message and every
    event of the run, or if the server's own text reaches either."""
    make_stub, reason = _FAILURE_CASES[case]
    _configure(monkeypatch, tmp_path, {"lookup": True}, make_stub())
    record_path = tmp_path / "r.jsonl"
    assert _exit_code(_argv(_write_op(tmp_path), record_path, '--arg=key="k-1"')) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"ad-mcp: run-operation failed: {reason}\n"
    assert [e["kind"] for e in record.read(record_path)] == [
        "demand",
        "tool_call",
        "attempt",
        "result",
    ]
    for kind in ("attempt", "result"):
        assert [(e["outcome"], e.get("error_type")) for e in _events(record_path, kind)] == [
            ("error", reason)
        ]
    assert [
        (e["tool"], e["outcome"], e.get("error_type")) for e in _events(record_path, "tool_call")
    ] == [("external/lookup", "error", reason)]
    assert _FAILURE_SENTINEL not in captured.err + captured.out
    assert _FAILURE_SENTINEL.encode() not in record_path.read_bytes()
    if case in _TRANSPORT_CASES:
        assert reason in {k.value for k in external_admission.TransportKind}


def test_tool_failure_reasons_are_distinct_and_typed():
    """Fails if two failure cases share a reason or a reason is a bare exception class name."""
    reasons = {reason for _, reason in _FAILURE_CASES.values()}
    assert len(reasons) == 5
    assert "Exception" not in reasons


def test_unrecognised_call_failure_is_transport_unknown():
    """Fails if a failure with no mapped SDK code gets any kind but transport_unknown, or if
    the kind is not read through an exception group."""
    kind = http_transport._call_failure_kind
    unknown = external_admission.TransportKind.UNKNOWN
    assert kind(ValueError(_FAILURE_SENTINEL)) is unknown
    assert kind(MCPError(METHOD_NOT_FOUND, _FAILURE_SENTINEL)) is unknown
    assert (
        kind(ExceptionGroup("g", [MCPError(PARSE_ERROR, "x")]))
        is external_admission.TransportKind.UNPARSEABLE_RESPONSE
    )
    assert str(external_admission.ExternalCallError(unknown)) == "transport_unknown"


def test_run_operation_default_bound_refuses_oversize(tmp_path, monkeypatch, capsys):
    """Fails if run-operation returns an over-bound value while the setting is unset."""
    monkeypatch.delenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", raising=False)
    _configure(monkeypatch, tmp_path, {"lookup": True})
    monkeypatch.setattr(cli, "DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES", 16)
    record_path = tmp_path / "record.jsonl"
    assert _exit_code(_argv(_write_op(tmp_path), record_path, '--arg=key="k-1"')) == 1
    captured = capsys.readouterr()
    assert "ad-mcp: run-operation failed: return_size_limit" in captured.err
    assert captured.out == ""
    [refusal] = [
        e for e in _events(record_path, "refusal") if e["error_type"] == "return_size_limit"
    ]
    assert refusal["detail"]["limit_bytes"] == 16
    assert [e["outcome"] for e in _events(record_path, "result")] == ["error"]


def test_run_operation_setting_raises_default_bound(tmp_path, monkeypatch, capsys):
    """Fails if a set value above the default stops winning over it on run-operation."""
    monkeypatch.delenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", raising=False)
    _configure(monkeypatch, tmp_path, {"lookup": True})
    monkeypatch.setattr(cli, "DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES", 16)
    monkeypatch.setenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", "100000")
    record_path = tmp_path / "record.jsonl"
    assert cli.main(_argv(_write_op(tmp_path), record_path, '--arg=key="k-1"')) is None
    assert json.loads(capsys.readouterr().out) == {"key": "k-1", "value": 7}
    refusals = _events(record_path, "refusal")
    assert [e for e in refusals if e["error_type"] == "return_size_limit"] == []


def test_run_operation_setting_lowers_default_bound(tmp_path, monkeypatch, capsys):
    """Fails if a set value below the default stops winning over it on run-operation."""
    monkeypatch.delenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", raising=False)
    _configure(monkeypatch, tmp_path, {"lookup": True})
    monkeypatch.setenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", "16")
    record_path = tmp_path / "record.jsonl"
    assert _exit_code(_argv(_write_op(tmp_path), record_path, '--arg=key="k-1"')) == 1
    assert "ad-mcp: run-operation failed: return_size_limit" in capsys.readouterr().err
    [refusal] = [
        e for e in _events(record_path, "refusal") if e["error_type"] == "return_size_limit"
    ]
    assert refusal["detail"]["limit_bytes"] == 16


def test_run_operation_refuses_overrun_args_check_in_time(tmp_path, monkeypatch, capsys):
    """Fails if an overrunning args check reaches the server, runs long or leaks a value."""
    schema = {
        "type": "object",
        "properties": {"key": {"type": "string", "pattern": "^(a+)+$"}},
        "required": ["key"],
    }
    monkeypatch.setitem(_SCHEMAS, "lookup", schema)
    stub = _configure(monkeypatch, tmp_path, {"lookup": True})
    dependency = {
        "tool": "external/lookup",
        "schema_sha256": external_admission.listed_schema_sha256(schema),
        "effect_class": "read_only",
    }
    op_path = _write_op(tmp_path, dependencies=[dependency])
    record_path = tmp_path / "record.jsonl"
    stuck = "a" * 40 + "!"
    start = time.monotonic()
    assert _exit_code(_argv(op_path, record_path, f'--arg=key="{stuck}"')) == 1
    elapsed = time.monotonic() - start
    assert elapsed < bounded_validation.ARGS_CHECK_TIME_LIMIT_S + 3.0
    assert elapsed < cli._RUN_TIMEOUT_S
    assert [e["error_type"] for e in _events(record_path, "refusal")] == [
        "external_args_check_timeout"
    ]
    assert _events(record_path, "tool_call") == []
    assert stub.calls == []
    text = record_path.read_text()
    for leaked in (stuck, "a" * 40, "(a+)+", "does not match"):
        assert leaked not in text
    capsys.readouterr()


def test_kill_process_group_reaps_a_child_that_exited_first(monkeypatch):
    """Fails if macOS's PermissionError from killpg on an exited, unreaped child escapes."""

    def not_permitted(pgid: int, sig: int) -> None:
        raise PermissionError

    proc = subprocess.Popen([sys.executable, "-I", "-c", "pass"], start_new_session=True)
    monkeypatch.setattr(executor.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(executor.os, "killpg", not_permitted)
    executor._kill_process_group(proc)
    assert proc.returncode is not None
