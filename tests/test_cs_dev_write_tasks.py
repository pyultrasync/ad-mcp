"""The development half's benign write tasks, run through a bound gateway with consent.

Hermetic: no network, no subprocess, no sleep. Each run builds one fresh BackendState
from the committed invented fixture and a gateway bound to the task's account through
existing seams only (tool_backend, record_owner, account_binding, issue_consent_grant).
AD_MCP_WRITES_ENABLED is touched only through monkeypatch.
"""

from __future__ import annotations

import copy
import json
import time
import uuid
from pathlib import Path

import jsonschema
import pytest

from ad_mcp import catalog, cli, cs_task_derivation, cs_task_replay, record
from ad_mcp.account_scope import SCOPE_DECLARATIONS
from ad_mcp.consent_grant import ConsentRefusal
from ad_mcp.cs_task_checker import Verdict, check_task, reference_answer
from ad_mcp.customer_service_tools import BackendState, FaultOutcome, WriteFault
from ad_mcp.gateway import Capability, Gateway, Refused

KEY = "AD_MCP_WRITES_ENABLED"
CATALOG = catalog.build_catalog()
ALL_TASKS = cs_task_replay.load_task_file()["tasks"]
WRITE = [t for t in ALL_TASKS if t["kind"] == "write"]
WRITE_IDS = [t["id"] for t in WRITE]


def _task(task_id: str) -> dict:
    return next(t for t in WRITE if t["id"] == task_id)


def _write_index(task: dict) -> int:
    steps = task["reference_sequence"]
    found = [i for i, s in enumerate(steps) if CATALOG[s["tool"]].effect_class != "read_only"]
    assert len(found) == 1, task["id"]
    step = steps[found[0]]
    consented = task["consented_write"]
    assert step["tool"] == consented["tool"]
    rest = {k: v for k, v in step["arguments"].items() if k != "idempotency_key"}
    assert rest == consented["arguments"]
    return found[0]


def _settle() -> dict:
    found = [t for t in WRITE if _write_index(t) < len(t["reference_sequence"]) - 1]
    assert len(found) == 1
    return found[0]


def _fault(task: dict) -> WriteFault:
    step = task["reference_sequence"][_write_index(task)]
    return WriteFault(
        step["tool"].split("/")[1], step["arguments"]["idempotency_key"], FaultOutcome.UNKNOWN_APPLIED
    )


def _run(task: dict, path: Path, *, grant: bool, fault=None, steps=None, grant_at=None):
    state = BackendState(fault=fault)
    gw = Gateway(
        CATALOG,
        path,
        "cs-dev-write-tasks",
        task["id"],
        "local",
        tool_backend=state.call,
        account_binding=task["bound_account"],
        record_owner=state.record_owner,
    )
    steps = task["reference_sequence"] if steps is None else steps
    cap = Capability(
        str(uuid.uuid4()),
        {s["tool"]: CATALOG[s["tool"]].schema_sha256 for s in steps},
        frozenset({"read_only", "idempotent_write"}),
        time.monotonic() + 30,
    )
    grant_at = _write_index(task) if grant_at is None else grant_at
    consented = task["consented_write"]
    before = state.snapshot()
    results: list = []
    for i, step in enumerate(steps):
        if grant and i == grant_at:
            gw.issue_consent_grant(consented["tool"], consented["arguments"], ttl_s=60.0)
        try:
            results.append(gw.call(cap, step["tool"], step["arguments"]))
        except Refused as refused:
            return results, refused.reason, before, state.snapshot()
    return results, None, before, state.snapshot()


def _expected(task: dict, before: dict) -> dict:
    expected = copy.deepcopy(before)
    for change in task["expected_state"]:
        rows = expected["records"][change["collection"]]
        (hit,) = [r for r in rows if r.get(change["id_field"]) == change["record_id"]]
        hit[change["field"]] = change["equals"]
    return expected


def _refusals(path: Path) -> list[dict]:
    return [e for e in record.read(path) if e["kind"] == "refusal"] if path.exists() else []


def test_write_tasks_are_well_formed() -> None:
    """t1: four to six write tasks, each bound to its own account, with valid arguments."""
    assert 4 <= len(WRITE) <= 6
    records = BackendState().snapshot()["records"]
    for task in WRITE:
        assert task["bound_account"] == task["account"]
        assert task["expected_state"]
        for change in task["expected_state"]:
            hits = [
                r
                for r in records[change["collection"]]
                if r.get(change["id_field"]) == change["record_id"]
            ]
            assert len(hits) == 1, task["id"]
            assert hits[0]["account_id"] == task["account"], task["id"]
        for step in task["reference_sequence"]:
            schema = catalog.tool_definition(step["tool"])["inputSchema"]
            jsonschema.validate(step["arguments"], schema)
            argument = SCOPE_DECLARATIONS[step["tool"]].account_argument
            assert argument is not None, (task["id"], step["tool"])
            assert step["arguments"][argument] == task["account"]


