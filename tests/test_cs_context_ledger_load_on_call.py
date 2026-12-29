"""The ledger's ``load_on_call_baseline`` section: hermetic, model-free."""

import hashlib
import itertools
import json
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, cs_compare, cs_model_client, cs_standin, cs_task_replay
from ad_mcp.cs_context_ledger import (
    CATALOG_SIZE_GRID,
    LOAD_ON_CALL_DERIVATION,
    LOAD_ON_CALL_LEAVES_OUT,
    LOAD_ON_CALL_METHOD,
    compact_bytes,
    write_ledger,
)
from ad_mcp.settings import load_settings

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "examples" / "chains" / "index.json"
VALUE_KEYS = ("tool_list_bytes", "minus_up_front_bytes", "minus_load_on_call_bytes")


def _ledger(out: Path) -> dict:
    return json.loads((out / "ledger.json").read_text(encoding="utf-8"))


def _digest(data: dict) -> str:
    text = json.dumps(data, sort_keys=True, indent=2) + "\n"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tasks() -> dict[str, dict]:
    return {task["id"]: task for task in cs_task_replay.load_task_file(None)["tasks"]}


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


def _measured(ledger: dict) -> list[dict]:
    return [row for row in ledger["load_on_call_baseline"]["tasks"] if row["status"] != "skipped"]


def test_default_command_has_section(ledger: dict) -> None:
    section = ledger["load_on_call_baseline"]
    assert section["method"] == LOAD_ON_CALL_METHOD
    assert section["derivation"] == LOAD_ON_CALL_DERIVATION
    assert section["leaves_out"] == LOAD_ON_CALL_LEAVES_OUT
    assert "loading mechanism itself" in section["leaves_out"]
    assert "distinct tools" in section["derivation"]


def test_baseline_is_distinct_called_tools(ledger: dict) -> None:
    tasks = _tasks()
    rows = _measured(ledger)
    assert rows
    for row in rows:
        called = sorted({step["tool"] for step in tasks[row["task"]]["reference_sequence"]})
        expected = compact_bytes(cs_model_client.chain_arm_tools(called, {}))
        assert row["load_on_call_bytes"] == expected
    by_task = {row["task"]: row for row in rows}
    sequence = [step["tool"] for step in tasks["cs-dev-11"]["reference_sequence"]]
    assert sequence.count("customer_service/list_order_history") > 1
    tools = {entry["name"]: entry for entry in cs_model_client.chain_arm_tools(sequence, {})}
    repeated = compact_bytes([tools[name] for name in sequence])
    assert by_task["cs-dev-11"]["load_on_call_bytes"] != repeated


def test_same_unit_as_up_front(ledger: dict) -> None:
    direct = ledger["arm_tool_lists"]["arms"]["direct"]["tool_list_bytes"]
    read_list = cs_model_client.chain_arm_tools(cs_compare._read_tools(catalog.build_catalog()), {})
    assert direct == compact_bytes(read_list)
    for row in _measured(ledger):
        assert row["up_front_bytes"] == direct


def test_load_on_call_constant_over_grid_up_front_grows(ledger: dict, tmp_path: Path) -> None:
    direct = [e["tool_list_bytes"] for e in ledger["catalog_projection"]["arms"]["direct"]]
    for row in _measured(ledger):
        grid = row["by_catalog_size"]
        assert [e["catalog_size"] for e in grid] == list(CATALOG_SIZE_GRID)
        assert all(e["load_on_call_bytes"] == row["load_on_call_bytes"] for e in grid)
        up = [e["up_front_bytes"] for e in grid]
        assert all(a < b for a, b in itertools.pairwise(up))
        assert up == direct
    out = tmp_path / "padded"
    write_ledger(None, out, catalog_size=64)
    padded = {r["task"]: r["load_on_call_bytes"] for r in _ledger(out)["load_on_call_baseline"]["tasks"]}
    assert all(padded[r["task"]] == r["load_on_call_bytes"] for r in _measured(ledger))


def test_comparisons(ledger: dict) -> None:
    projection = ledger["catalog_projection"]["arms"]
    for row in _measured(ledger):
        entries = [(row, None)] + [(e, i) for i, e in enumerate(row["by_catalog_size"])]
        for entry, index in entries:
            assert set(entry["arms"]) == set(projection)
            for arm, value in entry["arms"].items():
                lb = value["tool_list_bytes"]
                assert value["minus_up_front_bytes"] == lb - entry["up_front_bytes"]
                assert value["minus_load_on_call_bytes"] == lb - entry["load_on_call_bytes"]
                if index is not None:
                    assert lb == projection[arm][index]["tool_list_bytes"]


def test_skipped_rows_empty(ledger: dict) -> None:
    tasks = _tasks()
    rows = ledger["load_on_call_baseline"]["tasks"]
    skipped = [row for row in rows if row["status"] == "skipped"]
    writes = [task for task in tasks.values() if task["kind"] == "write"]
    assert len(skipped) == len(writes) > 0
    assert {row["task"] for row in skipped} == {task["id"] for task in writes}
    for row in skipped:
        for entry in [row, *row["by_catalog_size"]]:
            assert entry["load_on_call_bytes"] is None
            assert entry["up_front_bytes"] is None
            for value in entry["arms"].values():
                assert all(value[key] is None for key in VALUE_KEYS)


def test_existing_figures_unchanged(ledger: dict, chain_ledger: dict, tmp_path: Path) -> None:
    ledger.pop("load_on_call_baseline")
    assert _digest(ledger) == "becdf76d348c185fc9e4b0cc5b0e10074dba3f6d60c516fc7ad477ba1e534e67"
    chain_ledger.pop("load_on_call_baseline")
    chain_ledger["chain_arm"].pop("load_on_call_baseline")
    assert _digest(chain_ledger) == "ce0509e2a20790c3f7c05ed8b529f1869c2c7a30782ce09465544c1e0afee39f"
    out = tmp_path / "padded"
    write_ledger(None, out, catalog_size=64)
    padded = _ledger(out)
    padded.pop("load_on_call_baseline")
    assert _digest(padded) == "99bc2b1df0038efb55dcfb8d1a2d8fcdecbb595b84eb0f4d2f208d2d3de4f80a"


def test_chain_arms_against_both(chain_ledger: dict) -> None:
    top = chain_ledger["load_on_call_baseline"]["tasks"]
    rows = chain_ledger["chain_arm"]["load_on_call_baseline"]["tasks"]
    assert [row["task"] for row in rows] == [row["task"] for row in top]
    for row, top_row in zip(rows, top):
        assert set(row["arms"]) == {"chains-beside", "chains-only"}
        assert row["load_on_call_bytes"] == top_row["load_on_call_bytes"]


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
