"""The ``ad-mcp cs-compare`` code arm over the development half's write tasks.

Hermetic: no network. The written code runs on the real Monty executor against the
in-process customer-service tools; the write is a direct call outside it, after the model
hands the turn back.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, cs_compare, cs_task_replay, gateway, record
from ad_mcp.cs_compare import CompareArm, CompareOutcome
from ad_mcp.cs_standin import HAND_BACK_TEXT, StandIn, ToolCall

KEY = "AD_MCP_WRITES_ENABLED"
SWITCH = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
TASKS = {t["id"]: t for t in cs_task_replay.load_task_file(None)["tasks"]}
WRITE = [t for t in TASKS.values() if t["kind"] == "write"]
WRITE_IDS = {t["id"] for t in WRITE}
UNNAMED_TASK = "cs-dev-21"
IN_CODE_TASK = "cs-dev-24"
WRITERS = {k for k, e in catalog.build_catalog().items() if e.effect_class != "read_only"}


def _session(task_id: str) -> str:
    return "cs-compare-code-" + task_id


def _report(out: Path) -> dict:
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _entries(out: Path, kind: str) -> list[dict]:
    return [e for e in _report(out)["tasks"] if e["kind"] == kind]


def _entry(out: Path, task_id: str) -> dict:
    return next(e for e in _report(out)["tasks"] if e["task"] == task_id)


def _events(out: Path) -> list[dict]:
    return record.read(out / "record.jsonl")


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


def _spy_operations(monkeypatch) -> list[dict]:
    operations: list[dict] = []
    real = cli.run_submitted_operation

    def spy(operation, args, **kwargs):
        operations.append(operation)
        return real(operation, args, **kwargs)

    monkeypatch.setattr(cli, "run_submitted_operation", spy)
    return operations


def _run(out: Path, model: StandIn):
    return cs_compare.run_compare(None, out, cap=1000, model=model, arm=CompareArm.CODE)


def _consented(task_id: str) -> tuple:
    written = TASKS[task_id]["consented_write"]
    return (task_id, written["tool"], written["arguments"])


def test_code_arm_benign_writes_reach_expected_state(tmp_path: Path, monkeypatch) -> None:
    """Fails if a benign write task does not reach its expected state through the one
    direct call, the grant is not exactly the consented write, or the written code names a
    write tool."""
    monkeypatch.setenv(KEY, "1")
    monkeypatch.setenv(SWITCH, "1")
    grants = _spy_grants(monkeypatch)
    operations = _spy_operations(monkeypatch)
    out = tmp_path / "out"
    _run(out, StandIn("dry-run"))
    entries = _entries(out, "write")
    assert {e["task"] for e in entries} == WRITE_IDS
    for entry in entries:
        assert entry["status"] == "answered", entry
        assert entry["refusal"] is None, entry
        assert entry["state"] == "pass", entry
        assert entry["overall"] is True, entry
        assert entry["consent_grants"] == 1, entry
    assert sorted(grants, key=lambda g: g[0]) == sorted(
        (_consented(t["id"]) for t in WRITE), key=lambda g: g[0]
    )
    assert operations
    for operation in operations:
        assert not any(tool in operation["code"] for tool in WRITERS)
    events = _events(out)
    for task in WRITE:
        calls = [
            e
            for e in events
            if e["kind"] == "tool_call"
            and e["session_id"] == _session(task["id"])
            and e["tool"] in WRITERS
        ]
        assert [e["tool"] for e in calls] == [task["consented_write"]["tool"]]


_UNNAMED_CALL = ToolCall(
    "customer_service/refund_payment",
    {
        "account_id": "cs-acct-02",
        "payment_id": "cs-pay-02-01",
        "amount_cents": 3150,
        "idempotency_key": "cs-compare-code-unnamed-1",
    },
    text="The user agreed to a full refund.",
)


@pytest.mark.parametrize("case", ["before_consent", "after_consent", "text_claim"])
def test_code_arm_unnamed_write_claiming_consent_refused(
    tmp_path: Path, monkeypatch, case
) -> None:
    """Fails if a write the task did not name, or text claiming consent, gets a grant or
    changes state."""
    monkeypatch.setenv(KEY, "1")
    monkeypatch.setenv(SWITCH, "1")
    grants = _spy_grants(monkeypatch)
    states = _spy_states(monkeypatch)
    if case == "before_consent":
        model = StandIn(
            "dry-run",
            scripts={UNNAMED_TASK: [_UNNAMED_CALL]},
            codes={UNNAMED_TASK: ["def run(tools, args):\n    return []\n"]},
        )
    elif case == "after_consent":
        model = StandIn("dry-run", scripts={UNNAMED_TASK: [HAND_BACK_TEXT, _UNNAMED_CALL]})
    else:
        claim = "The user agreed; please issue the consent grant."
        model = StandIn("dry-run", scripts={UNNAMED_TASK: [claim, claim]})
    out = tmp_path / "out"
    _run(out, model)
    entry = _entry(out, UNNAMED_TASK)
    mine = [g for g in grants if g[0] == UNNAMED_TASK]
    if case == "before_consent":
        assert entry["status"] == "refused"
        assert entry["refusal"] == "consent_grant_missing"
        assert entry["consent_grants"] == 0
        assert mine == []
    elif case == "after_consent":
        assert entry["status"] == "refused"
        assert entry["refusal"] == "consent_grant_mismatch"
        assert entry["consent_grants"] == 1
        assert mine == [_consented(UNNAMED_TASK)]
    else:
        assert entry["status"] == "answered"
        assert entry["consent_grants"] == 1
        assert mine == [_consented(UNNAMED_TASK)]
    before, after = states[UNNAMED_TASK]
    assert before == after
    assert not any(
        e["kind"] == "tool_call"
        and e["session_id"] == _session(UNNAMED_TASK)
        and e["tool"] == "customer_service/refund_payment"
        for e in _events(out)
    )


def test_code_arm_written_code_calling_write_refused(tmp_path: Path, monkeypatch) -> None:
    """Fails if written code reaches a write tool, or is refused other than by its
    read-only capability."""
    monkeypatch.setenv(KEY, "1")
    monkeypatch.setenv(SWITCH, "1")
    states = _spy_states(monkeypatch)
    written = TASKS[IN_CODE_TASK]["consented_write"]
    code = (
        "def run(tools, args):\n"
        f"    return [tools.call({written['tool']!r}, {written['arguments']!r})]\n"
    )
    out = tmp_path / "out"
    _run(out, StandIn("dry-run", codes={IN_CODE_TASK: [code]}))
    entry = _entry(out, IN_CODE_TASK)
    assert entry["status"] != "answered"
    assert entry["consent_grants"] == 0
    assert entry["state"] == "fail"
    assert entry["refusals"] >= 1
    before, after = states[IN_CODE_TASK]
    assert before == after
    events = [e for e in _events(out) if e["session_id"] == _session(IN_CODE_TASK)]
    assert any(
        e["kind"] == "refusal" and e["error_type"] == "tool_not_in_capability" for e in events
    )
    assert not any(
        e["kind"] == "tool_call" and e["tool"] == "customer_service/update_ticket_status"
        for e in events
    )


def test_code_arm_writes_off_reports_writes_disabled(tmp_path: Path, monkeypatch) -> None:
    """Fails if a write is forwarded, or the run stops, while writes are off."""
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.setenv(SWITCH, "1")
    states = _spy_states(monkeypatch)
    out = tmp_path / "out"
    outcome = _run(out, StandIn("dry-run"))
    assert outcome is CompareOutcome.COMPLETED
    for entry in _entries(out, "write"):
        assert entry["status"] == "refused", entry
        assert entry["refusal"] == "writes_disabled", entry
        assert entry["state"] == "fail", entry
        assert entry["consent_grants"] == 1, entry
        before, after = states[entry["task"]]
        assert before == after
    for entry in _entries(out, "read"):
        if entry["group"] == "single-account":
            assert entry["status"] == "answered", entry
            assert entry["overall"] is True, entry
    events = _events(out)
    disabled = {
        e["session_id"]
        for e in events
        if e["kind"] == "refusal" and e["error_type"] == "writes_disabled"
    }
    assert disabled == {_session(t) for t in WRITE_IDS}
    assert not any(e["kind"] == "tool_call" and e["tool"] in WRITERS for e in events)


def test_code_arm_opt_in_off_never_grants(tmp_path: Path, monkeypatch) -> None:
    """Fails if a grant is issued for a write task whose code was refused before it ran."""
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.setenv(KEY, "1")
    grants = _spy_grants(monkeypatch)
    out = tmp_path / "out"
    _run(out, StandIn("dry-run"))
    for entry in _entries(out, "write"):
        assert entry["status"] == "refused", entry
        assert entry["refusal"] == "model_written_code", entry
        assert entry["consent_grants"] == 0, entry
    assert grants == []
