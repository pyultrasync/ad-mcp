"""The external_unevaluable_schema refusal: a pinned input schema that cannot be evaluated
from the document alone refuses every call, fetches nothing and records one refusal.

Hermetic: no transport, no subprocess, no network; every value is synthetic.
"""

from __future__ import annotations

import builtins
import contextlib
import io
import os
import pathlib
import socket
import urllib.request
import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jsonschema
import pytest

from ad_mcp import (
    catalog,
    discovered_admission,
    external_admission,
    record,
    schema_evaluability,
)
from ad_mcp.external_admission import AdmissionReason, ExternalServer, listed_schema_sha256
from ad_mcp.external_config import Secret
from ad_mcp.gateway import Capability, Gateway, Refused

_KEY_SCHEMA = {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}


def _with_x(fault: Any, **extra: Any) -> dict[str, Any]:
    schema = {
        "type": "object",
        "properties": {"key": {"type": "string"}, "x": fault},
        "required": ["key"],
    }
    schema.update(extra)
    return schema


_FAULTS: dict[str, dict[str, Any]] = {
    "dangling": _with_x({"$ref": "#/$defs/missing"}),
    "remote": _with_x({"$ref": "https://example.invalid/s.json"}),
    "file_uri": _with_x({"$ref": "file:///nonexistent/ad-mcp-other.json"}),
    "relative": _with_x({"$ref": "other.json"}),
    "cycle": _with_x(
        {"$ref": "#/$defs/a"},
        **{"$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}}},
    ),
    "root_self": {"type": "object", "$ref": "#"},
    "allof_self": {"type": "object", "allOf": [{"$ref": "#"}]},
    "bad_type": _with_x({"type": 5}),
    "bad_minlength": _with_x({"minLength": -1}),
    "nested_id": _with_x({"$id": "https://example.invalid/x", "type": "string"}),
}

_ARG_SETS: dict[str, dict[str, Any]] = {
    "not_reaching_x": {"key": "k-1"},
    "reaching_x": {"key": "k-1", "x": 1},
}

_DEFS_SCHEMA = {
    "type": "object",
    "properties": {"key": {"$ref": "#/$defs/s"}},
    "required": ["key"],
    "$defs": {"s": {"type": "string"}},
}

_IO_TARGETS = (
    (builtins, "open"),
    (io, "open"),
    (os, "open"),
    (pathlib.Path, "open"),
    (Path, "read_text"),
    (Path, "read_bytes"),
    (urllib.request, "urlopen"),
    (socket, "create_connection"),
    (socket.socket, "connect"),
)

_SENTINEL = "arg-sentinel-5f3a19"


class _Spy:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, name: str, args: dict[str, Any]) -> Any:
        self.calls.append((name, args))
        raise AssertionError("the upstream call must not be reached")


def _server(schema: dict[str, Any], spy: _Spy) -> ExternalServer:
    return ExternalServer(
        listed={"lookup": SimpleNamespace(input_schema=schema)},
        read_only=frozenset({"lookup"}),
        call=spy,
        credential=Secret("x"),
    )


def _pins(schema: dict[str, Any]) -> dict[str, str]:
    return {"external/lookup": listed_schema_sha256(schema)}


def _logger(log: list[str], name: str):
    def spy(*_args: Any, **_kwargs: Any) -> Any:
        log.append(name)
        raise AssertionError(f"{name} must not be called")

    return spy


@pytest.mark.parametrize("args_name", sorted(_ARG_SETS))
@pytest.mark.parametrize("fault", sorted(_FAULTS))
def test_every_fault_schema_is_unevaluable_for_every_args(monkeypatch, fault, args_name):
    """Fails if a fault schema is admitted, invalid-args, or reaches I/O or the upstream."""
    schema = _FAULTS[fault]
    spy = _Spy()
    server = _server(schema, spy)
    pins = _pins(schema)
    args = dict(_ARG_SETS[args_name])
    log: list[str] = []
    with monkeypatch.context() as m:
        for owner, attr in _IO_TARGETS:
            m.setattr(owner, attr, _logger(log, f"{getattr(owner, '__name__', owner)}.{attr}"))
        result = external_admission.admit(server, pins, "external/lookup", args)
    assert result is AdmissionReason.UNEVALUABLE_SCHEMA
    assert log == []
    assert spy.calls == []


