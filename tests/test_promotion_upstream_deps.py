"""Promotion of a reviewed operation whose dependencies name configured upstreams.

Promotion judges each upstream dependency by the rule ``ad-mcp run-operation`` applies
(``discovered_admission.admit_operation_dependencies``) and refuses with the same typed reason,
before anything is written. Hermetic: no subprocess and no network. Every upstream is an
in-process fake behind ``list_upstream_tools.open_spec`` (the configured stdio command is never
run), and every path is under tmp_path.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from reviewed_signing import promote_reviewed
from test_e2e_serve_stdio_upstreams import SCHEMA
from test_run_operation import _argv, _events, _exit_code
from test_run_operation_named_upstreams import _ARG, _dependency, _operation

from ad_mcp import (
    catalog,
    cli,
    external_config,
    gateway,
    http_transport,
    list_upstream_tools,
    mcp_server,
    monty_executor,
    promotion,
    record,
    runner,
    store,
    tool_pins,
)
from ad_mcp.gateway import Capability, Gateway

_REPO = Path(__file__).resolve().parents[1]
_EXAMPLE = _REPO / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
_BASELINE = Path(__file__).parent / "fixtures" / "serve_stdio_no_config_tools.json"
_NAME = "records.get_two_values"
_VERSION = "1.0.0"
_PIN_ENV = "AD_MCP_TOOL_PIN_PATH"


def _listed(schema: dict[str, Any]) -> http_transport.ListedTool:
    return http_transport.ListedTool(
        name="fetch",
        input_schema=schema,
        input_schema_sha256=http_transport.input_schema_sha256(schema),
        description="synthetic fetch",
        annotations={"readOnlyHint": True},
        read_only_hint=True,
    )


TOOL = _listed(SCHEMA)
_OTHER_TOOL = _listed({"type": "object", "properties": {"m": {"type": "string"}}})


class FakeSession:
    """Lists the one synthetic tool; records and refuses every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def list_tools(self) -> list[http_transport.ListedTool]:
        return [TOOL]

    def call(self, name: str, args: Any) -> Any:
        self.calls.append((name, args))
        raise AssertionError("no upstream call may be made")


@pytest.fixture
def fake(monkeypatch):
    session = FakeSession()
    opened: list[str] = []

    @contextlib.contextmanager
    def open_spec(spec):
        opened.append(spec.name)
        yield session

    monkeypatch.setattr(list_upstream_tools, "open_spec", open_spec)
    return session, opened


def _config(tmp_path: Path, monkeypatch, alpha: dict[str, Any] | None = None) -> None:
    entry = {
        "transport": "stdio",
        "command": sys.executable,
        "args": [],
        "tools": {"fetch": {"read_only": True}},
    }
    servers = {"alpha": {**entry, **(alpha or {})}, "beta": dict(entry)}
    if servers["alpha"].get("tools") is None:
        del servers["alpha"]["tools"]
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": servers}), encoding="utf-8")
    monkeypatch.setenv(external_config.CONFIG_ENV, str(path))
    monkeypatch.setenv(_PIN_ENV, str(tmp_path / "pins.json"))


def _pin(tmp_path: Path, name: str, tool: http_transport.ListedTool = TOOL) -> None:
    tool_pins.write_pins(tmp_path / "pins.json", name, tool_pins.pins_of([tool]))


def _store_op(tmp_path: Path, op_path: Path) -> Path:
    root = tmp_path / "store"
    store.put(root, json.loads(op_path.read_text()))
    return root


def _promote(root: Path, rec: Path, name: str = _NAME, version: str = _VERSION, upstreams=None):
    return promotion.promote(
        root,
        rec,
        name,
        version,
        session_id="s1",
        owner="team-ledger",
        catalog=catalog.build_catalog(),
        upstreams=cli._promotion_upstreams if upstreams is None else upstreams,
    )


_DEPS = (("alpha/fetch", None), ("beta/fetch", None))
_CASES = {
    "a": {
        "code": "discovered_listing_hash_mismatch",
        "deps": (("alpha/fetch", "0" * 64), ("beta/fetch", None)),
    },
    "b": {"code": "discovered_pin_mismatch", "alpha_pin": _OTHER_TOOL},
    "c": {"code": "discovered_not_pinned", "alpha_pin": None},
    "d": {"code": "discovered_read_only_by_annotation_only", "alpha": {"tools": None}},
    "e": {"code": "discovered_write_tool", "alpha": {"tools": {"fetch": {"read_only": False}}}},
    "f": {
        "code": "missing_external_server",
        "deps": (("alpha/fetch", None), ("gamma/fetch", None)),
    },
}


