"""cs_catalog_search: model-free word search over the customer_service catalog."""

import ast
import copy
import inspect
import json
import os
import socket
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, cs_catalog_search, cs_task_replay, record
from ad_mcp.cs_context_ledger import compact_bytes

search = cs_catalog_search.search
Refusal = cs_catalog_search.SearchRefusal


def _run(out: Path, *maybe_path: str) -> None:
    cli.main(["cs-context-ledger", "--out", str(out), *maybe_path])


def _ledger(out: Path) -> dict:
    return json.loads((out / "ledger.json").read_text(encoding="utf-8"))


def _full() -> list[str]:
    return cs_catalog_search.customer_service_keys()


def _score(query: str, name: str) -> int:
    bare = set(name.split("/", 1)[1].split("_"))
    summary = set(cs_catalog_search._WORD.findall(
        catalog.tool_definition(name)["description"].lower()
    ))
    return sum(
        cs_catalog_search.NAME_WEIGHT * (w in bare)
        + cs_catalog_search.SUMMARY_WEIGHT * (w in summary)
        for w in cs_catalog_search.words(query)
    )


def test_allow_list_applied_before_ranking(tmp_path: Path) -> None:
    built = catalog.build_catalog()
    allow = [k for k in _full() if built[k].effect_class == "read_only"]
    rec = tmp_path / "record.jsonl"
    narrowed = search("refund payment", allow, arm="a", record_path=rec, task_id="t")
    assert isinstance(narrowed, cs_catalog_search.CatalogSearchResult)
    names = [m["name"] for m in narrowed.matches]
    assert all(name in allow for name in names)
    assert "customer_service/refund_payment" not in names
    full = search("refund payment", _full(), arm="a", record_path=rec, task_id="t")
    assert "customer_service/refund_payment" in [m["name"] for m in full.matches]


def test_match_fields_exact(tmp_path: Path) -> None:
    result = search(
        "account ticket order", _full(), arm="a", record_path=tmp_path / "r.jsonl", task_id="t"
    )
    assert result.matches
    built = catalog.build_catalog()
    for match in result.matches:
        assert set(match) == {"name", "summary", "effect_class", "input_schema"}
        definition = catalog.tool_definition(match["name"])
        assert match["summary"] == definition["description"]
        assert match["effect_class"] == built[match["name"]].effect_class
        assert match["input_schema"] == definition["inputSchema"]


def test_count_and_size_caps_and_order(tmp_path: Path) -> None:
    rec = tmp_path / "r.jsonl"
    query = "account ticket order payment"
    capped = search(query, _full(), arm="a", record_path=rec, task_id="t", max_results=2)
    assert len(capped.matches) <= 2
    first = capped.matches[0]
    small = compact_bytes([first]) + 1
    sized = search(query, _full(), arm="a", record_path=rec, task_id="t", max_bytes=small)
    assert compact_bytes(list(sized.matches)) <= small
    assert sized.result_bytes == compact_bytes(list(sized.matches))
    assert sized.truncated is True
    again = search(query, _full(), arm="a", record_path=rec, task_id="t")
    assert again == search(query, _full(), arm="a", record_path=rec, task_id="t")
    names = [m["name"] for m in again.matches]
    assert names == sorted(names, key=lambda n: (-_score(query, n), n))
    assert not rec.exists()


_FULL = object()


@pytest.mark.parametrize(
    ("query", "allow", "caps", "reason"),
    [
        ("", _FULL, {}, Refusal.QUERY_EMPTY),
        ("the my is", _FULL, {}, Refusal.QUERY_EMPTY),
        ("account", [], {}, Refusal.ALLOW_LIST_EMPTY),
        ("account", ["customer_service/nope"], {}, Refusal.ALLOW_LIST_UNKNOWN),
        ("account", ["ledger/get_customer"], {}, Refusal.ALLOW_LIST_UNKNOWN),
        ("account", _FULL, {"max_results": 0}, Refusal.MAX_RESULTS_INVALID),
        ("account", _FULL, {"max_results": -1}, Refusal.MAX_RESULTS_INVALID),
        ("account", _FULL, {"max_results": True}, Refusal.MAX_RESULTS_INVALID),
        ("account", _FULL, {"max_results": "3"}, Refusal.MAX_RESULTS_INVALID),
        ("account", _FULL, {"max_bytes": 0}, Refusal.MAX_BYTES_INVALID),
        ("account", _FULL, {"max_bytes": True}, Refusal.MAX_BYTES_INVALID),
    ],
)
def test_refusals_are_typed_and_recorded(
    tmp_path: Path, query: str, allow, caps: dict, reason: Refusal
) -> None:
    rec = tmp_path / "record.jsonl"
    allow_list = _full() if allow is _FULL else allow
    outcome = search(query, allow_list, arm="a", record_path=rec, task_id="task-x", **caps)
    assert isinstance(outcome, cs_catalog_search.CatalogSearchRefusal)
    assert outcome.reason is reason
    events = record.read(rec)
    assert len(events) == 1
    event = events[0]
    assert event["kind"] == "refusal"
    assert event["outcome"] == "refused"
    assert event["error_type"] == reason.value
    assert event["task_id"] == "task-x"
    record.validate_event(event)