def test_io_spy_positive_control(monkeypatch):
    """Fails if the urlopen spy would not catch jsonschema retrieving a remote ref."""
    log: list[str] = []
    with monkeypatch.context() as m:
        m.setattr(urllib.request, "urlopen", _logger(log, "urlopen"))
        with contextlib.suppress(Exception), warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            validator = jsonschema.Draft202012Validator(_FAULTS["remote"])
            next(validator.iter_errors({"key": "k-1", "x": 1}), None)
    assert "urlopen" in log


@pytest.mark.parametrize("args_name", sorted(_ARG_SETS))
@pytest.mark.parametrize("fault", sorted(_FAULTS))
def test_refused_call_records_one_refusal_and_sends_nothing(tmp_path, fault, args_name):
    """Fails if the refusal sends a call, records more than one event, or leaks text."""
    schema = _FAULTS[fault]
    spy = _Spy()
    server = _server(schema, spy)
    pins = _pins(schema)
    args = dict(_ARG_SETS[args_name], key=_SENTINEL)
    record_path = tmp_path / "record.jsonl"
    gateway = Gateway(catalog.build_catalog(), record_path, "s1", "t1", "local", external=server)
    capability = Capability(
        execution_id="exec-1",
        allowed_tools=pins,
        allowed_effects=frozenset({"read_only"}),
        deadline=float("inf"),
    )
    with pytest.raises(Refused) as raised:
        gateway.call(capability, "external/lookup", args)
    assert raised.value.reason == "external_unevaluable_schema"
    assert spy.calls == []
    events = record.read(record_path)
    assert len(events) == 1
    (event,) = events
    assert event["kind"] == "refusal"
    assert event["error_type"] == "external_unevaluable_schema"
    assert set(event["detail"]) == {"tool", "execution_id"}
    text = record_path.read_text(encoding="utf-8")
    assert _SENTINEL not in text
    for leak in ("RecursionError", "Unresolvable", "SchemaError", "RefResolution", "Traceback"):
        assert leak not in text


def test_in_document_defs_ref_keeps_outcomes():
    """Fails if a resolvable in-document $defs ref changes the admitted or invalid outcome."""
    spy = _Spy()
    server = _server(_DEFS_SCHEMA, spy)
    pins = _pins(_DEFS_SCHEMA)
    assert external_admission.admit(server, pins, "external/lookup", {"key": "k-1"}) is None
    assert (
        external_admission.admit(server, pins, "external/lookup", {"key": 5})
        is AdmissionReason.INVALID_ARGS
    )
    assert spy.calls == []


_EVALUABLE = {
    "key": _KEY_SCHEMA,
    "defs": _DEFS_SCHEMA,
    "recursive_tree": {
        "$ref": "#/$defs/node",
        "$defs": {
            "node": {
                "type": "object",
                "properties": {"kids": {"type": "array", "items": {"$ref": "#/$defs/node"}}},
            }
        },
    },
    "top_level_id": {
        "$id": "https://example.invalid/root",
        "type": "object",
        "properties": {"key": {"$ref": "#/$defs/s"}},
        "$defs": {"s": {"type": "string"}},
    },
    "boolean_subschema": {"type": "object", "properties": {"x": True}},
}


def test_evaluable_table():
    """Fails if a well-formed schema is refused, or a fault schema or non-dict is accepted."""
    for name in sorted(_EVALUABLE):
        assert schema_evaluability.evaluable(_EVALUABLE[name]) is True, name
    for name in sorted(_FAULTS):
        assert schema_evaluability.evaluable(_FAULTS[name]) is False, name
    for value in ([], "x", None, True):
        assert schema_evaluability.evaluable(value) is False, value


def test_new_reason_is_distinct():
    """Fails if the new reason's value changes or collides with another refusal reason."""
    value = AdmissionReason.UNEVALUABLE_SCHEMA.value
    assert value == "external_unevaluable_schema"
    synthetic = {
        "tool_not_in_capability",
        "tool_unknown_in_catalog",
        "effect_class_not_allowed",
        "schema_hash_mismatch",
        "invalid_args",
    }
    assert value not in synthetic
    discovered = {r.value for r in discovered_admission.DiscoveredRefusal} | {
        r.value for r in discovered_admission.ArgsRefusal
    }
    assert value not in discovered


def test_every_external_reason_is_in_setup_guide():
    """Fails if docs/SETUP.md omits an external admission reason or the new reason's meaning."""
    text = (Path(__file__).resolve().parents[1] / "docs" / "SETUP.md").read_text(encoding="utf-8")
    for reason in AdmissionReason:
        assert f"`{reason.value}`" in text
    expected = (
        "`external_unevaluable_schema`: "
        "the pinned input schema cannot be evaluated from the document"
    )
    assert expected in " ".join(text.split())