def _case_setup(tmp_path: Path, monkeypatch, case: dict[str, Any]) -> Path:
    _config(tmp_path, monkeypatch, case.get("alpha"))
    alpha_pin = case.get("alpha_pin", TOOL)
    if alpha_pin is not None:
        _pin(tmp_path, "alpha", alpha_pin)
    _pin(tmp_path, "beta")
    deps = [_dependency(tool, digest) for tool, digest in case.get("deps", _DEPS)]
    return _operation(tmp_path, deps, trust_tier="promoted_reviewed", visibility="session:s1")


def _stored_file(root: Path) -> Path:
    return root / f"{_NAME}@{_VERSION}.json"


def test_two_upstream_reviewed_operation_promoted(tmp_path, monkeypatch, fake):
    """Fails if a reviewed operation on two admitted upstreams is not promoted unchanged."""
    session, opened = fake
    op_path = _case_setup(tmp_path, monkeypatch, {})
    root = tmp_path / "store"
    rec = tmp_path / "promote.jsonl"
    promote_reviewed(
        root,
        rec,
        json.loads(op_path.read_text()),
        key_dir=tmp_path,
        upstreams=cli._promotion_upstreams,
    )
    assert [e["kind"] for e in record.read(rec)] == ["promotion"]
    assert opened == ["alpha", "beta"]
    assert session.calls == []
    before = json.loads(op_path.read_text())
    after = store.get(root, _NAME, _VERSION, "another-session")
    changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
    assert changed == {"visibility", "owner"}
    assert after["visibility"] == "promoted" and after["owner"] == "team-ledger"


@pytest.mark.parametrize("key", sorted(_CASES))
def test_promotion_refusal_matches_run_rule(tmp_path, monkeypatch, fake, key):
    """Fails if promotion admits a dependency the run rule refuses, or writes on refusal."""
    session, _ = fake
    root = _store_op(tmp_path, _case_setup(tmp_path, monkeypatch, _CASES[key]))
    rec = tmp_path / "promote.jsonl"
    before = _stored_file(root).read_bytes()
    assert not rec.exists()
    with pytest.raises(promotion.PromotionRefused) as refused:
        _promote(root, rec)
    assert refused.value.code == _CASES[key]["code"]
    assert _stored_file(root).read_bytes() == before
    assert not rec.exists()
    assert session.calls == []


@pytest.mark.parametrize("key", sorted(_CASES))
def test_promotion_refusal_parity_with_run_operation(tmp_path, monkeypatch, capsys, fake, key):
    """Fails if run-operation and promotion give a different typed reason for one operation."""
    session, _ = fake
    op_path = _case_setup(tmp_path, monkeypatch, _CASES[key])
    root = _store_op(tmp_path, op_path)
    with pytest.raises(promotion.PromotionRefused) as caught:
        _promote(root, tmp_path / "promote.jsonl")
    refused = caught.value
    capsys.readouterr()
    rec = tmp_path / "run.jsonl"
    code = _exit_code(_argv(op_path, rec, _ARG))
    if key == "f":
        assert code == 2
        error = external_config.ConfigError(
            external_config.ConfigErrorReason(refused.code), refused.message
        )
        assert f"invalid_config: {error}" in capsys.readouterr().err
    else:
        assert code == 1
        assert [e["error_type"] for e in _events(rec, "result")] == [refused.code]
    assert session.calls == []


def test_model_written_operation_never_listed(tmp_path, monkeypatch, fake):
    """Fails if a model-written operation is listed against an upstream, promoted or written."""
    _, opened = fake
    _config(tmp_path, monkeypatch)
    _pin(tmp_path, "alpha")
    _pin(tmp_path, "beta")
    provenance = {**json.loads(_EXAMPLE.read_text())["provenance"], "session_id": "s1"}
    op_path = _operation(
        tmp_path, trust_tier="generated_unreviewed", visibility="session:s1", provenance=provenance
    )
    root = _store_op(tmp_path, op_path)
    rec = tmp_path / "promote.jsonl"
    before = _stored_file(root).read_bytes()
    with pytest.raises(promotion.PromotionRefused) as refused:
        _promote(root, rec)
    assert refused.value.code == "CONTRACT_FAILED"
    assert opened == []
    assert _stored_file(root).read_bytes() == before
    assert not rec.exists()


class _CountingStub:
    def __init__(self) -> None:
        self.requests: list[tuple] = []

    def call(self, bare_name, args):
        self.requests.append(("call", bare_name, args))
        raise AssertionError("no upstream call may be made")

    def list_tools(self):
        self.requests.append(("list_tools",))
        raise AssertionError("no upstream listing may be made")


