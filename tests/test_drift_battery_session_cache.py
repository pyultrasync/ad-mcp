"""Drift battery, session-cache path: `run-attended-code --need` reuses only an undrifted entry.

Each reason in the shared drift table (tests/drift_harness.py) is driven between the first and
second identical need; reuse is read only from typed record events.
"""

import drift_harness as h
import pytest
from test_run_attended_code_multi_need import _DECLARED, _run
from test_run_attended_code_reuse import _SAME, _after_first_run, _task_ids
from test_run_operation import _events

from ad_mcp.attended_reuse import MissReason

DRIFT_PATH = "session_cache"
REASONS = tuple(h.MUTATORS)


@pytest.mark.parametrize("reason", REASONS, ids=lambda r: f"{DRIFT_PATH}:{r.value}")
def test_unchanged_pin_reuses(reason, tmp_path, monkeypatch, capsys):
    """Fails if, with no drift, the second identical need is not answered by one reuse_hit."""
    h.baseline(tmp_path, monkeypatch, _DECLARED)
    code, rec = _run(tmp_path, _SAME)
    assert code == 0
    assert _task_ids(rec, "reuse_hit") == ["need-2"]
    assert _task_ids(rec, "generation") == ["need-1"]


@pytest.mark.parametrize("reason", REASONS, ids=lambda r: f"{DRIFT_PATH}:{r.value}")
def test_drift_reuses_nothing(reason, tmp_path, monkeypatch, capsys):
    """Fails if a drift landed between the needs still lets the second need reuse stale code."""
    root = h.baseline(tmp_path, monkeypatch, _DECLARED)
    _after_first_run(monkeypatch, lambda: h.MUTATORS[reason](root, h.pins_path(tmp_path)))
    code, rec = _run(tmp_path, _SAME)
    assert _events(rec, "reuse_hit") == []
    identity = reason is MissReason.IDENTITY_CHANGED
    assert _task_ids(rec, "generation") == (["need-1"] if identity else ["need-1", "need-2"])
    if identity:
        assert code == 1
        results = [e["error_type"] for e in _events(rec, "result") if e["task_id"] == "need-2"]
        assert results == ["discovered_identity_changed"]
