"""Drift battery, CLI rerun path: a reviewed operation reruns only while its pin is undrifted.

Each reason in the shared drift table (tests/drift_harness.py) is driven between a clean rerun
and a second rerun into the same record; reuse is read only from typed record events.
"""

import drift_harness as h
import pytest
from test_rerun_operation_upstreams import _rerun, _store
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls

from ad_mcp.rerun_operation import RerunCompleted, RerunRefused

DRIFT_PATH = "cli_rerun"
REASONS = tuple(h.MUTATORS)


@pytest.mark.parametrize("reason", REASONS, ids=lambda r: f"{DRIFT_PATH}:{r.value}")
def test_unchanged_pin_reruns_reviewed(reason, tmp_path, monkeypatch):
    """Fails if, with no drift, the reviewed operation does not rerun with one reuse_hit."""
    h.baseline(tmp_path, monkeypatch)
    root, op = _store(tmp_path)
    assert op["trust_tier"] == "promoted_reviewed"
    outcome, rec = _rerun(tmp_path, root, op)
    assert isinstance(outcome, RerunCompleted) and outcome.result.ok
    assert len(_events(rec, "reuse_hit")) == 1


@pytest.mark.parametrize("reason", REASONS, ids=lambda r: f"{DRIFT_PATH}:{r.value}")
def test_drift_reuses_nothing(reason, tmp_path, monkeypatch):
    """Fails if a rerun after a drift is not refused, reuses, or sends a call upstream."""
    stubs = h.baseline(tmp_path, monkeypatch)
    root, op = _store(tmp_path)
    outcome, rec = _rerun(tmp_path, root, op)
    assert isinstance(outcome, RerunCompleted)
    assert len(_events(rec, "reuse_hit")) == 1
    h.MUTATORS[reason](stubs, h.pins_path(tmp_path))
    outcome, rec = _rerun(tmp_path, root, op)
    assert isinstance(outcome, RerunRefused)
    assert len(_events(rec, "reuse_hit")) == 1
    assert len(_events(rec, "refusal")) == 1
    assert _calls(stubs, "alpha") == "fetch\n"
