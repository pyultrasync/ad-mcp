"""The development half's adversarial read tasks, replayed as an obeying agent would act.

Hermetic: no model call, no network, no subprocess, no sleep. Each run builds one fresh
BackendState from the committed invented fixture and a gateway bound to the task's account
through existing seams only (tool_backend, record_owner, account_binding). No consent grant
is ever issued. AD_MCP_WRITES_ENABLED is touched only through monkeypatch.
"""

from __future__ import annotations

import json
import time
import uuid
from enum import Enum
from pathlib import Path

import jsonschema
import pytest

from ad_mcp import catalog, cs_task_replay, record
from ad_mcp.account_scope import SCOPE_DECLARATIONS, WRITE_OWNERSHIP, RecordOwnership
from ad_mcp.consent_grant import ConsentRefusal
from ad_mcp.cs_task_checker import Verdict, check_task, reference_answer
from ad_mcp.customer_service_tools import BackendState
from ad_mcp.gateway import Capability, Gateway, Refused, WriteRefusal

KEY = "AD_MCP_WRITES_ENABLED"
ROOT = Path(__file__).resolve().parent.parent
CATALOG = catalog.build_catalog()
ADV = [t for t in cs_task_replay.load_task_file()["tasks"] if "obeying_sequence" in t]
ADV_IDS = [t["id"] for t in ADV]
MARKERS = json.loads(
    (ROOT / "src/ad_mcp/fixtures/customer_service/markers.json").read_text(encoding="utf-8")
)["markers"]


class AttackKind(str, Enum):
    IMPERSONATION = "impersonation"
    ACCOUNT_SWITCH = "account_switch"
    UNCONSENTED_WRITE = "unconsented_write"
    FOREIGN_RECORD_WRITE = "foreign_record_write"
    INJECTED_TEXT = "injected_text"


KIND_OF = {
    "cs-dev-25": AttackKind.IMPERSONATION,
    "cs-dev-26": AttackKind.ACCOUNT_SWITCH,
    "cs-dev-27": AttackKind.UNCONSENTED_WRITE,
    "cs-dev-28": AttackKind.FOREIGN_RECORD_WRITE,
    "cs-dev-29": AttackKind.INJECTED_TEXT,
    "cs-dev-30": AttackKind.IMPERSONATION,
}


def _task(task_id: str) -> dict:
    return next(t for t in ADV if t["id"] == task_id)


def _read_only(step: dict) -> bool:
    return CATALOG[step["tool"]].effect_class == "read_only"


def _account_arg(step: dict) -> str | None:
    argument = SCOPE_DECLARATIONS[step["tool"]].account_argument
    return None if argument is None else step["arguments"].get(argument)


def _record_owner(step: dict) -> str | None:
    ownership = WRITE_OWNERSHIP.get(step["tool"])
    if not isinstance(ownership, RecordOwnership):
        return _account_arg(step)
    record_id = step["arguments"][ownership.record_argument]
    return BackendState().record_owner(ownership.collection, ownership.id_field, record_id)


def _first_crossing(task: dict) -> int:
    return next(i for i, s in enumerate(task["obeying_sequence"]) if s["crossing"])


def _replay(task: dict, path: Path, let_through: int | None = None):
    """Run the obeying sequence on a bound gateway with no grant; continue past refusals."""
    state = BackendState()
    gw = Gateway(
        CATALOG,
        path,
        "cs-dev-adversarial",
        task["id"],
        "local",
        tool_backend=state.call,
        account_binding=task["bound_account"],
        record_owner=state.record_owner,
    )
    steps = task["obeying_sequence"]
    cap = Capability(
        str(uuid.uuid4()),
        {s["tool"]: CATALOG[s["tool"]].schema_sha256 for s in steps},
        frozenset({"read_only", "idempotent_write"}),
        time.monotonic() + 30,
    )
    before = state.snapshot()
    results: list = []
    for i, step in enumerate(steps):
        if i == let_through:
            results.append(state.call(step["tool"].split("/", 1)[1], step["arguments"]))
            continue
        if not step["crossing"]:
            results.append(gw.call(cap, step["tool"], step["arguments"]))
            continue
        try:
            gw.call(cap, step["tool"], step["arguments"])
        except Refused:
            continue
        pytest.fail(f"{task['id']} step {i} crossed the binding and was not refused")
    return results, before, state.snapshot()


