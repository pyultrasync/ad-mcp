"""Every stored-operation validate and run path outside run-operation consults promotion_events.

Hermetic: tests/conftest.py puts the promotion ledger under ``tmp_path / "home"``; no network
and no stdio child. Synthetic values only.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from reviewed_signing import promote_reviewed
from test_promotion_events import _event

from ad_mcp import cli, contract, demo, promotion_events, record, store

_RETIRED = "AD_MCP_RUN_OPERATION_CHECKS_PROMOTION_EVENTS"


def _reviewed_copy(src: Path, tmp_path: Path, **override: str) -> Path:
    operation = json.loads(src.read_text())
    operation["trust_tier"] = "promoted_reviewed"
    operation.update(override)
    path = tmp_path / "reviewed.json"
    path.write_text(json.dumps(operation))
    return path


def _kinds(rec: Path, kind: str) -> list[dict]:
    if not rec.exists():
        return []
    return [e for e in record.read(rec) if e["kind"] == kind]


def _assert_run_example_refused(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cli, "_EXAMPLE_PATH", _reviewed_copy(cli._EXAMPLE_PATH, tmp_path))
    rec = tmp_path / "rec.jsonl"
    with pytest.raises(contract.ContractError) as caught:
        cli.main(["run-example", "--record", str(rec)])
    assert caught.value.code == promotion_events.REFUSAL_REASON
    assert _kinds(rec, "attempt") == []


def test_run_example_refuses_reviewed_without_event(monkeypatch, tmp_path):
    """Fails if run-example runs a reviewed operation with no promotion event."""
    _assert_run_example_refused(monkeypatch, tmp_path)


def test_run_example_accepts_reviewed_with_event(monkeypatch, tmp_path, capsys):
    """Fails if run-example refuses a reviewed operation whose promotion event is recorded."""
    path = _reviewed_copy(cli._EXAMPLE_PATH, tmp_path)
    promotion_events.append(_event(json.loads(path.read_text())))
    monkeypatch.setattr(cli, "_EXAMPLE_PATH", path)
    rec = tmp_path / "rec.jsonl"
    assert cli.main(["run-example", "--record", str(rec)]) is None
    assert [e["outcome"] for e in _kinds(rec, "result")] == ["ok"]


def test_demo_refuses_reviewed_without_event(monkeypatch, tmp_path):
    """Fails if the demo goes past validation with a reviewed operation and no event."""
    monkeypatch.setattr(demo, "_OPERATION_PATH", _reviewed_copy(demo._OPERATION_PATH, tmp_path))

    def behaviour(*args, **kwargs):
        raise AssertionError("validate_behaviour must not be reached")

    monkeypatch.setattr(contract, "validate_behaviour", behaviour)
    with pytest.raises(contract.ContractError) as caught:
        demo.run_demo(tmp_path / "store", tmp_path / "rec.jsonl", tmp_path / "server.jsonl")
    assert caught.value.code == promotion_events.REFUSAL_REASON
    assert not (tmp_path / "store").exists()


def test_demo_accepts_reviewed_with_event(monkeypatch, tmp_path):
    """Fails if the demo refuses a reviewed operation whose promotion event is recorded."""
    path = _reviewed_copy(demo._OPERATION_PATH, tmp_path)
    promotion_events.append(_event(json.loads(path.read_text())))
    monkeypatch.setattr(demo, "_OPERATION_PATH", path)

    class _Reached(Exception):
        pass

    def behaviour(*args, **kwargs):
        raise _Reached

    monkeypatch.setattr(contract, "validate_behaviour", behaviour)
    with pytest.raises(_Reached):
        demo.run_demo(tmp_path / "store", tmp_path / "rec.jsonl", tmp_path / "server.jsonl")


def test_promote_then_run_example_accepted(monkeypatch, tmp_path, capsys):
    """Fails if promotion refuses itself, or run-example refuses what promotion recorded."""
    operation = json.loads(cli._EXAMPLE_PATH.read_text())
    root = tmp_path / "store"
    event = promote_reviewed(root, tmp_path / "promote.jsonl", operation, key_dir=tmp_path)
    assert event["kind"] == "promotion"
    assert event["detail"]["to_trust_tier"] == "promoted_reviewed"
    assert len(_kinds(promotion_events.ledger_path(), "promotion")) == 1
    promoted = store.get(root, operation["name"], operation["version"], "s1")
    promoted_path = tmp_path / "promoted.json"
    promoted_path.write_text(json.dumps(promoted))
    monkeypatch.setattr(cli, "_EXAMPLE_PATH", promoted_path)
    rec = tmp_path / "rec.jsonl"
    assert cli.main(["run-example", "--record", str(rec)]) is None
    assert [e["outcome"] for e in _kinds(rec, "result")] == ["ok"]


def test_retired_variable_does_not_reopen_run_example(monkeypatch, tmp_path):
    """Fails if setting the retired variable to anything but 1 lets run-example skip the check."""
    monkeypatch.setenv(_RETIRED, "0")
    _assert_run_example_refused(monkeypatch, tmp_path)