def test_stored_model_written_operation_refused_upstream_joined(tmp_path, monkeypatch):
    """Fails if a stored model-written operation starts on an upstream-joined gateway."""
    for name in (
        "AD_MCP_WRITES_ENABLED",
        "AD_MCP_MONTY_EXECUTOR",
        "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",
        "AD_MCP_DATA_FLOW_CHECK",
    ):
        monkeypatch.setenv(name, "1")

    def _raise(*args, **kwargs):
        raise AssertionError("the sandbox must not start")

    monkeypatch.setattr(monty_executor, "run", _raise)
    provenance = {**json.loads(_EXAMPLE.read_text())["provenance"], "session_id": "s1"}
    op_path = _operation(
        tmp_path, trust_tier="generated_unreviewed", visibility="session:s1", provenance=provenance
    )
    root = _store_op(tmp_path, op_path)
    operation = store.get(root, _NAME, _VERSION, "s1")
    stub = _CountingStub()
    rec = tmp_path / "run.jsonl"
    gw = Gateway(
        catalog.build_catalog(), rec, "s1", "task-1", "local", discovered_sessions={"alpha": stub}
    )
    capability = Capability(
        execution_id=str(uuid.uuid4()),
        allowed_tools={},
        allowed_effects=frozenset({"read_only"}),
        deadline=time.monotonic() + 10.0,
    )
    result = runner.run_task(
        task_id="task-1",
        intent_key={"family": operation["name"], "parameters": {}},
        operation=operation,
        args={"n": 5},
        session_id="s1",
        max_attempts=1,
        caller="local",
        record_path=rec,
        provenance_ref="ref-test",
        gateway=gw,
        capability=capability,
        timeout_s=5.0,
        use_monty_executor=True,
        monty_runs_generated_unreviewed=True,
    )
    assert result.error_type == gateway.ModelCodeRefusal.UPSTREAM_JOINED.value
    assert stub.requests == []


def _example_in(folder: Path) -> Path:
    operation = {**json.loads(_EXAMPLE.read_text()), "visibility": "session:s1"}
    root = folder / "store"
    store.put(root, operation)
    return root


def _promote_cli(root: Path, rec: Path, operation: dict[str, Any]) -> None:
    cli.main([
        "promote-operation", "--store", str(root), "--record", str(rec), "--session", "s1",
        "--name", operation["name"], "--version", operation["version"],
        "--owner", "team-ledger",
    ])


def test_no_config_promotion_unchanged(tmp_path, monkeypatch, capsys, fake):
    """Fails if promotion with no upstream config differs from promote(upstreams=None), or a
    configured promotion of an invented-tool operation opens an upstream."""
    _, opened = fake
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    operation = json.loads(_EXAMPLE.read_text())
    name, version = operation["name"], operation["version"]
    one, two, three = tmp_path / "one", tmp_path / "two", tmp_path / "three"
    root_one, root_two, root_three = _example_in(one), _example_in(two), _example_in(three)
    _promote_cli(root_one, one / "r.jsonl", operation)
    promotion.promote(
        root_two, two / "r.jsonl", name, version, session_id="s1", owner="team-ledger",
        catalog=catalog.build_catalog(), upstreams=None,
    )

    def _stripped(path: Path) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in e.items() if k not in ("event_id", "ts")} for e in record.read(path)
        ]

    assert _stripped(one / "r.jsonl") == _stripped(two / "r.jsonl")
    stored = f"{name}@{version}.json"
    assert (root_one / stored).read_bytes() == (root_two / stored).read_bytes()
    _config(tmp_path, monkeypatch)
    _promote_cli(root_three, three / "r.jsonl", operation)
    assert [e["kind"] for e in record.read(three / "r.jsonl")] == ["promotion"]
    assert opened == []


def test_no_config_served_tools_unchanged(tmp_path, monkeypatch):
    """Fails if the unconfigured serve-stdio tool list differs from its baseline."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    tool_catalog = catalog.build_catalog()
    gw = Gateway(tool_catalog, tmp_path / "r.jsonl", "s", "t", "local")
    mint = mcp_server.capability_minter(
        tool_catalog, mcp_server.DEFAULT_ALLOWED_TOOLS, 10.0, time.monotonic
    )
    server = mcp_server.build_server(gw, mint)

    async def go():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    listed = [
        t.model_dump(by_alias=True, exclude_none=True, mode="json") for t in asyncio.run(go())
    ]
    assert listed == json.loads(_BASELINE.read_text(encoding="utf-8"))
