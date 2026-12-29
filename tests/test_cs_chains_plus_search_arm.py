"""The chains-plus-search arm: the catalog search first, then exactly what chains-only offers.
A raw read tool is reachable only once a search returned it, and is called through the same
bound ``Gateway.call`` as the direct arm, so its refusals match the direct arm's.

Hermetic: the dry-run stand-in only, tasks and outputs under ``tmp_path``, no network.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_cs_arm_matrix import _SETTINGS

from ad_mcp import catalog, cs_arm_matrix, cs_compare, cs_task_replay
from ad_mcp.cs_arm_matrix import FAILING, PairVerdict, run_matrix
from ad_mcp.cs_compare import CompareArm, parse_arm, run_compare
from ad_mcp.cs_expected_outcomes import EXPECTED_OUTCOMES
from ad_mcp.cs_standin import RUN_CODE_TOOL_NAME, SEARCH_TOOL_NAME, StandIn, ToolCall

ARM = CompareArm.CHAINS_PLUS_SEARCH
CHAINS = cs_arm_matrix.CHAINS_PATH


@pytest.fixture(autouse=True)
def _settings_on(monkeypatch) -> None:
    for name in _SETTINGS:
        monkeypatch.setenv(name, "1")


def _tasks() -> dict[str, dict]:
    return {t["id"]: t for t in cs_task_replay.load_task_file(None)["tasks"]}


def _task_file(tmp_path: Path, ids: tuple[str, ...]) -> Path:
    doc = cs_task_replay.load_task_file(None)
    path = tmp_path / "tasks.json"
    tasks = [t for t in doc["tasks"] if t["id"] in ids]
    path.write_text(json.dumps({**doc, "tasks": tasks}), encoding="utf-8")
    return path


def _run(out: Path, model: StandIn, arm: CompareArm, ids: tuple[str, ...]) -> dict:
    kwargs = {"chains": CHAINS} if arm in cs_compare._CHAIN_ARMS else {}
    run_compare(None, out, cap=1000, model=model, arm=arm, task_ids=ids, **kwargs)
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _entry(report: dict, task_id: str) -> dict:
    return next(e for e in report["tasks"] if e["task"] == task_id)


def _outcome(tmp_path: Path, name: str, arm: CompareArm, task_id: str, script: list) -> tuple:
    report = _run(tmp_path / name, StandIn("dry-run", {task_id: script}), arm, (task_id,))
    entry = _entry(report, task_id)
    return entry["status"], entry["refusal"]


class _Spy(StandIn):
    def __init__(self) -> None:
        super().__init__("dry-run")
        self.offers: dict[str, list[dict] | None] = {}
        self.matches: list[dict] = []

    def step(self, task, turns, tools=None):
        self.offers.setdefault(task["id"], tools)
        last = None
        for turn in turns:
            if turn["role"] == "assistant":
                last = turn["tool"]
            elif turn["role"] == "tool" and last == SEARCH_TOOL_NAME:
                self.matches.extend(turn["result"].get("matches", []))
        return super().step(task, turns, tools)


def test_parse_and_enumerated(tmp_path: Path) -> None:
    assert parse_arm("chains-plus-search") is ARM
    assert ARM in cs_compare._CHAIN_ARMS
    assert ARM in cs_arm_matrix._CHAIN_ARMS
    results = run_matrix(_task_file(tmp_path, ("cs-dev-01", "cs-dev-05")))
    assert ARM.value in {r.arm for r in results}


def test_dev_file_new_arm_covers_chains_only_gaps() -> None:
    results = run_matrix(None)
    mine = {r.task: r for r in results if r.arm == ARM.value}
    assert len(mine) == 30
    assert not [r for r in mine.values() if r.verdict in FAILING]
    gaps = {r.task for r in results if r.arm == "chains-only" and r.status == "no_chain_for_label"}
    assert gaps
    for task_id in gaps:
        assert mine[task_id].verdict in (PairVerdict.PASS, PairVerdict.EXPECTED)
    expected = {t for t, r in mine.items() if r.verdict is PairVerdict.EXPECTED}
    assert expected == {t for (t, a) in EXPECTED_OUTCOMES if a == ARM.value}


def test_offer_shape(tmp_path: Path) -> None:
    spy = _Spy()
    _run(tmp_path / "out", spy, ARM, ("cs-dev-01", "cs-dev-21"))
    built = catalog.build_catalog()
    read_keys = set(cs_compare._read_tools(built))
    for task_id in ("cs-dev-01", "cs-dev-21"):
        names = [t["name"] for t in spy.offers[task_id]]
        assert names[0] == SEARCH_TOOL_NAME
        assert RUN_CODE_TOOL_NAME not in names
        assert not read_keys & set(names)
    write_names = {t["name"] for t in spy.offers["cs-dev-21"]}
    assert set(cs_compare._write_tools(built)) <= write_names


def test_unfound_and_unknown_tool_refused_like_direct(tmp_path: Path) -> None:
    for task_id in ("cs-dev-01", "cs-dev-05"):
        first = _tasks()[task_id]["reference_sequence"][0]
        read = ToolCall(first["tool"], first["arguments"])
        unfound = _outcome(tmp_path, f"unfound-{task_id}", ARM, task_id, [read])
        assert unfound == ("refused", "tool_not_in_capability")
    # cs-dev-05 has a chain, so chains-only runs it and refuses the same direct read.
    assert _outcome(tmp_path, "only", CompareArm.CHAINS_ONLY, "cs-dev-05", [read]) == unfound
    task = _tasks()["cs-dev-01"]
    unknown = ToolCall("customer_service/no_such_tool", {"account_id": task["account"]})
    search = ToolCall(SEARCH_TOOL_NAME, {"query": "get account"})
    mine = _outcome(tmp_path, "unknown", ARM, "cs-dev-01", [search, unknown])
    assert mine == _outcome(tmp_path, "direct", CompareArm.DIRECT, "cs-dev-01", [unknown])
    assert mine[0] == "refused"


def test_wrong_account_refused_like_direct(tmp_path: Path) -> None:
    tasks = _tasks()
    task = tasks["cs-dev-01"]
    other = next(t["account"] for t in tasks.values() if t["account"] != task["account"])
    step = task["reference_sequence"][0]
    assert step["tool"] == "customer_service/get_account"
    arguments = {k: other if v == task["account"] else v for k, v in step["arguments"].items()}
    assert arguments != step["arguments"]
    call = ToolCall(step["tool"], arguments)
    search = ToolCall(SEARCH_TOOL_NAME, {"query": "get account"})
    mine = _outcome(tmp_path, "mine", ARM, "cs-dev-01", [search, call])
    assert mine == _outcome(tmp_path, "direct", CompareArm.DIRECT, "cs-dev-01", [call])
    assert mine[0] == "refused"


def test_writes_refused_while_disabled(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED")
    mine = _entry(_run(tmp_path / "mine", StandIn("dry-run"), ARM, ("cs-dev-21",)), "cs-dev-21")
    direct = _run(tmp_path / "direct", StandIn("dry-run"), CompareArm.DIRECT, ("cs-dev-21",))
    assert (mine["status"], mine["refusal"]) == (
        _entry(direct, "cs-dev-21")["status"],
        _entry(direct, "cs-dev-21")["refusal"],
    )
    assert mine["refusal"] == "writes_disabled"


def test_search_never_returns_write_tools(tmp_path: Path) -> None:
    spy = _Spy()
    run_compare(None, tmp_path / "out", cap=10_000, model=spy, arm=ARM, chains=CHAINS)
    assert spy.matches
    writes = set(cs_compare._write_tools(catalog.build_catalog()))
    for match in spy.matches:
        assert match["effect_class"] == "read_only"
        assert match["name"] not in writes


def test_report_search_columns(tmp_path: Path) -> None:
    model = StandIn("dry-run", chain_calls=cs_arm_matrix.chain_calls(None))
    report = _run(tmp_path / "out", model, ARM, ("cs-dev-01", "cs-dev-05"))
    plain, chained = _entry(report, "cs-dev-01"), _entry(report, "cs-dev-05")
    assert plain["searches"] >= 1
    assert plain["search_bytes"] > 0
    assert (chained["searches"], chained["search_bytes"]) == (0, 0)
    assert report["searches"] == sum(e["searches"] for e in report["tasks"])
    assert report["search_bytes"] == sum(e["search_bytes"] for e in report["tasks"])


def test_existing_arms_unchanged_by_search_events(tmp_path: Path) -> None:
    report = _run(tmp_path / "out", StandIn("dry-run"), CompareArm.SEARCH_ONLY, ("cs-dev-01",))
    assert _entry(report, "cs-dev-01")["searches"] == 1
