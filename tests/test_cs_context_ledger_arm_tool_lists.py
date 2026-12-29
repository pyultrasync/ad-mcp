"""The ledger's ``arm_tool_lists`` and ``catalog_projection`` sections: hermetic, model-free."""

import json
from pathlib import Path

import pytest

from ad_mcp import (
    catalog,
    cli,
    cs_compare,
    cs_context_ledger,
    cs_model_client,
    cs_standin,
    cs_task_replay,
)
from ad_mcp.cs_chain_arm import load_chain_index
from ad_mcp.cs_compare import CompareArm
from ad_mcp.cs_context_ledger import (
    CATALOG_SIZE_GRID,
    CODE_ARM_LIST_CALLS,
    PROJECTION_METHOD,
    compact_bytes,
    write_ledger,
)
from ad_mcp.cs_standin import StandIn
from ad_mcp.settings import load_settings

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "examples" / "chains" / "index.json"


def _ledger(out: Path) -> dict:
    return json.loads((out / "ledger.json").read_text(encoding="utf-8"))


@pytest.fixture
def ledger(tmp_path: Path) -> dict:
    out = tmp_path / "out"
    cli.main(["cs-context-ledger", "--out", str(out)])
    return _ledger(out)


@pytest.fixture
def chain_ledger(tmp_path: Path) -> dict:
    out = tmp_path / "chains-out"
    write_ledger(None, out, chains=INDEX, settings=load_settings({}))
    return _ledger(out)


def test_default_command_has_sections(ledger: dict) -> None:
    assert "arm_tool_lists" in ledger
    assert "catalog_projection" in ledger


def test_read_tool_figure_is_arm_offered_list(ledger: dict) -> None:
    arms = ledger["arm_tool_lists"]["arms"]
    offered = compact_bytes(cs_model_client._offered_tools(False))
    assert arms["direct"]["tool_list_bytes"] == offered
    assert arms["direct"]["tool_list_bytes"] != compact_bytes(cs_context_ledger.offered_tools())
    assert arms["direct"]["tool_count"] == 16
    assert arms["code"] == arms["direct"]


def test_rows_every_task_every_arm(ledger: dict) -> None:
    rows = ledger["arm_tool_lists"]["tasks"]
    tasks = ledger["tasks"]
    assert [row["task"] for row in rows] == [task["task"] for task in tasks]
    for row, task in zip(rows, tasks):
        assert set(row["arms"]) == {"direct", "code"}
        assert row["status"] == task["status"]
        for value in row["arms"].values():
            if row["status"] == "skipped":
                assert value == {
                    "tool_list_bytes": None,
                    "list_calls": None,
                    "list_bytes_total": None,
                }
            else:
                assert value["list_bytes_total"] == value["tool_list_bytes"] * value["list_calls"]
        if row["status"] != "skipped":
            assert row["arms"]["code"]["list_calls"] == CODE_ARM_LIST_CALLS


def test_direct_list_calls_equal_standin_invocations(ledger: dict, tmp_path: Path) -> None:
    out2 = tmp_path / "compare"
    cs_compare.run_compare(None, out2, cap=1000, model=StandIn("dry-run"))
    report = json.loads((out2 / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))
    rows = {row["task"]: row for row in ledger["arm_tool_lists"]["tasks"]}
    read_entries = [e for e in report["tasks"] if e["kind"] == "read"]
    assert read_entries
    for entry in read_entries:
        assert entry["invocations"] == rows[entry["task"]]["arms"]["direct"]["list_calls"]


def test_projection_grid_per_arm(ledger: dict) -> None:
    projection = ledger["catalog_projection"]
    assert projection["grid"] == list(CATALOG_SIZE_GRID)
    assert projection["method"] == PROJECTION_METHOD
    arms = ledger["arm_tool_lists"]["arms"]
    assert set(projection["arms"]) == set(arms)
    for arm, entries in projection["arms"].items():
        assert [e["catalog_size"] for e in entries] == list(CATALOG_SIZE_GRID)
        size = arms[arm]["tool_list_bytes"]
        assert entries[0]["catalog_size"] == 16
        assert entries[0]["tool_list_bytes"] == size
        for e in entries:
            assert e["tool_list_bytes"] == -((-size * e["catalog_size"]) // 16)


def test_chain_arm_lists_from_chain_arm_tools(chain_ledger: dict) -> None:
    index = load_chain_index(INDEX)
    read_keys = cs_compare._read_tools(catalog.build_catalog())
    chain_arm = chain_ledger["chain_arm"]
    arms = chain_arm["tool_lists"]["arms"]
    assert arms["chains-beside"]["tool_list_bytes"] == compact_bytes(
        cs_model_client.chain_arm_tools(read_keys, index)
    )
    assert arms["chains-only"]["tool_list_bytes"] == compact_bytes(
        cs_model_client.chain_arm_tools({}, index)
    )
    tasks = {task["id"]: task for task in cs_task_replay.load_task_file(None)["tasks"]}
    for row in chain_arm["tool_lists"]["tasks"]:
        if row["status"] == "skipped":
            continue
        expected = 1 if tasks[row["task"]]["intent"] in index else 0
        assert row["arms"]["chains-only"]["list_calls"] == expected
    projection = chain_arm["catalog_projection"]
    assert projection["grid"] == list(CATALOG_SIZE_GRID)
    for entries in projection["arms"].values():
        assert [e["catalog_size"] for e in entries] == list(CATALOG_SIZE_GRID)
    only = {e["tool_list_bytes"] for e in projection["arms"]["chains-only"]}
    assert only == {arms["chains-only"]["tool_list_bytes"]}
    covered = set(chain_ledger["arm_tool_lists"]["arms"]) | set(arms)
    # search-only's ledger figures belong to plan search-arm-report-search-metrics
    # chains-plus-search's ledger figures are not part of plan chains-plus-search-arm
    assert covered == {a.value for a in CompareArm} - {
        CompareArm.SEARCH_ONLY.value,
        CompareArm.CHAINS_PLUS_SEARCH.value,
    }


def test_no_model_called(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args, **_kwargs):
        raise AssertionError("no model call is allowed")

    monkeypatch.setattr(cs_model_client, "_run_transport", refuse)
    for name in ("step", "write_code", "answer"):
        monkeypatch.setattr(cs_standin.StandIn, name, refuse)
    plain, chained = tmp_path / "plain", tmp_path / "chained"
    write_ledger(None, plain)
    write_ledger(None, chained, chains=INDEX, settings=load_settings({}))
    assert (plain / "ledger.json").exists()
    assert (chained / "ledger.json").exists()
