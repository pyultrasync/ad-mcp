"""Drift battery, kept-rerun path: `run-attended-code --kept NAME VERSION` reruns a kept
model-written program only while its pin is undrifted.

Each reason in the shared drift table (tests/drift_harness.py) is applied between a clean rerun
and a second rerun, and reuse is read only from typed record events.
"""

from pathlib import Path

import drift_harness as h
import pytest
from test_kept_programs import _fetch_code, _invoke, _root, _run
from test_run_attended_code_multi_need import _DECLARED
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls

from ad_mcp.attended_reuse import MissReason

DRIFT_PATH = "kept_rerun"
REASONS = tuple(h.MUTATORS)
REFUSAL = {
    r: (
        "discovered_identity_changed"
        if r is MissReason.IDENTITY_CHANGED
        else "code_run_pin_mismatch"
    )
    for r in REASONS
}


@pytest.fixture(autouse=True)
def _opt_in_off(monkeypatch):
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")


def _kept(tmp_path: Path) -> tuple[str, str]:
    assert _run(tmp_path, _fetch_code(1)) == 0
    (path,) = sorted(_root(tmp_path).glob("*.json"))
    name, version = path.stem.split("@")
    return name, version


def _rerun(tmp_path: Path, name: str, version: str, label: str) -> tuple[int, Path]:
    rec = tmp_path / f"{label}.jsonl"
    argv = ["run-attended-code", "--kept", name, version, "--record", str(rec)]
    return _invoke(argv), rec


@pytest.mark.parametrize("reason", REASONS, ids=lambda r: f"{DRIFT_PATH}:{r.value}")
def test_unchanged_pin_reruns_kept(reason, tmp_path, monkeypatch, capsys):
    """Fails if, with no drift, the kept program does not rerun with one reuse_hit."""
    h.baseline(tmp_path, monkeypatch, _DECLARED)
    name, version = _kept(tmp_path)
    code, rec = _rerun(tmp_path, name, version, "rerun1")
    assert code == 0
    assert len(_events(rec, "reuse_hit")) == 1
    assert _events(rec, "generation") == []


@pytest.mark.parametrize("reason", REASONS, ids=lambda r: f"{DRIFT_PATH}:{r.value}")
def test_drift_reuses_nothing(reason, tmp_path, monkeypatch, capsys):
    """Fails if a rerun after a drift is not refused, reuses, or sends a call upstream."""
    stubs = h.baseline(tmp_path, monkeypatch, _DECLARED)
    name, version = _kept(tmp_path)
    code, rec = _rerun(tmp_path, name, version, "rerun1")
    assert code == 0
    assert len(_events(rec, "reuse_hit")) == 1
    before = _calls(stubs, h.UPSTREAM)
    h.MUTATORS[reason](stubs, h.pins_path(tmp_path))
    code, rec2 = _rerun(tmp_path, name, version, "rerun2")
    assert code == 1
    assert _events(rec2, "reuse_hit") == []
    assert [e["error_type"] for e in _events(rec2, "result")] == [REFUSAL[reason]]
    assert _calls(stubs, h.UPSTREAM) == before
