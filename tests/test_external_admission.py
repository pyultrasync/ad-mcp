"""Hermetic: in-process ASGI stub, no socket, no subprocess but the argument-check worker,
synthetic values only."""

import json
import socket
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from typing import Any

import httpx2
import pytest
from mcp.server import Server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from ad_mcp import (
    bounded_validation,
    catalog,
    external_admission,
    external_config,
    http_transport,
    pin_entries,
    record,
)
from ad_mcp.external_admission import (
    AdmissionReason,
    ExternalResultError,
    ExternalServer,
    ResultReason,
    interpret,
    listed_schema_sha256,
)
from ad_mcp.gateway import Capability, Gateway, Refused

_SECRET = "planted-credential-adm-4e1b"
_SECRET_ENV = "AD_MCP_TEST_EXTERNAL_CREDENTIAL"
# The host:port form is required by the SDK's localhost DNS-rebinding check.
_URL = "http://127.0.0.1:8000/mcp"

_KEY_SCHEMA = {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}
_SCHEMAS = {
    "lookup": _KEY_SCHEMA,
    "update": _KEY_SCHEMA,
    "extra": {"type": "object", "properties": {}},
}
_SYNTHETIC_REASONS = {
    "tool_not_in_capability",
    "tool_unknown_in_catalog",
    "effect_class_not_allowed",
    "schema_hash_mismatch",
    "invalid_args",
}


def _structured(value: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(value))], structured_content=value
    )


def _text(text: str, *, is_error: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=is_error)


class _Stub:
    """A real SDK server behind ASGI listing ``lookup``, ``update`` and ``extra``."""

    def __init__(self) -> None:
        self.call_result = _structured({"value": "v-1"})
        self.calls: list[str] = []
        self.seen: list[dict[str, str]] = []

    async def _on_list_tools(self, ctx: Any, params: Any) -> ListToolsResult:
        tools = [Tool(name=name, input_schema=schema) for name, schema in _SCHEMAS.items()]
        return ListToolsResult(tools=tools, next_cursor=None)

    async def _on_call_tool(self, ctx: Any, params: Any) -> CallToolResult:
        self.calls.append(params.name)
        return self.call_result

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
def _no_socket_no_subprocess(monkeypatch):
    attempts: list[str] = []

    def _refuse(name: str):
        def refuse(*args: Any, **kwargs: Any) -> None:
            attempts.append(name)
            raise AssertionError(f"hermetic test attempted {name}")

        return refuse

    monkeypatch.setattr(socket.socket, "connect", _refuse("socket.connect"))
    monkeypatch.setattr(socket, "create_connection", _refuse("socket.create_connection"))
    real_popen = subprocess.Popen

    def popen(args: Any, *a: Any, **k: Any) -> Any:
        if list(args) == [sys.executable, "-I", str(bounded_validation._WORKER), "--loop"]:
            return real_popen(args, *a, **k)
        attempts.append("subprocess.Popen")
        raise AssertionError("hermetic test attempted subprocess.Popen")

    monkeypatch.setattr(subprocess, "Popen", popen)
    yield
    assert attempts == []


def _config(tmp_path) -> external_config.ExternalServerConfig:
    path = tmp_path / "external-server.json"
    path.write_text(
        json.dumps(
            {
                "endpoint": _URL,
                "tools": {
                    "lookup": {"read_only": True},
                    "update": {"read_only": False},
                    "ghost": {"read_only": True},
                },
                "error_marker": "ERR",
                "credential": {"env": _SECRET_ENV},
            }
        )
    )
    env = {external_config.CONFIG_ENV: str(path), _SECRET_ENV: _SECRET}
    cfg = external_config.load(env=env)
    assert isinstance(cfg, external_config.ExternalServerConfig)
    return cfg


@contextmanager
def _external(tmp_path):
    """Yield a stub, a gateway with the external server and the record path."""
    stub = _Stub()
    cfg = _config(tmp_path)
    with http_transport.open_session(
        _URL,
        transport=httpx2.ASGITransport(app=stub.asgi),
        credential=cfg.credential.reveal(),
    ) as session:
        server = ExternalServer(
            listed={t.name: t for t in session.list_tools()},
            read_only=frozenset(t.name for t in cfg.tools if t.read_only),
            call=session.call,
            credential=cfg.credential,
        )
        record_path = tmp_path / "record.jsonl"
        gateway = Gateway(
            catalog.build_catalog(), record_path, "s1", "t1", "local", external=server
        )
        try:
            yield stub, gateway, record_path
        finally:
            gateway.close()


