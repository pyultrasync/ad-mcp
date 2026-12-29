"""cs_catalog_padding: invented read-only distractors offered at a chosen catalog size.

Hermetic: tmp_path only, the dry-run stand-in only, no network, no live model.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import pytest

from ad_mcp import (
    catalog,
    cli,
    cs_catalog_padding,
    cs_chain_arm,
    cs_compare,
    cs_context_ledger,
    cs_task_replay,
    customer_service_tools,
    gateway,
    record,
)
from ad_mcp.cs_catalog_padding import SERVER_NAME, distractor_definition, padded_catalog
from ad_mcp.cs_compare import CompareArm, CompareError, CompareRefusal
from ad_mcp.cs_context_ledger import LedgerError, LedgerRefusal
from ad_mcp.cs_standin import StandIn
from ad_mcp.customer_service_tools import BackendState
from ad_mcp.gateway import Capability, Gateway

ROOT = Path(__file__).resolve().parents[1]
CHAINS = ROOT / "examples" / "chains" / "index.json"
TASKS_DIR = ROOT / "src" / "ad_mcp" / "fixtures" / "customer_service_tasks"
CHAIN_READY = tuple(env for _field, env in cs_chain_arm.REQUIRED_SETTINGS)
CODE_SWITCH = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch) -> None:
    for env in (*CHAIN_READY, CODE_SWITCH, "AD_MCP_WRITES_ENABLED"):
        monkeypatch.delenv(env, raising=False)


def _real_read_bares() -> list[str]:
    return sorted(
        key.split("/", 1)[1]
        for key, e in catalog.build_catalog().items()
        if key.split("/", 1)[0] == customer_service_tools.SERVER_NAME
        and e.effect_class == "read_only"
    )


def _added_bares(p: dict) -> list[str]:
    return [k.split("/", 1)[1] for k in p if k.split("/", 1)[0] == SERVER_NAME]


def _without_time(value: object) -> object:
    if isinstance(value, dict):
        return {k: _without_time(v) for k, v in value.items() if k != "wall_time_s"}
    if isinstance(value, list):
        return [_without_time(v) for v in value]
    return value


def _report(out: Path) -> dict:
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def test_default_equals_build_catalog() -> None:
    built = catalog.build_catalog()
    assert padded_catalog() == built
    assert list(padded_catalog()) == list(built)
    assert padded_catalog(16) == built
    assert list(padded_catalog(16)) == list(built)


def test_size_n_exact_and_read_only() -> None:
    p = padded_catalog(64)
    offered = [
        k
        for k, e in p.items()
        if (k.split("/", 1)[0] == customer_service_tools.SERVER_NAME and e.effect_class == "read_only")
        or k.split("/", 1)[0] == SERVER_NAME
    ]
    assert len(offered) == 64
    built = catalog.build_catalog()
    assert list(p)[: len(built)] == list(built)
    for key, entry in built.items():
        assert p[key] == entry
    for key in p.keys() - built.keys():
        assert p[key].effect_class == "read_only"
        assert gateway.pep_write_setting(key, p, False).allowed is True


def test_near_miss_rule_and_no_collision() -> None:
    reals = _real_read_bares()
    near = [r + "_archived" for r in reals]
    assert _added_bares(padded_catalog(20)) == near[:4]
    expected = near + [f"lookup_archived_record_{i:04d}" for i in range(16, 24)]
    assert _added_bares(padded_catalog(40)) == expected
    all_bares = {k.split("/", 1)[1] for k in catalog.build_catalog()}
    assert not set(_added_bares(padded_catalog(256))) & all_bares


def test_distractor_call_deterministic_through_gateway(tmp_path: Path) -> None:
    p = padded_catalog(64)
    near_key = f"{SERVER_NAME}/get_account_archived"
    generic_key = f"{SERVER_NAME}/lookup_archived_record_0016"
    assert near_key in p and generic_key in p
    account = cs_task_replay.load_task_file(None)["tasks"][0]["account"]
    record_path = tmp_path / "record.jsonl"
    gw = Gateway(
        p,
        record_path,
        "s",
        "t",
        "local",
        **cs_catalog_padding.gateway_options(p, BackendState().call),
        account_binding=account,
    )
    cap = Capability(
        str(uuid.uuid4()),
        {k: p[k].schema_sha256 for k in (near_key, generic_key)},
        frozenset({"read_only"}),
        time.monotonic() + 3600,
    )
    calls = [(near_key, {"account_id": account}), (generic_key, {"reference": "ref-1"})]
    for key, args in calls:
        first = gw.call(cap, key, args)
        assert first == gw.call(cap, key, args)
        assert first["archive_entry"]["status"] == "archived"
        bare = key.split("/", 1)[1]
        assert catalog.tool_definition(key) == distractor_definition(bare)
    events = record.read(record_path)
    assert sum(1 for e in events if e["kind"] == "tool_call") == 4
    assert not [e for e in events if e["kind"] == "refusal"]
    with pytest.raises(KeyError):
        distractor_definition("nope")
    with pytest.raises(KeyError):
        catalog.tool_definition(f"{SERVER_NAME}/nope")


def test_gateway_options_without_distractors_is_the_default() -> None:
    backend = BackendState().call
    options = cs_catalog_padding.gateway_options(catalog.build_catalog(), backend)
    assert options["tool_backend"] is backend
    assert options["scope_declarations"] is cs_catalog_padding.SCOPE_DECLARATIONS
    assert options["response_attributions"] is cs_catalog_padding.RESPONSE_ATTRIBUTIONS


def test_tasks_never_name_distractors() -> None:
    files = sorted(TASKS_DIR.glob("*.json"))
    assert files
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert SERVER_NAME not in text
        assert "_archived" not in text
        assert "lookup_archived_record_" not in text


def test_below_default_refused(tmp_path: Path, capsys) -> None:
    with pytest.raises(ValueError):
        padded_catalog(15)
    out = tmp_path / "out"
    with pytest.raises(CompareError) as compare_error:
        cs_compare.run_compare(None, out, cap=200, model=StandIn("dry-run"), catalog_size=15)
    assert compare_error.value.reason is CompareRefusal.CATALOG_SIZE_BELOW_DEFAULT
    assert not (out / cs_compare.REPORT_NAME).exists()
    assert not (out / cs_context_ledger.RECORD_NAME).exists()
    ledger_out = tmp_path / "l"
    with pytest.raises(LedgerError) as ledger_error:
        cs_context_ledger.write_ledger(None, ledger_out, catalog_size=15)
    assert ledger_error.value.reason is LedgerRefusal.CATALOG_SIZE_BELOW_DEFAULT
    assert not (ledger_out / cs_context_ledger.LEDGER_NAME).exists()
    argv = ["cs-compare", "--model", "dry-run", "--cap", "10"]
    argv += ["--out", str(tmp_path / "c"), "--catalog-size", "15"]
    with pytest.raises(SystemExit) as exited:
        cli.main(argv)
    assert exited.value.code == 2
    assert "catalog_size_below_default" in capsys.readouterr().err


def _arm_kwargs(arm: CompareArm, monkeypatch) -> dict:
    if arm is CompareArm.CODE:
        monkeypatch.setenv(CODE_SWITCH, "1")
    if arm in (CompareArm.CHAINS_ONLY, CompareArm.CHAINS_BESIDE, CompareArm.CHAINS_PLUS_SEARCH):
        for env in CHAIN_READY:
            monkeypatch.setenv(env, "1")
        return {"chains": CHAINS}
    return {}


@pytest.mark.parametrize("arm", list(CompareArm))
def test_every_arm_standin_equal_across_sizes(tmp_path: Path, monkeypatch, arm) -> None:
    kwargs = _arm_kwargs(arm, monkeypatch)
    reports = []
    sizes = (None, 64, 16) if arm is CompareArm.DIRECT else (None, 64)
    for size in sizes:
        out = tmp_path / f"out-{size}"
        cs_compare.run_compare(
            None, out, cap=1000, model=StandIn("dry-run"), arm=arm, catalog_size=size, **kwargs
        )
        reports.append(_without_time(_report(out)))
    if arm in (CompareArm.SEARCH_ONLY, CompareArm.CHAINS_PLUS_SEARCH):
        # a searching arm searches the padded read tools, so only its search bytes grow with size.
        for report in reports[1:]:
            assert report["search_bytes"] > reports[0]["search_bytes"]
        reports = [_without_search_bytes(report) for report in reports]
    for report in reports[1:]:
        assert report == reports[0]


def _without_search_bytes(value: object) -> object:
    if isinstance(value, dict):
        return {k: _without_search_bytes(v) for k, v in value.items() if k != "search_bytes"}
    if isinstance(value, list):
        return [_without_search_bytes(v) for v in value]
    return value


class _ToolsSpy(StandIn):
    def __init__(self) -> None:
        super().__init__("dry-run")
        self.step_tools: list[list[dict] | None] = []
        self.code_tools: list[list[dict] | None] = []

    def step(self, task, turns, tools=None):
        self.step_tools.append(tools)
        return super().step(task, turns, tools)

    def write_code(self, task, failed_runs, failure=None, tools=None):
        self.code_tools.append(tools)
        return super().write_code(task, failed_runs, failure, tools)


def test_padded_list_is_offered(tmp_path: Path, monkeypatch) -> None:
    read_id = next(
        t["id"] for t in cs_task_replay.load_task_file(None)["tasks"] if t["kind"] != "write"
    )
    direct = _ToolsSpy()
    cs_compare.run_compare(
        None, tmp_path / "d", cap=100, model=direct, task_ids=(read_id,), catalog_size=64
    )
    assert direct.step_tools
    for tools in direct.step_tools:
        assert tools is not None and len(tools) == 64
        assert any(t["name"].startswith(f"{SERVER_NAME}/") for t in tools)
    monkeypatch.setenv(CODE_SWITCH, "1")
    code = _ToolsSpy()
    cs_compare.run_compare(
        None,
        tmp_path / "c",
        cap=100,
        model=code,
        arm=CompareArm.CODE,
        task_ids=(read_id,),
        catalog_size=64,
    )
    assert code.code_tools
    for tools in code.code_tools:
        assert tools is not None and len(tools) == 64
    default = _ToolsSpy()
    cs_compare.run_compare(None, tmp_path / "n", cap=100, model=default, task_ids=(read_id,))
    assert default.step_tools and all(tools is None for tools in default.step_tools)


def _ledger(out: Path) -> dict:
    return json.loads((out / cs_context_ledger.LEDGER_NAME).read_text(encoding="utf-8"))


def test_ledger_reports_offered_size(tmp_path: Path) -> None:
    cs_context_ledger.write_ledger(None, tmp_path / "a")
    cs_context_ledger.write_ledger(None, tmp_path / "b", catalog_size=16)
    a = (tmp_path / "a" / cs_context_ledger.LEDGER_NAME).read_bytes()
    assert a == (tmp_path / "b" / cs_context_ledger.LEDGER_NAME).read_bytes()
    default = _ledger(tmp_path / "a")
    assert default["offered_catalog_size"] == 16
    cs_context_ledger.write_ledger(None, tmp_path / "p", catalog_size=64)
    padded = _ledger(tmp_path / "p")
    assert padded["offered_catalog_size"] == 64
    assert padded["arm_tool_lists"]["arms"]["direct"]["tool_count"] == 64
    assert [t["tool_calls"] for t in padded["tasks"]] == [t["tool_calls"] for t in default["tasks"]]
    for key in ("catalog_projection", "sensitivity", "catalog_search"):
        assert key in padded
    assert len(cs_context_ledger.offered_tools(64)) == 64
