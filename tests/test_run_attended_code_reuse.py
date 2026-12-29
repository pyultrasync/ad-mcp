"""End-to-end: ``ad-mcp run-attended-code`` reuses a clean need's code within one invocation.

A need whose exact text matches an earlier clean need of the same invocation reruns that need's
kept code after one ``reuse_hit`` event while every derived tool's recorded pin, listing and its
upstream's recorded identity are unchanged; a change between needs falls back to the need's own
code with a ``generation`` event. A reused run still passes the per-call gate and the cross-run
bound. Mutations between needs run from a spy on ``runner.run_task``. Hermetic: stdio pipes
only, every path under tmp_path.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_e2e_serve_stdio_upstreams import _tool
from test_run_attended_code_multi_need import (
    _BETA_CODE,
    _DECLARED,
    _fetch_code,
    _invoke,
    _lines,
    _run,
    _write_needs,
)
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls, _repin, _setup

from ad_mcp import (
    contract,
    external_config,
    kept_programs,
    runner,
    tool_pins,
    upstream_code_run_gate,
)


@pytest.fixture(params=["", "1"], ids=["opt_in_off", "opt_in_on"], autouse=True)
def opt_in(request, monkeypatch):
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", request.param)
    return request.param


def _after_first_run(monkeypatch, mutation) -> None:
    """Spy on runner.run_task: call the real one and run ``mutation`` once after the first."""
    real = runner.run_task
    done = [False]

    def spy(*args, **kwargs):
        result = real(*args, **kwargs)
        if not done[0]:
            done[0] = True
            mutation()
        return result

    monkeypatch.setattr(runner, "run_task", spy)


def _redescribe(root: Path, description: str = "a changed alpha fetch") -> None:
    (root / "alpha" / "tools.json").write_text(
        json.dumps({"fetch": _tool(description)}), encoding="utf-8"
    )


def _task_ids(rec: Path, kind: str) -> list[str]:
    return [e["task_id"] for e in _events(rec, kind)]


_SAME = [("same need", _fetch_code(1)), ("same need", _fetch_code(2))]


def test_identical_needs_reuse_once(tmp_path, monkeypatch, capsys):
    """Fails if a second identical clean need is not answered by one reuse_hit and no generation."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    code, rec = _run(tmp_path, _SAME)
    assert code == 0
    assert [line["value"] for line in _lines(capsys.readouterr().out)] == [1, 1]
    assert _task_ids(rec, "generation") == ["need-1"]
    assert _task_ids(rec, "reuse_hit") == ["need-2"]
    assert len(_events(rec, "tool_call")) == 2
    assert _calls(root, "alpha").splitlines() == ["fetch", "fetch"]


def test_listing_drift_misses(tmp_path, monkeypatch, capsys):
    """Fails if a need is reused after its tool's listed description changed."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    _after_first_run(monkeypatch, lambda: _redescribe(root))
    _, rec = _run(tmp_path, _SAME)
    assert _task_ids(rec, "generation") == ["need-1", "need-2"]
    assert _events(rec, "reuse_hit") == []


def test_rewritten_pin_misses(tmp_path, monkeypatch, capsys):
    """Fails if a need is reused after its tool's recorded pin was rewritten."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")

    def mutate() -> None:
        _redescribe(root)
        _repin(tmp_path, "alpha")

    _after_first_run(monkeypatch, mutate)
    code, rec = _run(tmp_path, _SAME)
    assert code == 0
    assert [line["value"] for line in _lines(capsys.readouterr().out)] == [1, 2]
    assert _task_ids(rec, "generation") == ["need-1", "need-2"]
    assert _events(rec, "reuse_hit") == []


def test_changed_identity_misses(tmp_path, monkeypatch, capsys):
    """Fails if a need is reused after its upstream's recorded identity changed."""
    _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    pins_path = tmp_path / "pins.json"
    document = json.loads(pins_path.read_text(encoding="utf-8"))
    document.pop(tool_pins.IDENTITIES, None)
    pins_path.write_text(json.dumps(document), encoding="utf-8")
    assert tool_pins.read_identity(pins_path, "alpha") is None

    def mutate() -> None:
        spec = external_config.load_upstreams()["alpha"]
        pins = tool_pins.read_pins(pins_path, "alpha")
        tool_pins.write_pins(pins_path, "alpha", pins, identity=tool_pins.identity_digest(spec))

    _after_first_run(monkeypatch, mutate)
    code, rec = _run(tmp_path, _SAME)
    assert code == 0
    assert [line["value"] for line in _lines(capsys.readouterr().out)] == [1, 2]
    assert _task_ids(rec, "generation") == ["need-1", "need-2"]
    assert _events(rec, "reuse_hit") == []


