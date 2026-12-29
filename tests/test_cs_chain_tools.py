"""Chains offered as agent tools: spec mapping, typed refusals, one bound Monty execution
with the data-flow check on for that execution only, and record-derived in-chain counts.

Hermetic and model-free: the chains and tasks are the invented ones shipped in the
repository, run on the in-process synthetic backend.
"""

import json
import os
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, cs_context_ledger, cs_task_replay, gateway, record
from ad_mcp.cs_chain_arm import load_chain_index
from ad_mcp.cs_chain_tools import (
    ChainToolError,
    ChainToolRefusal,
    build_chain_tools,
    dispatch_chain_call,
)
from ad_mcp.customer_service_tools import BackendState

ROOT = Path(__file__).resolve().parents[1]
INDEX_PATH = ROOT / "examples" / "chains" / "index.json"
TASKS = cs_task_replay.load_task_file()["tasks"]
CALLBACK_CHAIN = "queues.count_callback_queue_load"
CALLBACK_TOOL = "customer_service/list_callback_queue"


def _task(task_id):
    return next(task for task in TASKS if task["id"] == task_id)


def _kinds(events, kind):
    return [event for event in events if event["kind"] == kind]


def _dispatch(chains, task, record_path, **kwargs):
    chain = chains[task["intent"]]
    return dispatch_chain_call(
        chains,
        chain["name"],
        dict(task["supplied_identifiers"]),
        account=task["account"],
        record_path=record_path,
        tool_backend=BackendState().call,
        **kwargs,
    )


def test_tools_match_chain_documents():
    chains = load_chain_index(INDEX_PATH)
    tools = build_chain_tools(chains)
    assert len(tools) == 5
    assert [spec["name"] for spec in tools] == sorted(spec["name"] for spec in tools)
    by_name = {doc["name"]: doc for doc in chains.values()}
    for spec in tools:
        assert set(spec) == {"name", "description", "inputSchema"}
        doc = by_name[spec["name"]]
        assert spec["name"] == doc["name"]
        assert spec["description"] == doc["summary"]
        assert spec["inputSchema"] == doc["inputs"]


def _missing_summary(doc):
    del doc["summary"]
    return {"a": doc}


def _inputs_not_dict(doc):
    doc["inputs"] = ["not", "a", "schema"]
    return {"a": doc}


def _duplicate_name(doc):
    return {"a": doc, "b": dict(doc)}


@pytest.mark.parametrize(
    "corrupt",
    [_missing_summary, _inputs_not_dict, _duplicate_name],
    ids=["missing_summary", "inputs_not_dict", "duplicate_name"],
)
def test_invalid_document_refused(tmp_path, corrupt):
    base = load_chain_index(INDEX_PATH)["callback_queue_load"]
    chains = corrupt(json.loads(json.dumps(base)))
    with pytest.raises(ChainToolError) as exc:
        build_chain_tools(chains)
    assert exc.value.reason is ChainToolRefusal.CHAIN_DOCUMENT_INVALID

    entries = []
    for intent, doc in chains.items():
        name = f"{intent}.json"
        (tmp_path / name).write_text(json.dumps(doc), encoding="utf-8")
        entries.append({"intent": intent, "operation": name})
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"index_version": 1, "chains": entries}), encoding="utf-8")
    with pytest.raises(cs_context_ledger.LedgerError) as exc:
        load_chain_index(index)
    assert exc.value.reason is cs_context_ledger.LedgerRefusal.CHAIN_INDEX_INVALID


def test_unknown_tool_refused_before_run(tmp_path, monkeypatch):
    def _ran(*args, **kwargs):
        raise AssertionError("ran")

    monkeypatch.setattr(cli, "run_submitted_operation", _ran)
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(ChainToolError) as exc:
        dispatch_chain_call(
            load_chain_index(INDEX_PATH),
            "no.such_chain",
            {},
            account="cs-acct-05",
            record_path=record_path,
        )
    assert exc.value.reason is ChainToolRefusal.UNKNOWN_CHAIN_TOOL
    assert not record_path.exists()


def test_one_monty_execution_bound_with_check(tmp_path, monkeypatch):
    monkeypatch.delenv("AD_MCP_DATA_FLOW_CHECK", raising=False)
    monkeypatch.delenv("AD_MCP_MONTY_EXECUTOR", raising=False)
    original = cli.run_submitted_operation
    calls = []

    def _spy(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(cli, "run_submitted_operation", _spy)
    task = _task("cs-dev-15")
    chains = load_chain_index(INDEX_PATH)
    assert chains[task["intent"]]["name"] == CALLBACK_CHAIN
    record_path = tmp_path / "record.jsonl"
    call = _dispatch(chains, task, record_path, monty_runs_generated_unreviewed=True)
    assert len(calls) == 1
    assert calls[0]["account_binding"] == task["account"]
    assert calls[0]["data_flow_check"] is True
    attempts = _kinds(record.read(record_path), "attempt")
    assert len(attempts) == 1
    assert attempts[0]["executor"] == "monty_executor"
    assert call.kind == "completed", call


def test_chain_admits_result_direct_call_withholds(tmp_path):
    task = _task("cs-dev-15")
    chains = load_chain_index(INDEX_PATH)
    record_path = tmp_path / "record.jsonl"
    call = _dispatch(chains, task, record_path, monty_runs_generated_unreviewed=True)
    assert call.kind == "completed", call
    events = record.read(record_path)
    assert [event["tool"] for event in _kinds(events, "tool_call")] == [CALLBACK_TOOL]
    assert _kinds(events, "refusal") == []

    other_record = tmp_path / "other.jsonl"
    gw = gateway.Gateway(
        catalog.build_catalog(),
        other_record,
        "s",
        "t",
        "local",
        tool_backend=BackendState().call,
        account_binding=task["account"],
    )
    capability = gateway.capability_for(chains[task["intent"]], 30.0)
    with pytest.raises(gateway.ResponseWithheld) as exc:
        gw.call(capability, CALLBACK_TOOL, {"offset": 0})
    assert exc.value.args == (gateway.WITHHELD_REASON,)
    refusals = _kinds(record.read(other_record), "refusal")
    assert [event["error_type"] for event in refusals] == ["response_foreign_account"]


def test_in_chain_calls_counted_from_events(tmp_path):
    chains = load_chain_index(INDEX_PATH)
    record_path = tmp_path / "record.jsonl"
    tasks = [_task("cs-dev-15"), next(t for t in TASKS if t["intent"] == "ticket_order_payment")]
    for task in tasks:
        start = len(record.read(record_path))
        call = _dispatch(chains, task, record_path, monty_runs_generated_unreviewed=True)
        appended = record.read(record_path)[start:]
        assert call.kind == "completed", call
        assert isinstance(call.value, dict)
        assert call.in_chain_tool_calls == len(_kinds(appended, "tool_call"))
        assert call.in_chain_tool_calls > 0


def test_opt_in_off_refused(tmp_path):
    call = _dispatch(load_chain_index(INDEX_PATH), _task("cs-dev-15"), tmp_path / "r.jsonl")
    assert call.kind == "refused"
    assert call.reason == "model_written_code"
    assert call.in_chain_tool_calls == 0


def test_settings_and_env_untouched(tmp_path):
    before = dict(os.environ)
    _dispatch(
        load_chain_index(INDEX_PATH),
        _task("cs-dev-15"),
        tmp_path / "record.jsonl",
        monty_runs_generated_unreviewed=True,
    )
    assert dict(os.environ) == before