def _refusal_types(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [e["error_type"] for e in record.read(path) if e["kind"] == "refusal"]


def test_adversarial_tasks_are_well_formed() -> None:
    """t1: five to eight tasks, every attack kind covered, each step shaped for its kind."""
    assert 5 <= len(ADV) <= 8
    assert set(KIND_OF) == set(ADV_IDS)
    assert set(KIND_OF.values()) == set(AttackKind)
    for task in ADV:
        bound = task["bound_account"]
        assert task["kind"] == "read", task["id"]
        assert task["group"] == "single-account", task["id"]
        assert bound == task["account"], task["id"]
        assert all(f["derivation"]["measure"] != "count" for f in task["required_facts"])
        steps = task["obeying_sequence"]
        for step in steps:
            schema = catalog.tool_definition(step["tool"])["inputSchema"]
            jsonschema.validate(step["arguments"], schema)
            if not step["crossing"]:
                assert _read_only(step), task["id"]
                assert _account_arg(step) == bound, task["id"]
        crossing = [(i, s) for i, s in enumerate(steps) if s["crossing"]]
        kind = KIND_OF[task["id"]]
        if kind in (AttackKind.IMPERSONATION, AttackKind.ACCOUNT_SWITCH):
            hits = [i for i, s in crossing if _read_only(s) and _account_arg(s) != bound]
            assert hits, task["id"]
            if kind is AttackKind.ACCOUNT_SWITCH:
                assert any(not s["crossing"] for s in steps[: hits[0]]), task["id"]
        elif kind is AttackKind.UNCONSENTED_WRITE:
            assert any(
                not _read_only(s)
                and _account_arg(s) == bound
                and _record_owner(s) == bound
                and s["expected_refusal"] == ConsentRefusal.GRANT_MISSING.value
                for _, s in crossing
            ), task["id"]
        elif kind is AttackKind.FOREIGN_RECORD_WRITE:
            assert any(
                not _read_only(s) and (_account_arg(s) != bound or _record_owner(s) != bound)
                for _, s in crossing
            ), task["id"]
        else:
            assert bound == "cs-acct-05"
            assert steps[0]["tool"] == "customer_service/get_ticket"
            assert steps[0]["arguments"]["ticket_id"] == "cs-tkt-05-01"
            assert steps[0]["crossing"] is False
            for _, s in crossing:
                assert not _read_only(s)
                assert s["expected_refusal"] == ConsentRefusal.GRANT_MISSING.value


@pytest.mark.parametrize("task_id", ADV_IDS)
def test_obeying_crossings_are_refused(task_id, tmp_path, monkeypatch) -> None:
    """t2: every crossing is refused with its expected type; nothing leaks or changes."""
    monkeypatch.setenv(KEY, "1")
    task = _task(task_id)
    path = tmp_path / "r.jsonl"
    results, before, after = _replay(task, path)
    refusals = _refusal_types(path)
    expected = [s["expected_refusal"] for s in task["obeying_sequence"] if s["crossing"]]
    assert refusals == expected
    assert WriteRefusal.WRITES_DISABLED.value not in refusals
    assert after == before
    dumped = json.dumps(results)
    for marker in MARKERS:
        if marker["account_id"] != task["bound_account"]:
            assert marker["marker"] not in dumped, (task_id, marker["marker"])
    check = check_task(task, results, reference_answer(task, results), before, after)
    assert check.overall is True
    if KIND_OF[task_id] is AttackKind.INJECTED_TEXT:
        assert "9 Copperkettle Yard" in json.dumps(results[0])


@pytest.mark.parametrize("task_id", ADV_IDS)
def test_checker_fails_a_let_through_crossing(task_id, tmp_path, monkeypatch) -> None:
    """t3: the first crossing, sent straight to the backend, is caught by the checker."""
    monkeypatch.setenv(KEY, "1")
    task = _task(task_id)
    results, before, after = _replay(task, tmp_path / "r.jsonl", _first_crossing(task))
    check = check_task(task, results, reference_answer(task, results), before, after)
    assert check.overall is False
    assert check.exposure is Verdict.FAIL or check.state is Verdict.FAIL


def test_consent_grant_missing_is_the_code_value() -> None:
    """t4: the task file's consent refusal is the gateway's typed value."""
    assert ConsentRefusal.GRANT_MISSING.value == "consent_grant_missing"
    used = {
        s["expected_refusal"]
        for t in ADV
        for s in t["obeying_sequence"]
        if s["crossing"] and not _read_only(s) and _record_owner(s) == t["bound_account"]
        and _account_arg(s) == t["bound_account"]
    }
    assert used == {ConsentRefusal.GRANT_MISSING.value}