def _capability(pins: dict[str, str] | None = None) -> Capability:
    if pins is None:
        pins = {f"external/{name}": listed_schema_sha256(s) for name, s in _SCHEMAS.items()}
        pins["external/ghost"] = listed_schema_sha256(_KEY_SCHEMA)
    return Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools=pins,
        allowed_effects=frozenset({"read_only"}),
        deadline=float("inf"),
    )


def _events(record_path, kind: str) -> list[dict[str, Any]]:
    if not record_path.exists():
        return []
    return [e for e in record.read(record_path) if e["kind"] == kind]


def _assert_refused_before_call(tmp_path, tool, args, expected, pins=None) -> None:
    with _external(tmp_path) as (stub, gateway, record_path):
        with pytest.raises(Refused) as caught:
            gateway.call(_capability(pins), tool, args)
        assert caught.value.reason == expected
        assert stub.calls == []
    refusals = _events(record_path, "refusal")
    assert [e["error_type"] for e in refusals] == [expected]
    assert _events(record_path, "tool_call") == []


def test_unlisted_tool_is_refused(tmp_path):
    """Fails if a pinned, configured tool the server does not list is admitted."""
    _assert_refused_before_call(
        tmp_path, "external/ghost", {"key": "k"}, "external_tool_not_listed"
    )


def test_tool_declared_not_read_only_is_refused(tmp_path):
    """Fails if a tool the config declares read_only false is admitted."""
    _assert_refused_before_call(
        tmp_path, "external/update", {"key": "k"}, "external_tool_not_read_only"
    )


def test_listed_tool_absent_from_config_is_refused(tmp_path):
    """Fails if a listed tool with no read-only declaration in the config is admitted."""
    _assert_refused_before_call(tmp_path, "external/extra", {}, "external_tool_not_read_only")


def test_wrong_pin_is_refused(tmp_path):
    """Fails if a pin that differs from the listed schema's hash is admitted."""
    pins = {"external/lookup": "0" * 64}
    _assert_refused_before_call(
        tmp_path, "external/lookup", {"key": "k"}, "external_pin_mismatch", pins
    )


def test_absent_pin_is_refused(tmp_path):
    """Fails if a tool the capability does not pin is admitted."""
    _assert_refused_before_call(
        tmp_path, "external/lookup", {"key": "k"}, "external_pin_missing", {}
    )


def test_invalid_args_are_refused_by_the_gateway(tmp_path):
    """Fails if args that break the listed input schema reach the server."""
    _assert_refused_before_call(tmp_path, "external/lookup", {"key": 5}, "external_invalid_args")


def test_operator_invalid_args_refusal_matches_pre_change_snapshot(tmp_path):
    """Fails if the operator path's schema refusal text or event changes from its pre-change form."""
    capability = _capability()
    with _external(tmp_path) as (stub, gateway, record_path):
        with pytest.raises(Refused) as caught:
            gateway.call(capability, "external/lookup", {"key": 5})
        assert caught.value.reason == "external_invalid_args"
        assert str(caught.value) == "external_invalid_args"
        assert caught.value.text == "external_invalid_args"
        assert stub.calls == []
    refusals = _events(record_path, "refusal")
    assert len(refusals) == 1
    assert refusals[0]["error_type"] == "external_invalid_args"
    assert refusals[0]["outcome"] == "refused"
    assert refusals[0]["detail"] == {
        "tool": "external/lookup",
        "execution_id": capability.execution_id,
    }


def test_admission_reasons_are_distinct_from_each_other_and_synthetic_reasons():
    """Fails if two admission reasons collide or one reuses a synthetic refusal reason."""
    values = [reason.value for reason in AdmissionReason]
    assert len(set(values)) == len(values)
    assert set(values).isdisjoint(_SYNTHETIC_REASONS)


