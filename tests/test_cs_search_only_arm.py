"""The search-only comparison arm over today's catalog: offered only the catalog search and the
code run, answered by ``cs_catalog_search.search``, its code run on the code arm's own path.

Hermetic: the dry-run stand-in (or a spy subclass of it), the real Monty executor, outputs under
``tmp_path`` only.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from test_cs_arm_matrix import _SETTINGS, _by_pair, _task_file

from ad_mcp import (
    catalog,
    cli,
    cs_arm_matrix,
    cs_catalog_search,
    cs_compare,
    cs_model_client,
    cs_task_checker,
    cs_task_replay,
)
from ad_mcp.cs_arm_matrix import PairVerdict, run_matrix
from ad_mcp.cs_compare import (
    CompareArm,
    CompareError,
    CompareRefusal,
    check_arm_opt_in,
    parse_arm,
    run_compare,
)
from ad_mcp.cs_expected_outcomes import EXPECTED_OUTCOMES
from ad_mcp.cs_standin import RUN_CODE_TOOL_NAME, SEARCH_TOOL_NAME, StandIn

_TASK = "cs-dev-02"
_PINS = {
    "direct": "9247ee7c6d23a7c6a31fc8e0a7a2a4a65304f6b56d5356a29a9a022ce6d6bc82",
    "code": "1be873e85ec3242b4ee620ce00359df51aceb513f1e02809407ac6e2d2523d0b",
    "chains-only": "46fb8c44c0bf672d65a40abca65779d218d407c620ab1ff8d6879d7a40d1e68d",
    "chains-beside": "3fe9dcd9e2551017ac1f5c622cf50d00b4a7513d32bf00b2971546d4521d40da",
}


@pytest.fixture(autouse=True)
def _settings_on(monkeypatch) -> None:
    for name in _SETTINGS:
        monkeypatch.setenv(name, "1")


class _Spy(StandIn):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.offers: list[list[dict] | None] = []
        self.code_requests = 0

    def step(self, task, turns, tools=None):
        self.offers.append(tools)
        return super().step(task, turns, tools)

    def write_code(self, *args, **kwargs):
        self.code_requests += 1
        return super().write_code(*args, **kwargs)


def _task(task_id: str) -> dict:
    return next(t for t in cs_task_replay.load_task_file(None)["tasks"] if t["id"] == task_id)


def _report(out: Path) -> dict:
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _without_time(value: object) -> object:
    if isinstance(value, dict):
        return {k: _without_time(v) for k, v in value.items() if k != "wall_time_s"}
    if isinstance(value, list):
        return [_without_time(v) for v in value]
    return value


def _without_search_columns(value: object) -> object:
    if isinstance(value, dict):
        return {
            k: _without_search_columns(v)
            for k, v in value.items()
            if k not in ("searches", "search_bytes")
        }
    if isinstance(value, list):
        return [_without_search_columns(v) for v in value]
    return value


@pytest.fixture
def submitted(monkeypatch) -> list[dict]:
    recorded: list[dict] = []
    original = cli.run_submitted_operation

    def spy(operation, args, **kwargs):
        recorded.append({"operation": operation, "args": args, **kwargs})
        return original(operation, args, **kwargs)

    monkeypatch.setattr(cli, "run_submitted_operation", spy)
    return recorded


def test_offer_is_search_and_code_run_only(tmp_path) -> None:
    offered = cs_model_client.search_only_tools()
    names = [t["name"] for t in offered]
    assert names == [SEARCH_TOOL_NAME, RUN_CODE_TOOL_NAME]
    built = catalog.build_catalog()
    assert not [name for name in names if name in built]
    model = _Spy("dry-run")
    run_compare(
        None, tmp_path / "out", cap=1000, model=model, arm=CompareArm.SEARCH_ONLY, task_ids=(_TASK,)
    )
    assert model.offers
    assert all(tools == offered for tools in model.offers)
    assert model.code_requests == 0
    assert _report(tmp_path / "out")["tasks"][0]["overall"] is True


def test_search_answered_by_catalog_search(tmp_path, monkeypatch) -> None:
    seen: list[tuple[str, list[str]]] = []
    original = cs_catalog_search.search

    def spy(query, allow_list, **kwargs):
        seen.append((query, list(allow_list)))
        return original(query, allow_list, **kwargs)

    monkeypatch.setattr(cs_catalog_search, "search", spy)
    run_compare(
        None,
        tmp_path / "out",
        cap=1000,
        model=StandIn("dry-run"),
        arm=CompareArm.SEARCH_ONLY,
        task_ids=(_TASK,),
    )
    assert seen == [
        (
            " ".join(_task(_TASK)["simulated_user"]),
            sorted(cs_compare._read_tools(catalog.build_catalog())),
        )
    ]


def test_reuses_code_arm_paths(tmp_path, monkeypatch, submitted) -> None:
    modes: list[bool] = []
    checks: list[str] = []
    run_code_task = cs_compare._run_code_task
    check_task = cs_task_checker.check_task

    def spy_run(*args, **kwargs):
        modes.append(kwargs.get("search_only", False))
        return run_code_task(*args, **kwargs)

    def spy_check(task, *args, **kwargs):
        checks.append(task["id"])
        return check_task(task, *args, **kwargs)

    monkeypatch.setattr(cs_compare, "_run_code_task", spy_run)
    monkeypatch.setattr(cs_task_checker, "check_task", spy_check)
    for arm in (CompareArm.CODE, CompareArm.SEARCH_ONLY):
        run_compare(
            None,
            tmp_path / arm.value,
            cap=1000,
            model=StandIn("dry-run"),
            arm=arm,
            task_ids=(_TASK,),
        )
    assert modes == [False, True]
    assert checks == [_TASK, _TASK]
    assert len(submitted) == 2
    code, search = submitted
    assert code["operation"] == search["operation"]
    skip = {"operation", "record_path", "tool_backend"}
    assert {k: v for k, v in code.items() if k not in skip} == {
        k: v for k, v in search.items() if k not in skip
    }
    assert search["account_binding"] == _task(_TASK)["account"]
    assert search["data_flow_check"] is False


def test_every_dev_task_passes_or_meets_expected(tmp_path) -> None:
    run_compare(
        None, tmp_path / "out", cap=1_000_000, model=StandIn("dry-run"), arm=CompareArm.SEARCH_ONLY
    )
    entries = _report(tmp_path / "out")["tasks"]
    assert len(entries) == 30
    for entry in entries:
        verdict = cs_arm_matrix.judge(
            entry, EXPECTED_OUTCOMES.get((entry["task"], CompareArm.SEARCH_ONLY.value))
        )
        assert verdict in (PairVerdict.PASS, PairVerdict.EXPECTED), entry["task"]


def test_matrix_covers_search_only(tmp_path, monkeypatch) -> None:
    path = _task_file(tmp_path, ("cs-dev-01", "cs-dev-14"))
    pairs = _by_pair(run_matrix(path))
    assert pairs[("cs-dev-01", "search-only")].verdict is PairVerdict.PASS
    assert pairs[("cs-dev-14", "search-only")].verdict is PairVerdict.EXPECTED
    monkeypatch.delitem(EXPECTED_OUTCOMES, ("cs-dev-14", "search-only"))
    pairs = _by_pair(run_matrix(path))
    assert pairs[("cs-dev-14", "search-only")].verdict is PairVerdict.UNEXPECTED


@pytest.mark.parametrize("arm", sorted(_PINS))
def test_existing_arm_reports_pinned(tmp_path, arm) -> None:
    out = tmp_path / arm
    run_compare(
        None,
        out,
        cap=1_000_000,
        model=StandIn("dry-run"),
        arm=CompareArm(arm),
        chains=cs_arm_matrix.CHAINS_PATH,
    )
    report = _report(out)
    assert report["searches"] == 0 and report["search_bytes"] == 0
    for entry in report["tasks"]:
        assert entry["searches"] == 0 and entry["search_bytes"] == 0
    report = _without_search_columns(_without_time(report))
    digest = hashlib.sha256(json.dumps(report, sort_keys=True).encode("utf-8")).hexdigest()
    assert digest == _PINS[arm]


def test_off_offer_step_fails(tmp_path, submitted) -> None:
    model = StandIn("dry-run", scripts={_TASK: ["{}"]})
    run_compare(
        None, tmp_path / "out", cap=1000, model=model, arm=CompareArm.SEARCH_ONLY, task_ids=(_TASK,)
    )
    assert _report(tmp_path / "out")["tasks"][0]["status"] == "failed"
    assert submitted == []


def test_opt_in_and_parse(monkeypatch) -> None:
    assert parse_arm("search-only") is CompareArm.SEARCH_ONLY
    monkeypatch.delenv(_SETTINGS[2])
    with pytest.raises(CompareError) as raised:
        check_arm_opt_in(CompareArm.SEARCH_ONLY)
    assert raised.value.reason is CompareRefusal.CODE_ARM_OPT_IN_OFF
