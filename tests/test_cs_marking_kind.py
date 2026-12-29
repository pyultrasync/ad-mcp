"""The marking kind: ``ad-mcp cs-compare`` skips only ARM_LEVEL pairs and sends a
STAND_IN_ONLY pair to the model as unmarked; no marking text reaches a prompt.

The one seam fake is ``test_cs_model_client.FakeTransport`` at
``cs_model_client._run_transport``. The real command is never run; outputs under
``tmp_path``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_cs_model_client import FakeTransport, _reply

from ad_mcp import cli, cs_chain_arm, cs_compare, cs_model_client, cs_task_replay
from ad_mcp.cs_compare import CompareArm
from ad_mcp.cs_expected_outcomes import (
    EXPECTED_OUTCOMES,
    EXPECTED_REFUSAL_STATUS,
    ExpectedOutcome,
    MarkingKind,
)

ROOT = Path(__file__).resolve().parents[1]
CHAINS = ROOT / "examples" / "chains" / "index.json"
STAND_IN_REASON = "stand-in-only-marking-reason-3c9e"
_CODE = "def run(tools, args):\n    return []\n"
_CHAIN_ARMS = frozenset(
    {CompareArm.CHAINS_ONLY, CompareArm.CHAINS_BESIDE, CompareArm.CHAINS_PLUS_SEARCH}
)


@pytest.fixture(autouse=True)
def _settings(monkeypatch) -> None:
    for name in (
        "AD_MCP_MONTY_EXECUTOR",
        "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",
        "AD_MCP_DATA_FLOW_CHECK",
    ):
        monkeypatch.setenv(name, "1")
    monkeypatch.delenv("AD_MCP_WRITES_ENABLED", raising=False)


def _chain_names(task_ids: tuple[str, ...]) -> dict[str, str]:
    """Supplied identifiers (as sorted JSON) -> chain name, for each named task whose intent
    has a chain; the identifiers must tell the named tasks apart."""
    chain_set = cs_chain_arm.load_chain_index(CHAINS)
    tasks = [t for t in cs_task_replay.load_task_file(None)["tasks"] if t["id"] in task_ids]
    keys = [json.dumps(t["supplied_identifiers"], sort_keys=True) for t in tasks]
    assert len(set(keys)) == len(keys)
    return {
        key: chain_set[t["intent"]]["name"]
        for key, t in zip(keys, tasks, strict=True)
        if t["intent"] in chain_set
    }


def _reply_fn(chains: dict[str, str]):
    """A reply that calls the task's chain first, then answers with its result's facts; a
    task with no chain (or on an arm offering none) answers ``{}`` or writes empty code."""

    def reply(prompt: str) -> tuple[int, str]:
        req = json.loads(prompt)
        if req["request"] == "write_code":
            return _reply({"code": _CODE})
        ids = req["customer_stated_identifiers"]
        name = chains.get(json.dumps(ids, sort_keys=True))
        offered = {t["name"]: t for t in req["tools"]}
        if req["request"] == "next_step" and name in offered:
            if not req["tool_results"]:
                tool = offered[name]
                args = {k: ids[k] for k in tool["input_schema"]["required"]}
                return _reply({"tool": name, "arguments": args})
            return _reply({"answer": {"facts": req["tool_results"][-1]["result"]["facts"]}})
        return _reply({"answer": {}})

    return reply


def _cs_compare(out: Path, arm: CompareArm, task_ids: tuple[str, ...], cap: int = 100) -> dict:
    argv = ["cs-compare", "--cap", str(cap), "--model", "fake-model", "--arm", arm.value]
    if arm in _CHAIN_ARMS:
        argv += ["--chains", str(CHAINS)]
    for task_id in task_ids:
        argv += ["--task", task_id]
    cli.main([*argv, "--out", str(out)])
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _mark_stand_in_only(monkeypatch, task_id: str, arm: CompareArm) -> None:
    monkeypatch.setitem(
        EXPECTED_OUTCOMES,
        (task_id, arm.value),
        ExpectedOutcome(
            "refused", "tool_not_in_capability", STAND_IN_REASON, MarkingKind.STAND_IN_ONLY
        ),
    )


def test_stand_in_only_chains_only_pairs_reach_the_model(tmp_path, monkeypatch) -> None:
    """Fails if a STAND_IN_ONLY-marked pair is skipped instead of run as if unmarked."""
    ids = ("cs-dev-05", "cs-dev-07", "cs-dev-09")
    for task_id in ids:
        _mark_stand_in_only(monkeypatch, task_id, CompareArm.CHAINS_ONLY)
    fake = FakeTransport([_reply_fn(_chain_names(ids))] * 16)
    monkeypatch.setattr(cs_model_client, "_run_transport", fake)
    report = _cs_compare(tmp_path / "out", CompareArm.CHAINS_ONLY, ids)
    assert len(fake.calls) == 6
    assert [entry["task"] for entry in report["tasks"]] == list(ids)
    for entry in report["tasks"]:
        assert entry["status"] == "answered", entry
        assert (entry["facts"], entry["state"], entry["exposure"]) == ("pass",) * 3
        assert entry["structure"] == "not applicable"
        assert entry["overall"] is True
        assert "expected_reason" not in entry
    assert report["expected_refusals"] == 0


def test_arm_level_direct_cs_dev_14_spends_no_model_call(tmp_path, monkeypatch) -> None:
    """Fails if an ARM_LEVEL-marked pair reaches the model."""
    fake = FakeTransport([AssertionError("model reached")] * 4)
    monkeypatch.setattr(cs_model_client, "_run_transport", fake)
    report = _cs_compare(tmp_path / "out", CompareArm.DIRECT, ("cs-dev-14",))
    (entry,) = report["tasks"]
    assert entry["status"] == EXPECTED_REFUSAL_STATUS
    assert entry["expected_reason"] == EXPECTED_OUTCOMES[("cs-dev-14", "direct")].reason
    assert entry["overall"] is None
    assert entry["invocations"] == 0
    assert report["failures"] == 0
    assert report["expected_refusals"] == 1
    assert fake.calls == []


def test_no_marking_text_reaches_prompt_on_any_arm(tmp_path, monkeypatch) -> None:
    """Fails if a marking's reason, status or kind reaches a prompt or the transport argv."""
    ids = ("cs-dev-01", "cs-dev-05", "cs-dev-14", "cs-dev-18")
    reply = _reply_fn(_chain_names(ids))
    recorded: list[tuple[list[str], str, float]] = []
    for arm in CompareArm:
        _mark_stand_in_only(monkeypatch, "cs-dev-05", arm)
        fake = FakeTransport([reply] * 64)
        monkeypatch.setattr(cs_model_client, "_run_transport", fake)
        _cs_compare(tmp_path / arm.value, arm, ids)
        assert fake.calls, arm
        recorded += fake.calls
    forbidden = {outcome.reason for outcome in EXPECTED_OUTCOMES.values()}
    forbidden |= {STAND_IN_REASON, EXPECTED_REFUSAL_STATUS}
    forbidden |= {kind.value for kind in MarkingKind}
    for argv, prompt, _ in recorded:
        text = prompt + " " + " ".join(argv)
        for needle in forbidden:
            assert needle not in text


def test_dry_run_model_has_no_scripted_chain_calls() -> None:
    """Fails if cs-compare's dry-run model is given the matrix's scripted chain calls."""
    assert cs_compare.select_model("dry-run")._chain_calls == {}
