"""Search metrics in the comparison report: one typed ``SearchEvent`` per ``search`` call, turned
into each entry's ``searches`` and ``search_bytes`` (and the report's totals) only by
``cs_catalog_search.search_columns``.

Hermetic: the dry-run stand-in, outputs under ``tmp_path`` only, no network.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from test_cs_arm_matrix import _SETTINGS

from ad_mcp import catalog, cs_catalog_search, cs_compare, cs_task_replay, record
from ad_mcp.cs_catalog_search import (
    CatalogSearchRefusal,
    SearchEvent,
    SearchRefusal,
    SearchStatus,
    customer_service_keys,
    search,
    search_columns,
)
from ad_mcp.cs_compare import CompareArm, run_compare
from ad_mcp.cs_context_ledger import RECORD_NAME, compact_bytes
from ad_mcp.cs_standin import StandIn

_TASK = "cs-dev-02"


@pytest.fixture(autouse=True)
def _settings_on(monkeypatch) -> None:
    for name in _SETTINGS:
        monkeypatch.setenv(name, "1")


def _task(task_id: str) -> dict:
    return next(t for t in cs_task_replay.load_task_file(None)["tasks"] if t["id"] == task_id)


def _report(out: Path) -> dict:
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def test_searched_call_emits_one_event(tmp_path) -> None:
    out = search(
        "account ticket",
        customer_service_keys(),
        arm="search-only",
        record_path=tmp_path / "r.jsonl",
        task_id="t1",
    )
    assert out.event == SearchEvent(
        "search-only",
        "t1",
        SearchStatus.SEARCHED,
        len(out.matches),
        compact_bytes(list(out.matches)),
        None,
    )
    assert out.event.result_bytes == out.result_bytes


def test_zero_result_event(tmp_path) -> None:
    out = search(
        "zebra",
        customer_service_keys(),
        arm="search-only",
        record_path=tmp_path / "r.jsonl",
        task_id="t1",
    )
    assert out.event.status is SearchStatus.SEARCHED
    assert out.event.result_count == 0
    assert out.event.result_bytes == 2 == compact_bytes([])


def test_refused_search_emits_event(tmp_path) -> None:
    rec = tmp_path / "r.jsonl"
    out = search("", customer_service_keys(), arm="search-only", record_path=rec, task_id="t1")
    assert isinstance(out, CatalogSearchRefusal)
    assert out.event == SearchEvent(
        "search-only", "t1", SearchStatus.REFUSED, 0, 0, SearchRefusal.QUERY_EMPTY
    )
    events = record.read(rec)
    assert len(events) == 1
    assert events[0]["kind"] == "refusal"


def test_search_columns_totals() -> None:
    events = [
        SearchEvent("x", "t1", SearchStatus.SEARCHED, 2, 100, None),
        SearchEvent("x", "t1", SearchStatus.REFUSED, 0, 0, SearchRefusal.QUERY_EMPTY),
        SearchEvent("x", "t2", SearchStatus.SEARCHED, 1, 40, None),
        SearchEvent("y", "t1", SearchStatus.SEARCHED, 1, 7, None),
    ]
    assert search_columns(events, arm="x", task_id="t1") == {"searches": 2, "search_bytes": 100}
    assert search_columns([], arm="x", task_id="t1") == {"searches": 0, "search_bytes": 0}


def test_report_columns_from_events(tmp_path) -> None:
    tasks = cs_task_replay.load_task_file()["tasks"][:2]
    entries = [cs_compare._entry(t, "not run") for t in tasks]
    out = tmp_path / "out"
    out.mkdir()
    first = tasks[0]["id"]
    events = [
        SearchEvent("direct", first, SearchStatus.SEARCHED, 1, 30, None),
        SearchEvent("direct", first, SearchStatus.REFUSED, 0, 0, SearchRefusal.QUERY_EMPTY),
        SearchEvent("code", first, SearchStatus.SEARCHED, 3, 500, None),
    ]
    cs_compare._write_report(
        out,
        CompareArm.DIRECT,
        StandIn("dry-run"),
        1,
        entries,
        time.monotonic(),
        search_events=events,
    )
    report = _report(out)
    rows = {row["task"]: row for row in report["tasks"]}
    assert rows[first]["searches"] == 2 and rows[first]["search_bytes"] == 30
    second = rows[tasks[1]["id"]]
    assert second["searches"] == 0 and second["search_bytes"] == 0
    assert report["searches"] == 2 and report["search_bytes"] == 30


def test_arms_without_searches_report_zero(tmp_path) -> None:
    out = tmp_path / "out"
    run_compare(None, out, cap=1000, model=StandIn("dry-run"))
    report = _report(out)
    assert report["searches"] == 0 and report["search_bytes"] == 0
    assert "invocations" in report
    events = record.read(out / RECORD_NAME)
    for entry in report["tasks"]:
        assert entry["searches"] == 0 and entry["search_bytes"] == 0
        assert entry["tool_calls"] == sum(
            1 for e in events if e["kind"] == "tool_call" and e["task_id"] == entry["task"]
        )
        for key in ("invocations", "input_tokens_total", "output_tokens"):
            assert key in entry


def test_search_only_arm_reports_its_searches(tmp_path) -> None:
    out = tmp_path / "out"
    run_compare(
        None,
        out,
        cap=1000,
        model=StandIn("dry-run"),
        arm=CompareArm.SEARCH_ONLY,
        task_ids=(_TASK,),
    )
    expected = cs_catalog_search.search(
        " ".join(_task(_TASK)["simulated_user"]),
        sorted(cs_compare._read_tools(catalog.build_catalog())),
        arm="search-only",
        record_path=tmp_path / "x.jsonl",
        task_id=_TASK,
    )
    report = _report(out)
    (entry,) = report["tasks"]
    assert entry["searches"] == 1
    assert entry["search_bytes"] == expected.event.result_bytes
    assert report["searches"] == entry["searches"]
    assert report["search_bytes"] == entry["search_bytes"]
    events = record.read(out / RECORD_NAME)
    assert entry["tool_calls"] == sum(
        1
        for e in events
        if e["kind"] == "tool_call" and e["session_id"] == cs_compare._code_session(_TASK)
    )
