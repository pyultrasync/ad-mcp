"""The larger synthetic catalog and the search-only arm at both catalog sizes.

Pins: ``cs_catalog_padding.larger_catalog_size()`` is a fixed multiple of today's read-tool
count, built deterministically by ``padded_catalog`` and holding today's catalog unchanged;
every added tool is read-only and today's writes stay refused while writes are off; no
setting selects a size; ``cs_catalog_search.search`` accepts distractors only when given the
padded catalog; ``cs_arm_matrix.run_search_sizes`` and ``ad-mcp check-cs-search-sizes`` run
the search-only arm at both sizes and agree with ``run_matrix`` at today's size.

Hermetic: the dry-run stand-in, the real Monty executor, task files under ``tmp_path`` only.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from ad_mcp import (
    catalog,
    cli,
    cs_arm_matrix,
    cs_catalog_padding,
    cs_catalog_search,
    cs_task_replay,
    gateway,
)
from ad_mcp.cs_arm_matrix import CATALOG_SIZES, FAILING, PairVerdict, run_matrix, run_search_sizes
from ad_mcp.cs_compare import CompareArm
from ad_mcp.cs_expected_outcomes import EXPECTED_OUTCOMES
from ad_mcp.customer_service_tools import SERVER_NAME

_SETTINGS = (
    "AD_MCP_WRITES_ENABLED",
    "AD_MCP_MONTY_EXECUTOR",
    "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",
    "AD_MCP_DATA_FLOW_CHECK",
)
_SERVERS = (SERVER_NAME, cs_catalog_padding.SERVER_NAME)
_SEARCH_ONLY = CompareArm.SEARCH_ONLY.value


@pytest.fixture(autouse=True)
def _settings_on(monkeypatch) -> None:
    for name in _SETTINGS:
        monkeypatch.setenv(name, "1")


def _task_file(tmp_path: Path, ids: tuple[str, ...], rename: tuple[str, str] | None = None) -> Path:
    doc = cs_task_replay.load_task_file(None)
    tasks = [task for task in doc["tasks"] if task["id"] in ids]
    if rename is not None:
        for task in tasks:
            if task["id"] == rename[0]:
                task["id"] = rename[1]
    path = tmp_path / "tasks.json"
    path.write_text(json.dumps({**doc, "tasks": tasks}), encoding="utf-8")
    return path


def _larger() -> dict[str, catalog.CatalogEntry]:
    return cs_catalog_padding.padded_catalog(cs_catalog_padding.larger_catalog_size())


def _read_keys(built) -> list[str]:
    return sorted(
        key
        for key, entry in built.items()
        if key.split("/", 1)[0] in _SERVERS and entry.effect_class == "read_only"
    )


def test_larger_catalog_is_deterministic() -> None:
    first, second = _larger(), _larger()
    assert first == second
    assert list(first) == list(second)
    added = [key for key in first if key not in catalog.build_catalog()]
    assert added != []
    for key in added:
        bare = key.split("/", 1)[1]
        assert cs_catalog_padding.distractor_definition(
            bare
        ) == cs_catalog_padding.distractor_definition(bare)


def test_larger_size_is_fixed_multiple() -> None:
    multiple = cs_catalog_padding.LARGER_CATALOG_MULTIPLE
    assert type(multiple) is int
    assert multiple >= 2
    today = catalog.build_catalog()
    today_reads = [
        key
        for key, entry in today.items()
        if key.split("/", 1)[0] == SERVER_NAME and entry.effect_class == "read_only"
    ]
    assert cs_catalog_padding.default_read_count() == len(today_reads)
    assert len(_read_keys(_larger())) == multiple * cs_catalog_padding.default_read_count()


def test_larger_contains_today_unchanged() -> None:
    larger = _larger()
    for key, entry in catalog.build_catalog().items():
        assert larger[key] == entry
        assert catalog.tool_definition(key) == catalog.tool_definition(key)


def test_added_tools_read_only_and_writes_refused_when_off() -> None:
    today = catalog.build_catalog()
    larger = _larger()
    added = [key for key in larger if key not in today]
    assert {larger[key].effect_class for key in added} == {"read_only"}
    writes_today = {key for key, entry in today.items() if entry.effect_class != "read_only"}
    writes_larger = {key for key, entry in larger.items() if entry.effect_class != "read_only"}
    assert writes_today == writes_larger
    assert writes_today != set()
    refused = gateway.Decision(False, gateway.WriteRefusal.WRITES_DISABLED.value)
    for key in sorted(writes_today):
        assert gateway.pep_write_setting(key, larger, False) == refused
        assert gateway.pep_write_setting(key, today, False) == refused


def test_no_setting_selects_size() -> None:
    assert CATALOG_SIZES == (
        cs_catalog_padding.default_read_count(),
        cs_catalog_padding.larger_catalog_size(),
    )
    assert len(CATALOG_SIZES) == 2
    assert len(set(CATALOG_SIZES)) == 2
    for module in (cs_catalog_padding, cs_arm_matrix):
        source = inspect.getsource(module)
        assert "environ" not in source
        assert "getenv" not in source


def test_search_accepts_distractors_only_with_catalog_entries(tmp_path: Path) -> None:
    larger = _larger()
    allow = _read_keys(larger)
    assert [k for k in allow if k.split("/", 1)[0] == cs_catalog_padding.SERVER_NAME] != []
    record_path = tmp_path / "record.jsonl"
    accepted = cs_catalog_search.search(
        "invoice",
        allow,
        arm=_SEARCH_ONLY,
        record_path=record_path,
        task_id="t-larger",
        catalog_entries=larger,
    )
    assert type(accepted) is cs_catalog_search.CatalogSearchResult
    refused = cs_catalog_search.search(
        "invoice", allow, arm=_SEARCH_ONLY, record_path=record_path, task_id="t-today"
    )
    assert type(refused) is cs_catalog_search.CatalogSearchRefusal
    assert refused.reason is cs_catalog_search.SearchRefusal.ALLOW_LIST_UNKNOWN


def test_search_only_both_sizes_development_file() -> None:
    tasks = cs_task_replay.load_task_file(None)["tasks"]
    declared = {task for (task, arm) in EXPECTED_OUTCOMES if arm == _SEARCH_ONLY}
    rows = run_search_sizes(None)
    assert [row.catalog_size for row in rows] == list(CATALOG_SIZES)
    for row in rows:
        assert len(row.pairs) == len(tasks)
        assert {pair.arm for pair in row.pairs} == {_SEARCH_ONLY}
        assert [pair for pair in row.pairs if pair.verdict in FAILING] == []
        assert {p.task for p in row.pairs if p.verdict is PairVerdict.EXPECTED} == declared
        assert row.searches == len(tasks)
        assert type(row.search_bytes) is int
        assert row.search_bytes > 0


def _identity(pair: cs_arm_matrix.PairResult) -> tuple:
    return (pair.task, pair.status, pair.refusal, pair.overall, pair.verdict)


def test_today_size_matches_arm_matrix(tmp_path: Path) -> None:
    ids = ("cs-dev-01", "cs-dev-14")
    path = _task_file(tmp_path, ids)
    results = run_matrix(path)
    assert len(results) == 12
    assert {(r.task, r.arm) for r in results} == {(t, arm.value) for t in ids for arm in CompareArm}
    matrix_search = [_identity(r) for r in results if r.arm == _SEARCH_ONLY]
    today_row = run_search_sizes(path)[0]
    assert today_row.catalog_size == CATALOG_SIZES[0]
    assert [_identity(p) for p in today_row.pairs] == matrix_search


def test_cli_check_cs_search_sizes(tmp_path: Path, monkeypatch, capsys) -> None:
    path = _task_file(tmp_path, ("cs-dev-01", "cs-dev-14"))
    cli.main(["check-cs-search-sizes", str(path)])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(lines) == 2
    for line in lines:
        assert set(line) == {"catalog_size", "searches", "search_bytes", "pairs", "failing"}
        assert line["pairs"] == 2
        assert line["failing"] == 0
    assert [line["catalog_size"] for line in lines] == list(CATALOG_SIZES)
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED")
    with pytest.raises(SystemExit) as exited:
        cli.main(["check-cs-search-sizes", str(path)])
    assert exited.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == "ad-mcp: check-cs-search-sizes: settings_off: AD_MCP_WRITES_ENABLED\n"
    assert captured.out == ""
