"""The per-call gate for an attended run of model-written code against declared upstreams.

Hermetic: configs are written under tmp_path and loaded with external_config.load_upstreams,
which opens no connection; listed tools are built in memory as the transports list them
(http_transport.ListedTool).
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from ad_mcp import external_admission, external_config, tool_pins
from ad_mcp.http_transport import ListedTool
from ad_mcp.upstream_code_run_gate import (
    CALL_LIMIT,
    CodeRunScope,
    GateDecision,
    GateRefusal,
    decide_call,
)

SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
_TOKEN = "synthetic-gate-token"


def _tool(name: str = "fetch", description: str = "synthetic fetch", schema=None) -> ListedTool:
    schema = SCHEMA if schema is None else schema
    return ListedTool(
        name,
        schema,
        external_admission.listed_schema_sha256(schema),
        description=description,
        read_only_hint=True,
        annotations={"readOnlyHint": True},
    )


def _load(tmp_path: Path, data: dict):
    folder = tmp_path / "cfg"
    folder.mkdir(exist_ok=True)
    path = folder / external_config.CONFIG_FILENAME
    path.write_text(json.dumps(data), encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return external_config.load_upstreams(
        {external_config.CONFIG_ENV: str(path), "SYN_TOKEN": _TOKEN}, repo
    )


def _servers(alpha: dict | None = None) -> dict:
    entry = {
        "transport": "streamable_http",
        "url": "https://alpha.invalid/mcp",
        "tools": {"fetch": {"read_only": True}},
        "code_runs_allowed": True,
    }
    entry.update(alpha or {})
    entry = {k: v for k, v in entry.items() if v is not None}
    return {
        "servers": {
            "alpha": entry,
            "beta": {"transport": "streamable_http", "url": "https://beta.invalid/mcp"},
        }
    }


def _legacy(declared: bool) -> dict:
    data = {
        "endpoint": "https://synthetic.invalid/mcp",
        "tools": {"fetch": {"read_only": True}},
        "error_marker": "SYNTHETIC_ERROR",
        "credential": {"env": "SYN_TOKEN"},
    }
    if declared:
        data["code_runs_allowed"] = True
    return data


def _scope(specs, upstream: str, derived=None, listed=None, pinned=None) -> CodeRunScope:
    current = [_tool()] if listed is None else listed
    pins = tool_pins.pins_of([_tool()] if pinned is None else pinned)
    return CodeRunScope(
        derived_tools=frozenset([f"{upstream}/fetch"] if derived is None else derived),
        specs=specs,
        listed={upstream: {t.name: t for t in current}},
        recorded_pins={upstream: pins},
    )


@pytest.mark.parametrize("shape", ["legacy", "servers"])
def test_admitted(tmp_path, shape):
    """Fails if a declared, derived, read-only, pin-matching tool is not admitted."""
    if shape == "legacy":
        specs, upstream = _load(tmp_path, _legacy(True)), "external"
    else:
        specs, upstream = _load(tmp_path, _servers()), "alpha"
    decision = decide_call(_scope(specs, upstream), f"{upstream}/fetch", 1)
    assert decision == GateDecision(f"{upstream}/fetch", upstream, None)
    assert decision.admitted


def test_not_configured_servers(tmp_path):
    """Fails if a tool on an upstream the config does not name is not refused as such."""
    specs = _load(tmp_path, _servers())
    scope = _scope(specs, "zeta", derived={"zeta/fetch"})
    decision = decide_call(scope, "zeta/fetch", 1)
    assert decision.refusal is GateRefusal.UPSTREAM_NOT_CONFIGURED
    assert (decision.tool, decision.upstream) == ("zeta/fetch", "zeta")


def test_not_configured_legacy(tmp_path):
    """Fails if a legacy config lets a tool on any other upstream past the configured check."""
    specs = _load(tmp_path, _legacy(True))
    scope = _scope(specs, "zeta", derived={"zeta/x"})
    assert decide_call(scope, "zeta/x", 1).refusal is GateRefusal.UPSTREAM_NOT_CONFIGURED


def test_not_declared_servers(tmp_path):
    """Fails if a configured upstream with no code-run declaration is not refused."""
    specs = _load(tmp_path, _servers())
    scope = _scope(specs, "beta")
    assert decide_call(scope, "beta/fetch", 1).refusal is GateRefusal.UPSTREAM_NOT_DECLARED


def test_not_declared_legacy(tmp_path):
    """Fails if a legacy upstream with no code-run declaration is not refused."""
    specs = _load(tmp_path, _legacy(False))
    scope = _scope(specs, "external")
    assert decide_call(scope, "external/fetch", 1).refusal is GateRefusal.UPSTREAM_NOT_DECLARED


def test_tool_not_derived(tmp_path):
    """Fails if a tool the code does not name literally is admitted."""
    specs = _load(tmp_path, _servers())
    scope = _scope(specs, "alpha", derived=set())
    assert decide_call(scope, "alpha/fetch", 1).refusal is GateRefusal.TOOL_NOT_DERIVED


@pytest.mark.parametrize("tool", [None, 7, b"alpha/fetch", ["alpha/fetch"]], ids=repr)
def test_non_str_tool(tmp_path, tool):
    """Fails if a tool name that is not a str is admitted or carried into the decision."""
    specs = _load(tmp_path, _servers())
    decision = decide_call(_scope(specs, "alpha"), tool, 1)
    assert decision == GateDecision("", "", GateRefusal.TOOL_NOT_DERIVED)


def test_annotation_only_read_only(tmp_path):
    """Fails if a tool read-only only by its own annotation is admitted."""
    specs = _load(tmp_path, _servers({"tools": None}))
    decision = decide_call(_scope(specs, "alpha"), "alpha/fetch", 1)
    assert decision.refusal is GateRefusal.TOOL_NOT_READ_ONLY


def test_write_attempted_with_writes_enabled(tmp_path, monkeypatch):
    """Fails if a tool the config declares not read-only is admitted, even with writes on."""
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    specs = _load(tmp_path, _servers({"tools": {"fetch": {"read_only": False}}}))
    decision = decide_call(_scope(specs, "alpha"), "alpha/fetch", 1)
    assert decision.refusal is GateRefusal.WRITE_ATTEMPTED


def test_tool_not_listed(tmp_path):
    """Fails if a tool its upstream does not list is not refused as a pin mismatch."""
    specs = _load(tmp_path, _servers())
    scope = _scope(specs, "alpha", listed=[_tool("other")])
    assert decide_call(scope, "alpha/fetch", 1).refusal is GateRefusal.PIN_MISMATCH


@pytest.mark.parametrize(
    "current",
    [
        _tool(description="changed description"),
        _tool(schema={"type": "object", "properties": {"m": {"type": "string"}}}),
    ],
    ids=["description", "schema"],
)
def test_changed_listing_refused(tmp_path, current):
    """Fails if a tool whose listing changed since its pin is admitted."""
    specs = _load(tmp_path, _servers())
    scope = _scope(specs, "alpha", listed=[current])
    assert decide_call(scope, "alpha/fetch", 1).refusal is GateRefusal.PIN_MISMATCH


def test_unpinned_refused(tmp_path):
    """Fails if a tool with no recorded pin is admitted."""
    specs = _load(tmp_path, _servers())
    scope = _scope(specs, "alpha", pinned=[])
    assert decide_call(scope, "alpha/fetch", 1).refusal is GateRefusal.PIN_MISMATCH


def test_call_limit(tmp_path):
    """Fails if call 50 is refused, call 51 is admitted, or the limit is not 50."""
    assert CALL_LIMIT == 50
    specs = _load(tmp_path, _servers())
    scope = _scope(specs, "alpha")
    assert decide_call(scope, "alpha/fetch", 50).admitted
    assert decide_call(scope, "alpha/fetch", 51).refusal is GateRefusal.CALL_LIMIT_EXCEEDED


def test_order_call_limit_first(tmp_path):
    """Fails if the call limit is not checked before every other rule."""
    specs = _load(tmp_path, _servers())
    scope = _scope(specs, "zeta", derived=set())
    decision = decide_call(scope, "zeta/fetch", CALL_LIMIT + 1)
    assert decision.refusal is GateRefusal.CALL_LIMIT_EXCEEDED


def test_order_derived_before_configured(tmp_path):
    """Fails if an underived tool on an unconfigured upstream is not refused as underived."""
    specs = _load(tmp_path, _servers())
    scope = _scope(specs, "zeta", derived=set())
    assert decide_call(scope, "zeta/fetch", 1).refusal is GateRefusal.TOOL_NOT_DERIVED


def test_order_declared_before_listed(tmp_path):
    """Fails if an undeclared upstream is judged on its listing."""
    specs = _load(tmp_path, _servers())
    scope = _scope(specs, "beta", listed=[])
    assert decide_call(scope, "beta/fetch", 1).refusal is GateRefusal.UPSTREAM_NOT_DECLARED


def test_order_read_only_before_pin(tmp_path):
    """Fails if a write tool with no pin is refused for its pin rather than as a write."""
    specs = _load(tmp_path, _servers({"tools": {"fetch": {"read_only": False}}}))
    scope = _scope(specs, "alpha", pinned=[])
    assert decide_call(scope, "alpha/fetch", 1).refusal is GateRefusal.WRITE_ATTEMPTED


@pytest.mark.parametrize("writes", ["", "1"])
def test_opt_in_setting_not_an_input(tmp_path, monkeypatch, writes):
    """Fails if the synthetic opt-in setting or the write setting changes any decision."""
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", writes)
    decisions = []
    for value in ("", "1"):
        monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", value)
        sub = tmp_path / f"s{value or '0'}"
        sub.mkdir()
        specs = _load(sub, _servers())
        scope = _scope(specs, "alpha", derived={"alpha/fetch", "beta/fetch", "zeta/fetch"})
        decisions.append(
            [
                decide_call(scope, tool, number)
                for tool in ("alpha/fetch", "beta/fetch", "zeta/fetch", "gamma/fetch", None)
                for number in (1, 50, 51)
            ]
        )
    assert decisions[0] == decisions[1]


def test_decision_fields_value_free():
    """Fails if a decision carries any field beyond the tool, its upstream and the refusal."""
    assert [f.name for f in dataclasses.fields(GateDecision)] == ["tool", "upstream", "refusal"]


def test_refusal_reasons_closed():
    """Fails if the gate's refusal reasons are not exactly these seven."""
    assert {v.value for v in GateRefusal} == {
        "code_run_upstream_not_configured",
        "code_run_upstream_not_declared",
        "code_run_tool_not_derived",
        "code_run_tool_not_read_only",
        "code_run_pin_mismatch",
        "code_run_write_attempted",
        "code_run_call_limit_exceeded",
    }