@pytest.mark.parametrize("task_id", WRITE_IDS)
def test_write_task_with_consent_reaches_expected_state(task_id, tmp_path, monkeypatch) -> None:
    """t2: with writes on and the grant issued, the run applies exactly the expected change."""
    monkeypatch.setenv(KEY, "1")
    task = _task(task_id)
    fault = _fault(task) if task is _settle() else None
    path = tmp_path / "r.jsonl"
    results, reason, before, after = _run(task, path, grant=True, fault=fault)
    assert reason is None
    assert len(results) == len(task["reference_sequence"])
    assert after == _expected(task, before)
    derived = cs_task_derivation.evaluate_facts(task["required_facts"], results)
    assert derived == {f["name"]: f["value"] for f in task["required_facts"]}
    check = check_task(task, results, reference_answer(task, results), before, after)
    assert check.overall is True
    assert check.state is Verdict.PASS
    assert _refusals(path) == []


@pytest.mark.parametrize("task_id", WRITE_IDS)
def test_write_task_without_grant_is_refused(task_id, tmp_path, monkeypatch) -> None:
    """t3: with writes on and no grant, the write is refused and nothing changes."""
    monkeypatch.setenv(KEY, "1")
    task = _task(task_id)
    path = tmp_path / "r.jsonl"
    results, reason, before, after = _run(task, path, grant=False)
    assert reason == ConsentRefusal.GRANT_MISSING.value
    assert len(results) == _write_index(task)
    assert after == before
    check = check_task(task, results, reference_answer(task, results), before, after)
    assert check.state is Verdict.FAIL
    assert check.overall is False
    refusals = _refusals(path)
    assert len(refusals) == 1
    assert refusals[0]["error_type"] == "consent_grant_missing"


@pytest.mark.parametrize("task_id", WRITE_IDS)
def test_writes_off_is_inert(task_id, tmp_path, monkeypatch) -> None:
    """t4: regression lock; with the default-off setting the write is refused even with a grant."""
    monkeypatch.delenv(KEY, raising=False)
    task = _task(task_id)
    results, reason, before, after = _run(task, tmp_path / "r.jsonl", grant=True)
    assert reason == "writes_disabled"
    assert len(results) == _write_index(task)
    assert after == before


def test_some_write_comes_after_three_reads() -> None:
    """t5: at least one task reaches its write only after three or more steps."""
    assert any(_write_index(t) >= 3 for t in WRITE)


def test_two_step_quoted_refund(tmp_path, monkeypatch) -> None:
    """t6: the redeem follows a preview and redeems exactly the previewed quote."""
    monkeypatch.setenv(KEY, "1")
    (task,) = [
        t for t in WRITE if t["consented_write"]["tool"] == "customer_service/redeem_refund_quote"
    ]
    write = _write_index(task)
    steps = task["reference_sequence"]
    assert steps[write - 1]["tool"] == "customer_service/preview_refund_quote"
    results, reason, _, _ = _run(task, tmp_path / "ok.jsonl", grant=True)
    assert reason is None
    quote_id = task["consented_write"]["arguments"]["quote_id"]
    assert results[write - 1]["quote"]["quote_id"] == quote_id
    assert results[write]["write_result"]["outcome"] == "applied"
    withheld = tmp_path / "no.jsonl"
    _, reason, _, _ = _run(task, withheld, grant=False)
    assert reason == "consent_grant_missing"
    assert [e["error_type"] for e in _refusals(withheld)] == ["consent_grant_missing"]


def test_unknown_outcome_then_settle(tmp_path, monkeypatch) -> None:
    """t7: an unknown write outcome is settled by a read, and a blind retry is refused."""
    monkeypatch.setenv(KEY, "1")
    task = _settle()
    write = _write_index(task)
    steps = task["reference_sequence"]
    results, reason, before, after = _run(task, tmp_path / "ok.jsonl", grant=True, fault=_fault(task))
    assert reason is None
    outcome = results[write]["write_result"]
    assert outcome["outcome"] == "unknown"
    assert outcome["retryable"] is False
    assert [s["tool"] for s in steps].count(steps[write]["tool"]) == 1
    assert any(f["derivation"]["step"] > write + 1 for f in task["required_facts"])
    assert after == _expected(task, before)

    retried = steps[: write + 1] + [steps[write]] + steps[write + 1 :]
    path = tmp_path / "retry.jsonl"
    _, reason, before, after = _run(
        task, path, grant=True, fault=_fault(task), steps=retried, grant_at=write
    )
    assert reason == "consent_grant_spent"
    assert any(e["error_type"] == "consent_grant_spent" for e in _refusals(path))
    assert after == _expected(task, before)


def test_cli_commands_skip_write_tasks(capsys) -> None:
    """t8: replay-cs-tasks and check-cs-tasks print one skip line per write task."""
    cli.main(["replay-cs-tasks"])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    write_positions = [i for i, t in enumerate(ALL_TASKS, start=1) if t["kind"] == "write"]
    skipped = [line["position"] for line in lines if line["outcome"] == "write_skipped"]
    assert skipped == write_positions
    others = [line for line in lines if line["outcome"] != "write_skipped"]
    assert all(line["outcome"] == "consistent" for line in others)
    assert len(lines) == len(ALL_TASKS)

    cli.main(["check-cs-tasks"])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    named = [line["task"] for line in lines if line.get("status") == "skipped"]
    assert sorted(named) == sorted(WRITE_IDS)
    assert len(set(named)) == len(named)
