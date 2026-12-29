"""Tests for rerunning a promoted_reviewed operation whose dependency is a configured upstream.

Hermetic: the upstream is the stdio stub under ``tmp_path`` (no network), the store, record and
pin file live under ``tmp_path``, and the promotion ledger is redirected by conftest. Each
refusal is checked to send nothing: the stub's calls.log stays empty and no ``tool_call`` event
is recorded.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from test_e2e_serve_stdio_upstreams import _tool
from test_rerun_operation import _cli_env
from test_run_operation import _events, _write_op
from test_run_operation_named_upstreams import _calls, _clear_pids, _dependency, _repin, _setup

from ad_mcp import (
    cli,
    discovered_admission,
    external_config,
    list_upstream_tools,
    promotion_events,
    record,
    rerun_operation,
    store,
    tool_pins,
)
from ad_mcp.rerun_operation import RerunCompleted, RerunRefusal, RerunRefused

_CODE = (
    "def run(tools, args):\n"
    '    a = tools.call("alpha/fetch", {"n": args["n"]})\n'
    '    return {"a": a["structuredContent"]["n"]}\n'
)
_ARGS = {"n": 5}


def _store(tmp_path: Path, *, tier: str = "promoted_reviewed") -> tuple[Path, dict[str, Any]]:
    """Store an operator-authored operation calling alpha/fetch, plus its promotion event."""
    op = json.loads(
        _write_op(
            tmp_path,
            _CODE,
            name="records.get_alpha_value",
            summary="Fetch n from the alpha upstream.",
            docstring="Calls alpha/fetch once with n and returns its value.",
            dependencies=[_dependency("alpha/fetch")],
            inputs={
                "type": "object",
                "required": ["n"],
                "properties": {"n": {"type": "integer"}},
            },
            outputs={
                "type": "object",
                "required": ["a"],
                "properties": {"a": {"type": "integer"}},
            },
            errors=[{"type": "KeyError", "when": "args is missing n"}],
            preconditions=["alpha lists fetch"],
            examples=[{"args": {"n": 5}, "expected": {"a": 5}}],
        ).read_text()
    )
    op["trust_tier"] = tier
    root = tmp_path / "store"
    store.put(root, op)
    promotion_events.append(
        record.make_event(
            kind="promotion",
            session_id="s-test",
            task_id="t-test",
            caller="local",
            provenance_ref="ref-test",
            operation={k: op[k] for k in ("name", "version", "code_sha256")},
            outcome="ok",
            detail={"to_trust_tier": "promoted_reviewed"},
        )
    )
    return root, op


def _rerun(tmp_path: Path, root: Path, op: dict[str, Any]):
    record_path = tmp_path / "rerun.jsonl"
    outcome = rerun_operation.rerun(
        root,
        record_path,
        op["name"],
        op["version"],
        dict(_ARGS),
        upstreams=lambda operation: cli._needed_upstreams(operation, False),
        tool_pin_location=str(tmp_path / "pins.json"),
    )
    return outcome, record_path


def _assert_refused(record_path: Path, stubs: Path, outcome: Any, reason: str) -> dict:
    """One refusal event with error_type == reason, no reuse_hit, nothing sent."""
    assert isinstance(outcome, RerunRefused)
    assert outcome.reason.value == reason
    refusals = _events(record_path, "refusal")
    assert [e["error_type"] for e in refusals] == [reason]
    assert _events(record_path, "reuse_hit") == []
    assert _events(record_path, "tool_call") == []
    assert _calls(stubs, "alpha") == ""
    return refusals[0]


def test_pinned_unchanged_rerun_completes(tmp_path, monkeypatch):
    """Fails if a rerun of an upstream operation pinned and unchanged does not run once."""
    stubs = _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha")
    root, op = _store(tmp_path)
    outcome, record_path = _rerun(tmp_path, root, op)
    assert isinstance(outcome, RerunCompleted)
    assert outcome.result.ok
    assert outcome.result.value == {"a": 5}
    assert len(_events(record_path, "reuse_hit")) == 1
    assert _calls(stubs, "alpha") == "fetch\n"


@pytest.mark.parametrize("change", ["description", "schema"])
def test_drifted_listing_is_refused_before_any_call(tmp_path, monkeypatch, change):
    """Fails if a listing changed since its pin is not refused by the shared rule, unsent."""
    stubs = _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha")
    tool = _tool("synthetic alpha fetch")
    if change == "description":
        tool["description"] = "changed alpha fetch"
    else:
        tool["inputSchema"] = {"type": "object", "properties": {"m": {"type": "string"}}}
    (stubs / "alpha" / "tools.json").write_text(json.dumps({"fetch": tool}), encoding="utf-8")
    root, op = _store(tmp_path)
    outcome, record_path = _rerun(tmp_path, root, op)
    assert isinstance(outcome, RerunRefused)
    assert outcome.reason.value in {
        discovered_admission.DiscoveredRefusal.PIN_MISMATCH.value,
        discovered_admission.DiscoveredRefusal.DESCRIPTION_CHANGED.value,
    }
    _assert_refused(record_path, stubs, outcome, outcome.reason.value)


def test_no_recorded_pin_is_refused(tmp_path, monkeypatch):
    """Fails if an upstream dependency with no recorded pin is admitted."""
    stubs = _setup(tmp_path, monkeypatch)
    root, op = _store(tmp_path)
    outcome, record_path = _rerun(tmp_path, root, op)
    _assert_refused(record_path, stubs, outcome, "discovered_not_pinned")


def test_identity_changed_is_refused_before_opening(tmp_path, monkeypatch):
    """Fails if an upstream whose recorded identity differs is opened or called."""
    stubs = _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha")
    pin = tmp_path / "pins.json"
    pins = tool_pins.read_pins(pin, "alpha")
    tool_pins.write_pins(pin, "alpha", pins, identity="0" * 64)
    _clear_pids(stubs)
    root, op = _store(tmp_path)
    outcome, record_path = _rerun(tmp_path, root, op)
    refusal = _assert_refused(record_path, stubs, outcome, "discovered_identity_changed")
    assert outcome.upstream == "alpha"
    assert refusal["detail"]["upstream"] == "alpha"
    assert not (stubs / "alpha" / "pid").exists()


def test_pins_without_recorded_identity_complete(tmp_path, monkeypatch):
    """Fails if pins carrying no identity (legacy) refuse the rerun."""
    stubs = _setup(tmp_path, monkeypatch)
    spec = external_config.load_upstreams()["alpha"]
    with list_upstream_tools.open_spec(spec) as session:
        listing = session.list_tools()
    tool_pins.write_pins(tmp_path / "pins.json", "alpha", tool_pins.pins_of(listing), identity=None)
    assert tool_pins.read_identity(tmp_path / "pins.json", "alpha") is None
    root, op = _store(tmp_path)
    outcome, record_path = _rerun(tmp_path, root, op)
    assert isinstance(outcome, RerunCompleted)
    assert outcome.result.ok
    assert len(_events(record_path, "reuse_hit")) == 1
    assert _calls(stubs, "alpha") == "fetch\n"


def test_model_written_upstream_operation_is_refused_first(tmp_path, monkeypatch):
    """Fails if generated_unreviewed code with an upstream dependency opens or calls it."""
    stubs = _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha")
    _clear_pids(stubs)
    root, op = _store(tmp_path, tier="generated_unreviewed")
    outcome, record_path = _rerun(tmp_path, root, op)
    assert outcome.reason is RerunRefusal.NOT_REVIEWED
    _assert_refused(record_path, stubs, outcome, RerunRefusal.NOT_REVIEWED.value)
    assert not (stubs / "alpha" / "pid").exists()


def _cli_argv(root: Path, record_path: Path, op: dict[str, Any]) -> list[str]:
    return [
        "rerun-operation",
        "--store",
        str(root),
        "--record",
        str(record_path),
        "--name",
        op["name"],
        "--version",
        op["version"],
        "--arg",
        "n=5",
    ]


def test_cli_rerun_with_upstream_prints_value(tmp_path, monkeypatch, capsys):
    """Fails if `ad-mcp rerun-operation` does not run a pinned upstream operation end to end."""
    _cli_env(monkeypatch)
    stubs = _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha")
    root, op = _store(tmp_path)
    record_path = tmp_path / "cli.jsonl"
    cli.main(_cli_argv(root, record_path, op))
    assert json.loads(capsys.readouterr().out) == {"a": 5}
    assert len(_events(record_path, "reuse_hit")) == 1
    assert _calls(stubs, "alpha") == "fetch\n"


def test_cli_rerun_without_pin_exits_1(tmp_path, monkeypatch, capsys):
    """Fails if `ad-mcp rerun-operation` runs an unpinned upstream or misreports its refusal."""
    _cli_env(monkeypatch)
    stubs = _setup(tmp_path, monkeypatch)
    root, op = _store(tmp_path)
    record_path = tmp_path / "cli.jsonl"
    with pytest.raises(SystemExit) as exc:
        cli.main(_cli_argv(root, record_path, op))
    assert exc.value.code == 1
    assert "refused: discovered_not_pinned" in capsys.readouterr().err
    assert [e["error_type"] for e in _events(record_path, "refusal")] == ["discovered_not_pinned"]
    assert _events(record_path, "reuse_hit") == []
    assert _events(record_path, "tool_call") == []
    assert _calls(stubs, "alpha") == ""


def test_rerun_uses_the_shared_rule(tmp_path, monkeypatch):
    """Fails if rerun judges upstream dependencies by anything but the shared rule functions."""
    _setup(tmp_path, monkeypatch)
    _repin(tmp_path, "alpha")
    root, op = _store(tmp_path)
    seen: list[str] = []
    identity_changed = tool_pins.identity_changed
    admit = discovered_admission.admit_operation_dependencies

    def identity_spy(*args, **kwargs):
        seen.append("identity_changed")
        return identity_changed(*args, **kwargs)

    def admit_spy(*args, **kwargs):
        seen.append("admit_operation_dependencies")
        return admit(*args, **kwargs)

    monkeypatch.setattr(tool_pins, "identity_changed", identity_spy)
    monkeypatch.setattr(discovered_admission, "admit_operation_dependencies", admit_spy)
    outcome, _ = _rerun(tmp_path, root, op)
    assert isinstance(outcome, RerunCompleted)
    assert seen == ["identity_changed", "admit_operation_dependencies"]