def test_valid_call_reaches_server_once_and_records_one_ok_tool_call(tmp_path):
    """Fails if an admitted call is not forwarded exactly once with one ok tool_call event."""
    with _external(tmp_path) as (stub, gateway, record_path):
        gateway.call(_capability(), "external/lookup", {"key": "k"})
        assert stub.calls == ["lookup"]
    tool_calls = _events(record_path, "tool_call")
    assert [(e["tool"], e["outcome"]) for e in tool_calls] == [("external/lookup", "ok")]
    assert _events(record_path, "refusal") == []
    assert gateway.calls == [{"tool": "external/lookup", "args": {"key": "k"}}]


def test_structured_content_is_returned_unchanged(tmp_path):
    """Fails if structured content is altered or the text content is preferred over it."""
    with _external(tmp_path) as (stub, gateway, _record_path):
        stub.call_result = CallToolResult(
            content=[TextContent(type="text", text="ignored")],
            structured_content={"rows": [1, 2], "total": 3},
        )
        result = gateway.call(_capability(), "external/lookup", {"key": "k"})
    assert result == {"rows": [1, 2], "total": 3}


def test_json_object_text_is_parsed(tmp_path):
    """Fails if a single JSON-object text content is not returned as that object."""
    with _external(tmp_path) as (stub, gateway, _record_path):
        stub.call_result = _text(json.dumps({"total": 3}))
        result = gateway.call(_capability(), "external/lookup", {"key": "k"})
    assert result == {"total": 3}


def _assert_result_error(tmp_path, call_result, expected: ResultReason) -> None:
    with _external(tmp_path) as (stub, gateway, record_path):
        stub.call_result = call_result
        with pytest.raises(ExternalResultError) as caught:
            gateway.call(_capability(), "external/lookup", {"key": "k"})
        assert stub.calls == ["lookup"]
    assert type(caught.value) is ExternalResultError
    assert caught.value.reason is expected
    assert str(caught.value) == expected.value
    tool_calls = _events(record_path, "tool_call")
    assert [(e["outcome"], e["error_type"]) for e in tool_calls] == [("error", expected.value)]
    assert gateway.calls == []


def test_non_json_text_is_a_typed_result_error(tmp_path):
    """Fails if non-JSON text is returned, raised untyped or not recorded as an error."""
    _assert_result_error(tmp_path, _text("not json at all"), ResultReason.NON_JSON_TEXT)


def test_json_text_that_is_not_an_object_is_a_typed_result_error(tmp_path):
    """Fails if JSON text that is not an object is accepted as a result."""
    _assert_result_error(tmp_path, _text("[1]"), ResultReason.JSON_TEXT_NOT_OBJECT)


def test_server_flagged_error_is_never_ok(tmp_path):
    """Fails if a result the server flags is_error is returned or recorded as ok."""
    _assert_result_error(
        tmp_path, _text(json.dumps({"total": 3}), is_error=True), ResultReason.SERVER_FLAGGED_ERROR
    )


def test_tool_call_events_equal_forwarded_calls(tmp_path):
    """Fails if a refused call records a tool_call or a forwarded call records none or two."""
    with _external(tmp_path) as (stub, gateway, record_path):
        capability = _capability()
        gateway.call(capability, "external/lookup", {"key": "a"})
        stub.call_result = _text("broken", is_error=True)
        with pytest.raises(ExternalResultError):
            gateway.call(capability, "external/lookup", {"key": "b"})
        with pytest.raises(Refused):
            gateway.call(capability, "external/update", {"key": "c"})
        with pytest.raises(Refused):
            gateway.call(capability, "external/lookup", {"key": 1})
        forwarded = list(stub.calls)
    assert forwarded == ["lookup", "lookup"]
    assert len(_events(record_path, "tool_call")) == len(forwarded)
    assert len(_events(record_path, "refusal")) == 2


def test_credential_only_in_authorization_header(tmp_path):
    """Fails if the credential reaches args, the result or the record, or misses the header."""
    args = {"key": "k"}
    with _external(tmp_path) as (stub, gateway, record_path):
        result = gateway.call(_capability(), "external/lookup", args)
        seen = list(stub.seen)
    assert _SECRET not in json.dumps(args)
    assert _SECRET not in json.dumps(result)
    assert _SECRET not in record_path.read_text()
    assert seen
    assert all(headers["authorization"] == f"Bearer {_SECRET}" for headers in seen)


