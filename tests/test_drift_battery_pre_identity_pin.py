"""Drift battery, named case pre_identity_pin: a pin recorded before server identity existed.

The decision, verbatim. docs/SETUP.md (repin-tools section): "An upstream pinned before this
record existed is not checked until it is re-pinned with this command." tool_pins.identity_changed:
"a record without an identity (legacy) ... is unchecked: False".

Decided behaviour: such a pin is not identity-checked, so both reuse paths (the CLI rerun and the
run-attended-code session cache) reuse. The legacy pin is the baseline pin file with its top-level
identities key deleted. Hermetic: stdio stub and pin file under tmp_path, invented tools, writes off.
"""

import json
from pathlib import Path

import drift_harness as h
from test_rerun_operation_upstreams import _rerun, _store
from test_run_attended_code_multi_need import _DECLARED, _run
from test_run_attended_code_reuse import _SAME, _task_ids
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls

from ad_mcp import tool_pins
from ad_mcp.rerun_operation import RerunCompleted

CASE = "pre_identity_pin"


def _as_pre_identity(pins: Path) -> None:
    document = json.loads(pins.read_text(encoding="utf-8"))
    assert tool_pins.IDENTITIES in document
    del document[tool_pins.IDENTITIES]
    pins.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert tool_pins.IDENTITIES not in json.loads(pins.read_text(encoding="utf-8"))
    assert tool_pins.read_identity(pins, h.UPSTREAM) is None
    assert tool_pins.read_pins(pins, h.UPSTREAM) is not None


def test_pre_identity_pin_cli_rerun_reuses(tmp_path, monkeypatch):
    """Fails if a rerun under a pin with no identities key does not reuse, or backfills one."""
    stubs = h.baseline(tmp_path, monkeypatch)
    pins = h.pins_path(tmp_path)
    _as_pre_identity(pins)
    root, op = _store(tmp_path)
    assert op["trust_tier"] == "promoted_reviewed"
    outcome, rec = _rerun(tmp_path, root, op)
    assert isinstance(outcome, RerunCompleted) and outcome.result.ok
    assert len(_events(rec, "reuse_hit")) == 1
    assert _events(rec, "refusal") == []
    assert _calls(stubs, h.UPSTREAM) == "fetch\n"
    assert tool_pins.read_identity(pins, h.UPSTREAM) is None


def test_pre_identity_pin_session_cache_reuses(tmp_path, monkeypatch, capsys):
    """Fails if the second identical need under a pin with no identities key is not reused."""
    stubs = h.baseline(tmp_path, monkeypatch, _DECLARED)
    pins = h.pins_path(tmp_path)
    _as_pre_identity(pins)
    code, rec = _run(tmp_path, _SAME)
    assert code == 0
    assert _task_ids(rec, "generation") == ["need-1"]
    assert _task_ids(rec, "reuse_hit") == ["need-2"]
    assert _events(rec, "refusal") == []
    assert _calls(stubs, h.UPSTREAM).splitlines() == ["fetch", "fetch"]
    assert tool_pins.read_identity(pins, h.UPSTREAM) is None
