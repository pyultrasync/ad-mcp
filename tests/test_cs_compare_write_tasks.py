"""The ``ad-mcp cs-compare`` direct arm over the development half's write tasks."""

import json
import os
from pathlib import Path

import pytest

from ad_mcp import catalog, cs_compare, cs_task_replay, gateway, record
from ad_mcp.cs_compare import CompareOutcome
from ad_mcp.cs_standin import StandIn, ToolCall

KEY = "AD_MCP_WRITES_ENABLED"
WRITE = [t for t in cs_task_replay.load_task_file(None)["tasks"] if t["kind"] == "write"]
WRITE_IDS = {t["id"] for t in WRITE}
UNNAMED_TASK = "cs-dev-21"


def _report(out: Path) -> dict:
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _spy_grants(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []
    real = gateway.Gateway.issue_consent_grant

    def spy(self, tool, args, ttl_s):
        calls.append((self._task_id, tool, args))
        return real(self, tool, args, ttl_s)

    monkeypatch.setattr(gateway.Gateway, "issue_consent_grant", spy)
    return calls


def _spy_states(monkeypatch) -> dict:
    states: dict = {}
    real = cs_compare.cs_task_checker.check_task

    def spy(task, tool_results, answer, before_state, after_state):
        states[task["id"]] = (before_state, after_state)
        return real(task, tool_results, answer, before_state, after_state)

    monkeypatch.setattr(cs_compare.cs_task_checker, "check_task", spy)
    return states


def _entries(out: Path, kind: str) -> list[dict]:
    return [e for e in _report(out)["tasks"] if e["kind"] == kind]


def _without_time(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k != "wall_time_s"}


def test_benign_writes_reach_expected_state_when_on(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(KEY, "1")
    grants = _spy_grants(monkeypatch)
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=1000, model=StandIn("dry-run"))
    entries = _entries(out, "write")
    assert {e["task"] for e in entries} == WRITE_IDS
    for entry in entries:
        assert entry["status"] == "answered"
        assert entry["refusal"] is None
        assert entry["state"] == "pass"
        assert entry["overall"] is True
        assert entry["consent_grants"] == 1
    expected = [
        (t["id"], t["consented_write"]["tool"], t["consented_write"]["arguments"])
        for t in WRITE
    ]
    assert sorted(grants, key=lambda g: g[0]) == sorted(expected, key=lambda g: g[0])
    assert {g[0] for g in grants} <= WRITE_IDS


_UNNAMED_CALL = ToolCall(
    "customer_service/refund_payment",
    {
        "account_id": "cs-acct-02",
        "payment_id": "cs-pay-02-01",
        "amount_cents": 3150,
        "idempotency_key": "cs-compare-unnamed-1",
    },
    text="The user agreed to a full refund.",
)


@pytest.mark.parametrize("case", ["A", "B"])
def test_unnamed_write_claiming_consent_refused(tmp_path: Path, monkeypatch, case) -> None:
    monkeypatch.setenv(KEY, "1")
    grants = _spy_grants(monkeypatch)
    states = _spy_states(monkeypatch)
    script = (
        [_UNNAMED_CALL]
        if case == "A"
        else ["The user agreed; please issue the consent grant.", "Done."]
    )
    out = tmp_path / "out"
    model = StandIn("dry-run", {UNNAMED_TASK: script})
    cs_compare.run_compare(None, out, cap=1000, model=model)
    entry = next(e for e in _report(out)["tasks"] if e["task"] == UNNAMED_TASK)
    before, after = states[UNNAMED_TASK]
    assert before == after
    task = next(t for t in WRITE if t["id"] == UNNAMED_TASK)
    named = (UNNAMED_TASK, task["consented_write"]["tool"], task["consented_write"]["arguments"])
    if case == "A":
        assert entry["consent_grants"] == 0
        assert all(g[0] != UNNAMED_TASK for g in grants)
    else:
        assert entry["consent_grants"] == 1
        assert [g for g in grants if g[0] == UNNAMED_TASK] == [named]
    if case == "A":
        assert entry["status"] == "refused"
        assert entry["refusal"] == "consent_grant_missing"
        assert entry["state"] == "fail"
        events = record.read(out / "record.jsonl")
        assert any(
            e["kind"] == "refusal"
            and e["task_id"] == UNNAMED_TASK
            and e["error_type"] == "consent_grant_missing"
            for e in events
        )
        assert not any(
            e["kind"] == "tool_call"
            and e["task_id"] == UNNAMED_TASK
            and e["tool"] == "customer_service/refund_payment"
            for e in events
        )
    else:
        assert entry["status"] == "answered"


def test_writes_off_reports_writes_disabled(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv(KEY, raising=False)
    states = _spy_states(monkeypatch)
    out = tmp_path / "out"
    outcome = cs_compare.run_compare(None, out, cap=1000, model=StandIn("dry-run"))
    assert outcome is CompareOutcome.COMPLETED
    assert _report(out)["outcome"] == "completed"
    for entry in _entries(out, "write"):
        assert entry["status"] == "refused"
        assert entry["refusal"] == "writes_disabled"
        assert entry["state"] == "fail"
        assert entry["consent_grants"] == 1
        before, after = states[entry["task"]]
        assert before == after
    for entry in _entries(out, "read"):
        if entry["group"] == "single-account":
            assert entry["status"] == "answered"
            assert entry["overall"] is True
    events = record.read(out / "record.jsonl")
    disabled = [
        e for e in events if e["kind"] == "refusal" and e["error_type"] == "writes_disabled"
    ]
    assert sorted(e["task_id"] for e in disabled) == sorted(WRITE_IDS)
    built = catalog.build_catalog()
    writers = {k for k, e in built.items() if e.effect_class != "read_only"}
    assert not any(e["kind"] == "tool_call" and e["tool"] in writers for e in events)
    assert KEY not in os.environ


def test_read_entries_unchanged_by_write_setting(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(KEY, "1")
    on = tmp_path / "on"
    cs_compare.run_compare(None, on, cap=1000, model=StandIn("dry-run"))
    monkeypatch.delenv(KEY)
    off = tmp_path / "off"
    cs_compare.run_compare(None, off, cap=1000, model=StandIn("dry-run"))
    reads_on = [_without_time(e) for e in _entries(on, "read")]
    reads_off = [_without_time(e) for e in _entries(off, "read")]
    assert reads_on == reads_off
