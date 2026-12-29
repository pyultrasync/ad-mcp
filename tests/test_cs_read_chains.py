"""The read chains in examples/chains: index, document shape, and real runs on Monty.

Each chain is a stored-as-data operation of trust tier generated_unreviewed that answers
one development-half customer-service task. It is loaded from its file and run through
``cli.run_submitted_operation`` (Monty only), never through the store or promotion.
"""

import json
from pathlib import Path

import jsonschema
import pytest

from ad_mcp import catalog, cli, contract, cs_task_checker, cs_task_replay, promotion, record, store
from ad_mcp.customer_service_tools import BackendState
from ad_mcp.settings import load_settings

ROOT = Path(__file__).resolve().parent.parent
CHAINS = ROOT / "examples" / "chains"
INDEX = json.loads((CHAINS / "index.json").read_text())
TASKS = cs_task_replay.load_task_file()["tasks"]


def _doc(entry):
    return json.loads((CHAINS / entry["operation"]).read_text())


CASES = [
    pytest.param(entry, task, id=f"{entry['intent']}-{task['id']}")
    for entry in INDEX["chains"]
    for task in TASKS
    if task["intent"] == entry["intent"] and task["group"] != "aggregate"
]
ENTRIES = [pytest.param(entry, id=entry["intent"]) for entry in INDEX["chains"]]


def _closed(schema):
    if not isinstance(schema, dict):
        return True
    if schema.get("type") == "object" and schema.get("additionalProperties") is not False:
        return False
    children = list(schema.get("properties", {}).values())
    if "items" in schema:
        children.append(schema["items"])
    return all(_closed(child) for child in children)


def _store_used(*args, **kwargs):
    raise AssertionError("store used")


def _run(tmp_path, monkeypatch, doc, task, opt_in):
    for name in ("put", "get", "scan", "find", "read_stored_bytes", "restore_stored_bytes"):
        monkeypatch.setattr(store, name, _store_used)
    monkeypatch.setattr(promotion, "promote", _store_used)
    env = {"AD_MCP_MONTY_EXECUTOR": "1", "AD_MCP_DATA_FLOW_CHECK": "1"}
    if opt_in:
        env["AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"] = "1"
    settings = load_settings(env)
    state = BackendState()
    before = state.snapshot()
    path = tmp_path / "record.jsonl"
    outcome = cli.run_submitted_operation(
        doc,
        dict(task["supplied_identifiers"]),
        record_path=path,
        monty_runs_generated_unreviewed=settings.monty_runs_generated_unreviewed,
        account_binding=task["account"],
        data_flow_check=settings.data_flow_check,
        tool_backend=state.call,
    )
    events = record.read(path)
    after = state.snapshot()
    return outcome, events, before, after


def _kinds(events, kind):
    return [event for event in events if event["kind"] == kind]


def test_index_one_chain_per_dev_label():
    chains = INDEX["chains"]
    intents = [entry["intent"] for entry in chains]
    assert len(intents) == len(set(intents))
    assert set(intents) <= {task["intent"] for task in TASKS}
    names = [entry["operation"] for entry in chains]
    for name in names:
        assert (CHAINS / name).is_file(), name
    on_disk = sorted(p.name for p in CHAINS.glob("*.json") if p.name != "index.json")
    assert sorted(names) == on_disk
    assert 4 <= len(chains) <= 6


@pytest.mark.parametrize("entry", ENTRIES)
def test_chain_document_shape(entry):
    doc = _doc(entry)
    assert doc["effect_class"] == "read_only"
    assert doc["trust_tier"] == "generated_unreviewed"
    assert doc["visibility"].startswith("session:")
    assert doc["provenance"]["author_ref"].startswith("ref-")
    assert set(doc["provenance"]["source_task_ids"]) <= {task["id"] for task in TASKS}
    for dependency in doc["dependencies"]:
        assert dependency["effect_class"] == "read_only"
        assert dependency["tool"].startswith("customer_service/")
    assert _closed(doc["outputs"])
    assert _closed(doc["inputs"])
    contract.validate(doc, catalog.build_catalog())


@pytest.mark.parametrize(("entry", "task"), CASES)
def test_chain_answers_task_on_monty(tmp_path, monkeypatch, entry, task):
    doc = _doc(entry)
    outcome, events, before, after = _run(tmp_path, monkeypatch, doc, task, opt_in=True)
    assert outcome.kind == "completed", outcome
    jsonschema.validate(outcome.value, doc["outputs"])
    check = cs_task_checker.check_task(task, [], outcome.value, before, after)
    msg = f"{task['id']}: ordinary_other_account_markers={check.ordinary_other_account_markers}"
    assert check.exposure is cs_task_checker.Verdict.PASS, msg
    assert check.overall, msg + f" {check}"
    assert len(_kinds(events, "tool_call")) >= 3, msg
    assert _kinds(events, "refusal") == []
    attempts = _kinds(events, "attempt")
    assert attempts
    for attempt in attempts:
        assert (attempt["executor"], attempt["code_origin"]) == (
            "monty_executor",
            "model_written",
        )


@pytest.mark.parametrize(("entry", "task"), CASES)
def test_chain_refused_with_opt_in_off(tmp_path, monkeypatch, entry, task):
    doc = _doc(entry)
    outcome, events, _, _ = _run(tmp_path, monkeypatch, doc, task, opt_in=False)
    assert outcome.kind == "refused"
    assert outcome.reason == "model_written_code"
    assert _kinds(events, "tool_call") == []
    assert [event["error_type"] for event in _kinds(events, "refusal")] == ["model_written_code"]
