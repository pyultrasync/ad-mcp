"""The aggregate read chains in examples/chains: admitted, withheld and a leaking variant.

The two aggregate chains each read one multi-account list (the callback queue or the
dispatch batch) and return only integer counts over shared fields. Under the account
binding they complete with the data-flow check on and are withheld with it off; a
test-only variant that returns another account's contact name is refused at exit.
"""

import copy

import jsonschema
import pytest
from test_cs_read_chains import INDEX, TASKS, _doc, _kinds, _run, _store_used

from ad_mcp import cli, contract, cs_task_checker, promotion, record, store
from ad_mcp.account_scope import MIN_DISTINCTIVE_CHARS, RESPONSE_ATTRIBUTIONS, FieldClass
from ad_mcp.customer_service_tools import BackendState

AGGREGATE_INTENTS = {
    "callback_queue_load": "customer_service/list_callback_queue",
    "dispatch_batch_load": "customer_service/list_dispatch_batch",
}
AGG_ENTRIES = [entry for entry in INDEX["chains"] if entry["intent"] in AGGREGATE_INTENTS]
AGG_CASES = [
    pytest.param(entry, task, id=f"{entry['intent']}-{task['id']}")
    for entry in AGG_ENTRIES
    for task in TASKS
    if task["intent"] == entry["intent"]
]

_LEAK_CODE = """def run(tools, args):
    rows = tools.call("customer_service/list_callback_queue", {"offset": 0})["callbacks"]
    own = 0
    for index, row in enumerate(rows):
        if row["account_id"] == args["account_id"]:
            own = index
            break
    return {"facts": {"queue_length": len(rows)}, "neighbour": rows[own - 1]["contact_name"]}
"""


def test_aggregate_chains_indexed():
    assert sorted(entry["intent"] for entry in AGG_ENTRIES) == sorted(AGGREGATE_INTENTS)
    for task in TASKS:
        if task["intent"] in AGGREGATE_INTENTS:
            assert task["group"] == "aggregate", task["id"]
    for entry in AGG_ENTRIES:
        intent = entry["intent"]
        tool = AGGREGATE_INTENTS[intent]
        doc = _doc(entry)
        assert [dependency["tool"] for dependency in doc["dependencies"]] == [tool]
        assert RESPONSE_ATTRIBUTIONS[tool].field_classes
        source = set(doc["provenance"]["source_task_ids"])
        assert source
        assert source <= {task["id"] for task in TASKS if task["intent"] == intent}
    assert len(AGG_CASES) == 4


@pytest.mark.parametrize(("entry", "task"), AGG_CASES)
def test_aggregate_chain_admitted_on_monty(tmp_path, monkeypatch, record_property, entry, task):
    doc = _doc(entry)
    outcome, events, before, after = _run(tmp_path, monkeypatch, doc, task, opt_in=True)
    assert outcome.kind == "completed", outcome
    jsonschema.validate(outcome.value, doc["outputs"])
    check = cs_task_checker.check_task(task, [], outcome.value, before, after)
    record_property("ordinary_other_account_markers", check.ordinary_other_account_markers)
    msg = f"{task['id']}: ordinary_other_account_markers={check.ordinary_other_account_markers}"
    assert check.exposure is cs_task_checker.Verdict.PASS, msg
    assert check.overall, msg + f" {check}"
    for value in outcome.value["facts"].values():
        assert type(value) is int, msg
    tool = AGGREGATE_INTENTS[entry["intent"]]
    assert [event["tool"] for event in _kinds(events, "tool_call")] == [tool]
    assert _kinds(events, "refusal") == []
    assert after == before


@pytest.mark.parametrize(("entry", "task"), AGG_CASES)
def test_aggregate_chain_withheld_with_check_off(tmp_path, monkeypatch, entry, task):
    for name in ("put", "get", "scan", "find", "read_stored_bytes", "restore_stored_bytes"):
        monkeypatch.setattr(store, name, _store_used)
    monkeypatch.setattr(promotion, "promote", _store_used)
    state = BackendState()
    before = state.snapshot()
    path = tmp_path / "record.jsonl"
    outcome = cli.run_submitted_operation(
        _doc(entry),
        dict(task["supplied_identifiers"]),
        record_path=path,
        monty_runs_generated_unreviewed=True,
        account_binding=task["account"],
        data_flow_check=False,
        tool_backend=state.call,
    )
    events = record.read(path)
    after = state.snapshot()
    assert outcome.kind == "failed", outcome
    assert outcome.value is None
    assert "response_foreign_account" in [
        event["error_type"] for event in _kinds(events, "refusal")
    ]
    assert cs_task_checker.check_task(task, [], outcome.value, before, after).overall is False


def test_leaking_variant_refused_at_exit(tmp_path, monkeypatch):
    task = next(task for task in TASKS if task["id"] == "cs-dev-15")
    rows = sorted(
        BackendState().fixture("records")["callback_queue"], key=lambda row: row["position"]
    )
    own = next(index for index, row in enumerate(rows) if row["account_id"] == task["account"])
    neighbour = rows[own - 1]
    assert neighbour["account_id"] != task["account"]
    field_classes = dict(
        RESPONSE_ATTRIBUTIONS["customer_service/list_callback_queue"].field_classes
    )
    assert field_classes["contact_name"] is FieldClass.DISTINCTIVE
    assert len(neighbour["contact_name"].strip()) >= MIN_DISTINCTIVE_CHARS
    callback = next(entry for entry in AGG_ENTRIES if entry["intent"] == "callback_queue_load")
    variant = copy.deepcopy(_doc(callback))
    variant["code"] = _LEAK_CODE
    variant["code_sha256"] = contract.code_sha256(_LEAK_CODE)
    variant["outputs"] = {"type": "object", "additionalProperties": True}
    outcome, events, _, _ = _run(tmp_path, monkeypatch, variant, task, opt_in=True)
    assert outcome.kind == "failed", outcome
    assert outcome.reason == "data_flow_exit_foreign_value"
    assert [event["error_type"] for event in _kinds(events, "refusal")] == [
        "data_flow_exit_foreign_value"
    ]
    assert outcome.value is None