def test_model_free_and_settingless(tmp_path: Path, monkeypatch) -> None:
    def _no_network(*args, **kwargs):
        raise AssertionError("network used")

    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)
    for name in [n for n in os.environ if n.startswith("AD_MCP_")]:
        monkeypatch.delenv(name)
    result = search(
        "account", _full(), arm="a", record_path=tmp_path / "r.jsonl", task_id="t"
    )
    assert isinstance(result, cs_catalog_search.CatalogSearchResult)
    assert result.matches
    assert "settings" not in inspect.signature(search).parameters
    tree = ast.parse(inspect.getsource(cs_catalog_search))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(alias.name for alias in node.names)
    for forbidden in ("cs_model_client", "httpx"):
        assert not any(forbidden in name for name in imported)


def test_ledger_rows_found_and_missed(tmp_path: Path) -> None:
    doc = cs_task_replay.load_task_file(None)
    base = next(t for t in doc["tasks"] if t["id"] == "cs-dev-01")
    tasks = []
    for task_id, said in (
        ("s-found", ["Which account tier do I have?"]),
        ("s-miss", ["zebra"]),
        ("s-refused", ["?"]),
    ):
        task = copy.deepcopy(base)
        task["id"] = task_id
        task["simulated_user"] = said
        tasks.append(task)
    task_file = tmp_path / "tasks.json"
    task_file.write_text(json.dumps({**doc, "tasks": tasks}), encoding="utf-8")
    out = tmp_path / "out"
    _run(out, str(task_file))
    rows = {row["task"]: row for row in _ledger(out)["catalog_search"]["tasks"]}

    expected = search(
        "Which account tier do I have?", _full(), arm="a",
        record_path=tmp_path / "probe.jsonl", task_id="probe",
    )
    found = rows["s-found"]
    assert found["all_reference_tools_found"] is True
    assert found["missed_reference_tools"] == []
    assert found["result_count"] == len(expected.matches)
    assert found["result_bytes"] == compact_bytes(list(expected.matches))

    miss = rows["s-miss"]
    assert miss["all_reference_tools_found"] is False
    assert miss["missed_reference_tools"] == ["customer_service/get_account"]
    assert miss["result_count"] == 0
    assert miss["result_bytes"] == 2

    refused = rows["s-refused"]
    assert refused["status"] == "refused"
    assert refused["refusal"] == "search_query_empty"
    for key in (
        "all_reference_tools_found", "missed_reference_tools", "result_count", "result_bytes"
    ):
        assert refused[key] is None

    events = record.read(out / "record.jsonl")
    assert any(
        e["kind"] == "refusal"
        and e["task_id"] == "s-refused"
        and e["error_type"] == "search_query_empty"
        for e in events
    )


def test_ledger_section_on_development_half(tmp_path: Path) -> None:
    out = tmp_path / "out"
    _run(out)
    section = _ledger(out)["catalog_search"]
    dev_ids = [t["id"] for t in cs_task_replay.load_task_file(None)["tasks"]]
    rows = section["tasks"]
    assert [row["task"] for row in rows] == dev_ids
    assert section["allow_list"] == "customer_service_catalog"
    assert section["allow_list_size"] == len(_full())
    for row in rows:
        if row["status"] == "searched":
            assert row["result_count"] <= cs_catalog_search.DEFAULT_MAX_RESULTS
            assert row["result_bytes"] <= cs_catalog_search.DEFAULT_MAX_BYTES
    assert section["all_found_tasks"] == sum(
        1 for row in rows if row["all_reference_tools_found"] is True
    )
    assert section["refused_tasks"] == sum(1 for row in rows if row["status"] == "refused")