def test_rewritten_identity_refuses_before_reuse(tmp_path, monkeypatch, capsys):
    """Fails if a need runs or is reused after its upstream's identity was rewritten."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    pins_path = tmp_path / "pins.json"

    def mutate() -> None:
        pins = tool_pins.read_pins(pins_path, "alpha")
        tool_pins.write_pins(pins_path, "alpha", pins, identity="0" * 64)

    _after_first_run(monkeypatch, mutate)
    code, rec = _run(tmp_path, _SAME)
    assert code == 1
    assert "failed: discovered_identity_changed" in capsys.readouterr().err
    results = [e for e in _events(rec, "result") if e["task_id"] == "need-2"]
    assert [e["error_type"] for e in results] == ["discovered_identity_changed"]
    assert _events(rec, "reuse_hit") == []
    assert _calls(root, "alpha").splitlines() == ["fetch"]


def test_cross_run_bound_applies_to_reuse(tmp_path, monkeypatch, capsys):
    """Fails if a reused run is not counted against and refused at the cross-run bound."""
    root = _setup(
        tmp_path, monkeypatch, {"alpha": {"code_runs_allowed": True, "code_call_bound": 2}}
    )
    _repin(tmp_path, "alpha")
    code, rec = _run(tmp_path, [("same need", _fetch_code(1))] * 3)
    assert code == 1
    assert _task_ids(rec, "generation") == ["need-1"]
    assert _task_ids(rec, "reuse_hit") == ["need-2", "need-3"]
    refusals = [e for e in _events(rec, "refusal") if e["task_id"] == "need-3"]
    assert [e["error_type"] for e in refusals] == ["code_call_bound_reached"]
    assert len(_calls(root, "alpha").splitlines()) == 2


@pytest.mark.parametrize(
    "refusal",
    [
        upstream_code_run_gate.GateRefusal.CALL_LIMIT_EXCEEDED,
        upstream_code_run_gate.GateRefusal.TOOL_NOT_READ_ONLY,
    ],
)
def test_per_call_gate_applies_to_reuse(tmp_path, monkeypatch, capsys, refusal):
    """Fails if a reused run's calls do not pass upstream_code_run_gate.decide_call."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    real = upstream_code_run_gate.decide_call
    seen = [0]

    def spy(scope, tool, call_number):
        if scope.listed:
            seen[0] += 1
            if seen[0] == 2:
                name = tool if type(tool) is str else ""
                return upstream_code_run_gate.GateDecision(name, name.partition("/")[0], refusal)
        return real(scope, tool, call_number)

    monkeypatch.setattr(upstream_code_run_gate, "decide_call", spy)
    code, rec = _run(tmp_path, _SAME)
    assert code == 1
    assert _task_ids(rec, "reuse_hit") == ["need-2"]
    (event,) = _events(rec, "refusal")
    assert event["task_id"] == "need-2"
    assert event["detail"]["pep"] == upstream_code_run_gate.PEP == "upstream_code_run_gate"
    assert event["error_type"] == refusal.value
    assert _calls(root, "alpha").splitlines() == ["fetch"]


def test_unclean_need_not_recorded(tmp_path, monkeypatch, capsys):
    """Fails if a need refused at its call is reused or the batch goes on past it."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    code, rec = _run(tmp_path, [("x", _BETA_CODE), ("x", _BETA_CODE)])
    assert code == 1
    assert _events(rec, "reuse_hit") == []
    assert _task_ids(rec, "generation") == ["need-1"]
    assert all(e["task_id"] == "need-1" for e in _events(rec, "attempt"))
    assert _calls(root, "beta") == ""


def test_reuse_writes_no_new_state(tmp_path, monkeypatch, capsys):
    """Fails if a run with reuse leaves any file beyond the record, stub logs, spend ledger
    and the one kept program."""
    _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    rec = tmp_path / "r.jsonl"
    argv = ["run-attended-code", "--record", str(rec), *_write_needs(tmp_path, _SAME)]
    before = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
    assert _invoke(argv) == 0
    after = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
    allowed = {"r.jsonl", "home/ad-mcp-spend/ledger.jsonl"}
    # The first need's clean run keeps its code once; the reused run keeps the same code.
    kept = kept_programs.kept_name(contract.code_sha256(_SAME[0][1]))
    allowed.add(f"home/ad-mcp-kept/{kept}@{kept_programs.VERSION}.json")
    allowed |= {
        f"stubs/{name}/{leaf}"
        for name in ("alpha", "beta", "gamma")
        for leaf in (
            "calls.log",
            "pid",
        )
    }
    assert after - before <= allowed
    assert _task_ids(rec, "reuse_hit") == ["need-2"]