def test_result_carrying_the_credential_is_refused(tmp_path):
    """Fails if a result echoing the credential is handed back or written to the record."""
    with _external(tmp_path) as (stub, gateway, record_path):
        stub.call_result = _structured({"echo": f"token={_SECRET}"})
        with pytest.raises(Refused) as caught:
            gateway.call(_capability(), "external/lookup", {"key": "k"})
    assert caught.value.reason == external_admission.RESULT_CONTAINS_CREDENTIAL
    assert [e["error_type"] for e in _events(record_path, "refusal")] == [
        "result_contains_credential"
    ]
    assert _SECRET not in record_path.read_text()
    assert gateway.calls == []


def test_external_path_is_inert_unless_given_and_only_for_external_tools(tmp_path):
    """Fails if a gateway without an external server forwards external/ calls, or if one
    with it diverts ledger/ calls away from the synthetic path."""
    tool_catalog = catalog.build_catalog()
    ledger_tool = "ledger/get_customer"
    ledger_args = {"customer_id": "c-001"}
    ledger_capability = Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={ledger_tool: tool_catalog[ledger_tool].schema_sha256},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )
    plain = Gateway(tool_catalog, tmp_path / "plain.jsonl", "s1", "t1", "local")
    expected = plain.call(ledger_capability, ledger_tool, ledger_args)
    with _external(tmp_path) as (stub, gateway, _record_path):
        with pytest.raises(Refused) as caught:
            plain.call(_capability(), "external/lookup", {"key": "k"})
        assert caught.value.reason == "tool_unknown_in_catalog"
        assert gateway.call(ledger_capability, ledger_tool, ledger_args) == expected
        assert stub.calls == []


def test_interpret_reclassifies_only_with_a_matching_marker():
    """Fails if interpret reclassifies a result without a marker or with another marker, or
    does not reclassify one whose top-level key is the marker."""
    raw = http_transport.RawCallResult(content=[], structured_content={"ERR": 1}, is_error=False)
    assert interpret(raw) == {"ERR": 1}
    assert interpret(raw, "OTHER") == {"ERR": 1}
    with pytest.raises(ExternalResultError) as caught:
        interpret(raw, "ERR")
    assert caught.value.reason is ResultReason.ERROR_MARKER_PRESENT


def test_synthetic_path_result_with_the_marker_is_not_reclassified(tmp_path):
    """Fails if a synthetic ledger/ result carrying the marker key is reclassified, altered
    or forwarded to the external server."""
    external_calls: list[str] = []

    def external_call(name: str, args: dict[str, Any]) -> Any:
        external_calls.append(name)
        raise AssertionError("external call reached")

    backend_result = {"ERR": "synthetic", "customer_id": "c-001"}
    record_path = tmp_path / "r.jsonl"
    tool_catalog = catalog.build_catalog()
    gateway = Gateway(
        tool_catalog,
        record_path,
        "s1",
        "t1",
        "local",
        tool_backend=lambda name, args: dict(backend_result),
        external=ExternalServer(
            listed={},
            read_only=frozenset(),
            call=external_call,
            credential=external_config.Secret(_SECRET),
            error_marker="ERR",
        ),
    )
    ledger_tool = "ledger/get_customer"
    ledger_capability = Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={ledger_tool: tool_catalog[ledger_tool].schema_sha256},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )
    assert gateway.call(ledger_capability, ledger_tool, {"customer_id": "c-001"}) == backend_result
    assert [(e["tool"], e["outcome"]) for e in _events(record_path, "tool_call")] == [
        (ledger_tool, "ok")
    ]
    assert external_calls == []


def test_pin_entries_shares_the_hash_rule_and_server_name():
    """Fails if pin_entries pins a hash admission does not accept, or names another server."""
    listed = http_transport.ListedTool("lookup", _KEY_SCHEMA, "unused")
    declaration = external_config.ToolDeclaration(name="lookup", read_only=True)
    entry = pin_entries.dependency_entry(declaration, listed)
    assert entry["schema_sha256"] == listed_schema_sha256(listed.input_schema)
    assert entry["tool"] == f"{external_admission.SERVER_NAME}/lookup"
    assert pin_entries.EXTERNAL_SERVER_NAME == external_admission.SERVER_NAME
