"""cs-compare chain arms: ``chains-only`` and ``chains-beside`` over the shipped chain set.

Hermetic: no network; the dry-run stand-in only, real Monty for each chain run, outputs
under ``tmp_path``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import cli, cs_chain_arm, cs_chain_tools, cs_compare, gateway, record
from ad_mcp.cs_compare import CompareArm, CompareError, CompareOutcome, CompareRefusal
from ad_mcp.cs_standin import StandIn, ToolCall

ROOT = Path(__file__).resolve().parents[1]
CHAINS = ROOT / "examples" / "chains" / "index.json"
READY = tuple(env for _field, env in cs_chain_arm.REQUIRED_SETTINGS)
CHAIN_ARMS = (CompareArm.CHAINS_ONLY, CompareArm.CHAINS_BESIDE)
CHAIN_TOOL = "queues.count_callback_queue_load"
SCRIPT = {"cs-dev-14": [ToolCall(CHAIN_TOOL, {"account_id": "cs-acct-01"}), "{}"]}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch) -> None:
    for env in (*READY, "AD_MCP_WRITES_ENABLED"):
        monkeypatch.delenv(env, raising=False)


@pytest.fixture
def ready(monkeypatch) -> None:
    for env in READY:
        monkeypatch.setenv(env, "1")


@pytest.fixture
def spy(monkeypatch) -> list[dict]:
    recorded: list[dict] = []
    original = cli.run_submitted_operation

    def spy_call(operation, args, **kwargs):
        recorded.append({"operation": operation, "args": args, **kwargs})
        return original(operation, args, **kwargs)

    monkeypatch.setattr(cli, "run_submitted_operation", spy_call)
    return recorded


def _report(out: Path) -> dict:
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _without_time(value: object) -> object:
    if isinstance(value, dict):
        return {k: _without_time(v) for k, v in value.items() if k != "wall_time_s"}
    if isinstance(value, list):
        return [_without_time(v) for v in value]
    return value


def _events(out: Path) -> list[dict]:
    path = out / "record.jsonl"
    return record.read(path) if path.exists() else []


def _run(
    out: Path,
    arm: CompareArm,
    task_ids: tuple[str, ...],
    *,
    model: StandIn | None = None,
    cap: int = 1000,
    chains: Path | None = CHAINS,
) -> tuple[CompareOutcome, dict]:
    outcome = cs_compare.run_compare(
        None,
        out,
        cap=cap,
        model=model if model is not None else StandIn("dry-run"),
        arm=arm,
        task_ids=task_ids,
        chains=chains,
    )
    return outcome, _report(out)


def _chain_names() -> frozenset[str]:
    chain_set = cs_chain_arm.load_chain_index(CHAINS)
    return frozenset(spec["name"] for spec in cs_chain_tools.build_chain_tools(chain_set))


def test_parse_chain_arms_exact() -> None:
    """Fails if parse_arm does not map the exact chain-arm values, or omitted to direct."""
    assert cs_compare.parse_arm("chains-only") is CompareArm.CHAINS_ONLY
    assert cs_compare.parse_arm("chains-beside") is CompareArm.CHAINS_BESIDE
    assert cs_compare.parse_arm(None) is CompareArm.DIRECT


def test_direct_arm_never_touches_chains(tmp_path, monkeypatch, ready) -> None:
    """Fails if the direct arm loads or dispatches a chain, or its report changes with chains."""
    touched: list[str] = []
    load = cs_chain_arm.load_chain_index
    dispatch = cs_chain_tools.dispatch_chain_call

    def spy_load(*args, **kwargs):
        touched.append("load_chain_index")
        return load(*args, **kwargs)

    def spy_dispatch(*args, **kwargs):
        touched.append("dispatch_chain_call")
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(cs_chain_arm, "load_chain_index", spy_load)
    monkeypatch.setattr(cs_chain_tools, "dispatch_chain_call", spy_dispatch)
    tasks = ("cs-dev-01", "cs-dev-14")
    _, with_chains = _run(tmp_path / "with", CompareArm.DIRECT, tasks)
    _, without = _run(tmp_path / "without", CompareArm.DIRECT, tasks, chains=None)
    assert touched == []
    assert _without_time(with_chains) == _without_time(without)


@pytest.mark.parametrize("unset", READY)
@pytest.mark.parametrize("arm", CHAIN_ARMS)
def test_not_ready_reports_not_run(tmp_path, monkeypatch, ready, arm, unset) -> None:
    """Fails if a chain arm with any required setting off runs anything or is not not_run."""
    monkeypatch.delenv(unset)

    def refuse(*args, **kwargs):
        raise AssertionError("ran while a required setting was off")

    monkeypatch.setattr(cs_chain_tools, "dispatch_chain_call", refuse)
    monkeypatch.setattr(cli, "run_submitted_operation", refuse)
    model = StandIn("dry-run")
    out = tmp_path / "out"
    _, report = _run(out, arm, ("cs-dev-01", "cs-dev-14"), model=model)
    assert [entry["status"] for entry in report["tasks"]] == ["not_run", "not_run"]
    assert model.invocations == 0
    assert report["invocations"] == 0
    assert _events(out) == []


def _call_shape(out: Path, task_id: str) -> list[tuple]:
    return [
        (e["kind"], e.get("error_type"), e["detail"].get("tool"))
        for e in _events(out)
        if e["task_id"] == task_id and e["kind"] in {"tool_call", "refusal"}
    ]


def test_beside_direct_call_matches_direct_arm(tmp_path, ready) -> None:
    """Fails if chains-beside does not reach a direct tool exactly as the direct arm does."""
    shapes = []
    for arm in (CompareArm.DIRECT, CompareArm.CHAINS_BESIDE):
        out = tmp_path / arm.value
        _, report = _run(out, arm, ("cs-dev-14",))
        (entry,) = report["tasks"]
        assert entry["status"] == "refused"
        assert entry["refusal"] == gateway.WITHHELD_REASON
        shapes.append(_call_shape(out, "cs-dev-14"))
    assert shapes[0] == shapes[1]
    assert (
        "refusal",
        "response_foreign_account",
        "customer_service/list_callback_queue",
    ) in shapes[0]


def test_only_refuses_generic_read_tool(tmp_path, ready) -> None:
    """Fails if chains-only lets a direct read tool through instead of a typed refusal."""
    out = tmp_path / "out"
    _, report = _run(out, CompareArm.CHAINS_ONLY, ("cs-dev-14",))
    (entry,) = report["tasks"]
    assert entry["status"] == "refused"
    assert entry["refusal"] == "tool_not_in_capability"
    mine = [e for e in _events(out) if e["task_id"] == "cs-dev-14"]
    refusals = [e for e in mine if e["kind"] == "refusal"]
    assert [e["error_type"] for e in refusals] == ["tool_not_in_capability"]
    assert [e for e in mine if e["kind"] == "tool_call"] == []


def test_no_chain_for_label_not_answered(tmp_path, ready) -> None:
    """Fails if chains-only answers, or invokes the model for, a task with no chain."""
    model = StandIn("dry-run")
    outcome, report = _run(tmp_path / "out", CompareArm.CHAINS_ONLY, ("cs-dev-01",), model=model)
    (entry,) = report["tasks"]
    assert entry["status"] == "no_chain_for_label"
    assert entry["overall"] is None
    assert model.invocations == 0
    assert report["invocations"] == 0
    assert outcome is CompareOutcome.COMPLETED


@pytest.mark.parametrize(
    ("cap", "status", "outcome"),
    [(1, "interrupted", CompareOutcome.CAP_REACHED), (1000, "answered", CompareOutcome.COMPLETED)],
)
def test_chain_call_counted_from_events_and_against_cap(
    tmp_path, ready, cap, status, outcome
) -> None:
    """Fails if a chain call is not counted from typed events, or not against the cap."""
    out = tmp_path / "out"
    model = StandIn("dry-run", scripts=SCRIPT)
    got, report = _run(out, CompareArm.CHAINS_ONLY, ("cs-dev-14",), model=model, cap=cap)
    (entry,) = report["tasks"]
    assert entry["status"] == status
    assert got is outcome
    assert report["outcome"] == outcome.value
    if cap == 1:
        assert report["invocations"] == 1
    in_chain = sum(
        1 for e in _events(out) if e["task_id"] == "cli-task" and e["kind"] == "tool_call"
    )
    assert in_chain > 0
    assert entry["tool_calls"] == in_chain


def test_chain_entries_use_existing_fields(tmp_path, ready) -> None:
    """Fails if a chain-arm entry carries a key set other than a direct-arm entry's, apart
    from the failed-answer keys only a failing answered entry carries."""
    model = StandIn("dry-run", scripts=SCRIPT)
    _, chain = _run(tmp_path / "chain", CompareArm.CHAINS_ONLY, ("cs-dev-14",), model=model)
    _, direct = _run(tmp_path / "direct", CompareArm.DIRECT, ("cs-dev-14",))
    failed = {"answer_text", "answer_text_truncated", "failed_facts", "failed_rows"}
    assert set(chain["tasks"][0]) - failed == set(direct["tasks"][0]) - failed


def test_model_written_code_runs_with_data_flow_off(tmp_path, ready, spy) -> None:
    """Fails if a chain arm runs model-written code, or the code arm runs it with data flow on."""
    model = StandIn("dry-run", scripts=SCRIPT)
    _run(tmp_path / "chain", CompareArm.CHAINS_ONLY, ("cs-dev-14",), model=model)
    names = _chain_names()
    assert spy
    for call in spy:
        assert call["operation"]["name"] in names
        assert call["operation"]["name"] != cs_compare._CODE_OPERATION_NAME
    spy.clear()
    _run(tmp_path / "code", CompareArm.CODE, ("cs-dev-14",))
    assert spy
    assert all(call["data_flow_check"] is False for call in spy)


def test_chain_arm_refused_up_front(tmp_path, ready) -> None:
    """Fails if a chain arm without chains is not refused up front."""
    out = tmp_path / "missing"
    model = StandIn("dry-run")
    with pytest.raises(CompareError) as raised:
        _run(out, CompareArm.CHAINS_ONLY, ("cs-dev-14",), model=model, chains=None)
    assert raised.value.reason is CompareRefusal.CHAINS_MISSING
    assert not out.exists()
    assert model.invocations == 0


def test_cli_chain_arm(tmp_path, ready) -> None:
    """Fails if the CLI does not run a chain arm from --arm and --chains."""
    out = tmp_path / "out"
    cli.main(
        [
            "cs-compare",
            "--cap",
            "100",
            "--model",
            "dry-run",
            "--out",
            str(out),
            "--arm",
            "chains-only",
            "--chains",
            str(CHAINS),
            "--task",
            "cs-dev-01",
        ]
    )
    report = _report(out)
    assert report["arm"] == "chains-only"
    assert [entry["status"] for entry in report["tasks"]] == ["no_chain_for_label"]
