"""The operation rule at call time: operation code run by runner.run_task may call a discovered
upstream tool only when the operator config declares it read-only, whatever
AD_MCP_WRITES_ENABLED says (discovered_admission.operation_read_only_refusal).

Each upstream is the stdio stub (tests/fixtures/stdio_upstream_stub.py, mode serve_tools); its
calls.log holds one line per tools/call it received. Hermetic: stdio pipes only, every path
under tmp_path. The pre-run check (admit_operation_tool) is not used here, so only the
call-time gate stands between the code and the stub.
"""

import contextlib
import json
import time
import uuid

import pytest
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls, _operation, _repin, _setup

from ad_mcp import catalog, discovered_admission, external_config, list_upstream_tools, runner
from ad_mcp.discovered_admission import DiscoveredRefusal
from ad_mcp.gateway import Capability, Gateway, capability_for
from ad_mcp.http_transport import ListedTool
from ad_mcp.runner import RunnerResult

_WRITE = {"alpha": {"tools": {"fetch": {"read_only": False}}}}
_HINT_ONLY = {"alpha": {"tools": None}}


@contextlib.contextmanager
def _gateway(tmp_path, monkeypatch, entries):
    root = _setup(tmp_path, monkeypatch, entries)
    _repin(tmp_path, "alpha", "beta")
    specs = external_config.load_upstreams()
    rec = tmp_path / "r.jsonl"
    with contextlib.ExitStack() as stack:
        sessions = {
            n: stack.enter_context(list_upstream_tools.open_spec(specs[n]))
            for n in ("alpha", "beta")
        }
        gw = Gateway(
            catalog.build_catalog(),
            rec,
            "s",
            "t",
            "local",
            discovered_sessions=sessions,
            discovered_overrides={n: specs[n].read_only_overrides for n in sessions},
            tool_pin_path=tmp_path / "pins.json",
        )
        try:
            yield root, rec, gw
        finally:
            gw.close()


def _run(tmp_path, rec, gw) -> RunnerResult:
    op = json.loads(_operation(tmp_path).read_text())
    return runner.run_task(
        task_id="t",
        intent_key={"family": op["name"], "parameters": {"n": 5}},
        operation=op,
        args={"n": 5},
        session_id=op["provenance"]["session_id"],
        max_attempts=1,
        caller="local",
        record_path=rec,
        provenance_ref=op["provenance"]["author_ref"],
        gateway=gw,
        capability=capability_for(op, 30.0),
        timeout_s=30.0,
        use_monty_executor=True,
    )


def _assert_refused_at_call_time(root, rec, result, reason) -> None:
    assert result == RunnerResult(ok=False, error_type=reason, attempts=1, error_line=2)
    attempts = [(e["outcome"], e["error_type"]) for e in _events(rec, "attempt")]
    assert attempts == [("refused", reason)]
    refusals = _events(rec, "refusal")
    assert len(refusals) == 1
    assert refusals[0]["error_type"] == reason
    assert set(refusals[0]["detail"]) == {"tool", "execution_id", "pep"}
    assert refusals[0]["detail"]["pep"] == "operation_call_time"
    assert _events(rec, "upstream_write_forwarded") == []
    assert _calls(root, "alpha") == ""
    assert _calls(root, "beta") == ""


def test_write_tool_refused_at_call_time_with_writes_on(tmp_path, monkeypatch):
    """Fails if operation code can forward a config-declared write tool with writes on."""
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    with _gateway(tmp_path, monkeypatch, _WRITE) as (root, rec, gw):
        result = _run(tmp_path, rec, gw)
    _assert_refused_at_call_time(root, rec, result, "discovered_write_tool")


def test_hint_only_tool_refused_at_call_time_with_writes_on(tmp_path, monkeypatch):
    """Fails if operation code can call a tool made read-only only by its own hint."""
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    with _gateway(tmp_path, monkeypatch, _HINT_ONLY) as (root, rec, gw):
        result = _run(tmp_path, rec, gw)
    _assert_refused_at_call_time(root, rec, result, "discovered_read_only_by_annotation_only")
    assert result.error_type != "discovered_write_tool"


def test_config_read_only_tool_forwarded(tmp_path, monkeypatch):
    """Fails if the gate refuses a tool the operator config declares read-only."""
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    with _gateway(tmp_path, monkeypatch, None) as (root, rec, gw):
        result = _run(tmp_path, rec, gw)
    assert result.ok
    assert result.value == {"a": 5, "b": 5}
    assert _calls(root, "alpha") == "fetch\n"
    assert _calls(root, "beta") == "fetch\n"


@pytest.mark.parametrize(
    ("entries", "forwarded_writes"), [(_WRITE, 1), (_HINT_ONLY, 0)], ids=["write", "hint_only"]
)
def test_direct_calls_keep_their_rule(tmp_path, monkeypatch, entries, forwarded_writes):
    """Fails if the gate reaches a direct call whose execution never ran operation code."""
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    with _gateway(tmp_path, monkeypatch, entries) as (root, rec, gw):
        assert not _run(tmp_path, rec, gw).ok
        assert _calls(root, "alpha") == ""
        capability = Capability(
            str(uuid.uuid4()),
            {"alpha/fetch": "", "beta/fetch": ""},
            frozenset({"read_only"}),
            time.monotonic() + 30.0,
        )
        gw.call(capability, "alpha/fetch", {"n": 5})
    assert _calls(root, "alpha") == "fetch\n"
    assert _calls(root, "beta") == ""
    assert len(_events(rec, "upstream_write_forwarded")) == forwarded_writes


def test_gate_is_on_with_default_settings(tmp_path, monkeypatch):
    """Fails if the gate depends on any setting being switched on."""
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)
    with _gateway(tmp_path, monkeypatch, _WRITE) as (root, rec, gw):
        result = _run(tmp_path, rec, gw)
    assert result.ok is False
    assert result.error_type == "discovered_write_tool"
    assert _calls(root, "alpha") == ""
    assert _calls(root, "beta") == ""


def _tool(annotations=None):
    return ListedTool("a", {"type": "object"}, "unused", annotations=annotations)


def test_operation_read_only_refusal_unit():
    """Fails if anything other than an operator config True makes a tool pass the rule."""
    refusal = discovered_admission.operation_read_only_refusal
    assert refusal(_tool(), {"a": True}) is None
    assert refusal(_tool(), {"a": False}) is DiscoveredRefusal.WRITE_TOOL
    assert (
        refusal(_tool({"readOnlyHint": True}), {}) is DiscoveredRefusal.READ_ONLY_BY_ANNOTATION_ONLY
    )
    assert refusal(_tool(), {}) is DiscoveredRefusal.WRITE_TOOL
