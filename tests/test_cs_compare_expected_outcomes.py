"""``ad-mcp cs-compare`` honours the declared expected outcomes; ``run_compare`` alone does not.

Hermetic: the dry-run stand-in, or ``ModelClient`` over a fake of the single model seam
``cs_model_client._run_transport``; the real command is never run; outputs under ``tmp_path``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import cli, cs_compare, cs_model_client
from ad_mcp.cs_compare import CompareArm
from ad_mcp.cs_expected_outcomes import EXPECTED_OUTCOMES, EXPECTED_REFUSAL_STATUS
from ad_mcp.cs_model_client import ModelClient
from ad_mcp.cs_standin import StandIn

_SETTINGS = (
    "AD_MCP_WRITES_ENABLED",
    "AD_MCP_MONTY_EXECUTOR",
    "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED",
    "AD_MCP_DATA_FLOW_CHECK",
)
_CODE = "def run(tools, args):\n    return []\n"


@pytest.fixture(autouse=True)
def _settings_off(monkeypatch) -> None:
    for name in _SETTINGS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def recorder(monkeypatch) -> list[tuple[list[str], str]]:
    calls: list[tuple[list[str], str]] = []

    def fake(argv: list[str], prompt: str, timeout_s: float) -> tuple[int, str]:
        calls.append((list(argv), prompt))
        request = json.loads(prompt)["request"]
        body = {"code": _CODE} if request == "write_code" else {"answer": {}}
        reply = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "num_turns": 1,
            "stop_reason": "end_turn",
            "result": json.dumps(body),
            "usage": {
                "input_tokens": 10,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "output_tokens": 5,
                "iterations": [{}],
            },
        }
        return (0, json.dumps(reply))

    monkeypatch.setattr(cs_model_client, "_run_transport", fake)
    return calls


def _report(out: Path) -> dict:
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _without_time(value: object) -> object:
    if isinstance(value, dict):
        return {k: _without_time(v) for k, v in value.items() if k != "wall_time_s"}
    if isinstance(value, list):
        return [_without_time(v) for v in value]
    return value


def test_cli_direct_marked_pairs_report_expected_refusal(tmp_path) -> None:
    out = tmp_path / "out"
    ids = ("cs-dev-14", "cs-dev-15", "cs-dev-16", "cs-dev-17")
    argv = ["cs-compare", "--cap", "1000", "--model", "dry-run", "--arm", "direct"]
    for task_id in ids:
        argv += ["--task", task_id]
    cli.main([*argv, "--out", str(out)])
    report = _report(out)
    assert [entry["task"] for entry in report["tasks"]] == list(ids)
    for entry in report["tasks"]:
        assert entry["status"] == EXPECTED_REFUSAL_STATUS
        assert entry["expected_reason"] == EXPECTED_OUTCOMES[(entry["task"], "direct")].reason
        assert entry["invocations"] == 0
        assert entry["tool_calls"] == 0
        assert entry["refusals"] == 0
        assert entry["overall"] is None
    assert report["invocations"] == 0
    assert report["failures"] == 0
    assert report["expected_refusals"] == 4
    assert report["outcome"] == "completed"


def test_unmarked_entries_unchanged_and_counts(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    out_cli = tmp_path / "cli"
    out_api = tmp_path / "api"
    cli.main(
        ["cs-compare", "--cap", "1000", "--model", "dry-run", "--arm", "direct"]
        + ["--out", str(out_cli)]
    )
    cs_compare.run_compare(None, out_api, cap=1000, model=StandIn("dry-run"))
    via_cli = _report(out_cli)
    via_api = _report(out_api)
    marked = {task for task, arm in EXPECTED_OUTCOMES if arm == "direct"}
    unmarked_cli = [e for e in via_cli["tasks"] if e["task"] not in marked]
    unmarked_api = [e for e in via_api["tasks"] if e["task"] not in marked]
    assert unmarked_cli
    assert _without_time(unmarked_cli) == _without_time(unmarked_api)
    assert via_cli["failures"] == 0
    assert via_cli["expected_refusals"] == 6
    assert via_api["failures"] == 6
    failed = {e["task"] for e in via_api["tasks"] if e["overall"] is False}
    assert failed == {f"cs-dev-{n}" for n in range(14, 20)}
    assert via_api["expected_refusals"] == 0


def test_marked_pair_spends_no_model_call(tmp_path, recorder) -> None:
    ids = ("cs-dev-01", "cs-dev-14")
    client = ModelClient("fake-model")
    cs_compare.run_compare(
        None,
        tmp_path / "marked",
        cap=10,
        model=client,
        task_ids=ids,
        expected_outcomes=EXPECTED_OUTCOMES,
    )
    assert len(recorder) == 1
    assert client.invocations == 1
    recorder.clear()
    unmarked = ModelClient("fake-model")
    cs_compare.run_compare(None, tmp_path / "unmarked", cap=10, model=unmarked, task_ids=ids)
    assert len(recorder) == 2


def test_no_prompt_holds_registry_text(tmp_path, monkeypatch, recorder) -> None:
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "1")
    ids = ("cs-dev-01", "cs-dev-14", "cs-dev-18")
    for arm in (CompareArm.DIRECT, CompareArm.CODE):
        cs_compare.run_compare(
            None,
            tmp_path / arm.value,
            cap=10,
            model=ModelClient("fake-model"),
            arm=arm,
            task_ids=ids,
            expected_outcomes=EXPECTED_OUTCOMES,
        )
    assert recorder
    forbidden = {outcome.reason for outcome in EXPECTED_OUTCOMES.values()}
    forbidden.add(EXPECTED_REFUSAL_STATUS)
    forbidden |= {o.refusal for o in EXPECTED_OUTCOMES.values() if o.refusal is not None}
    for argv, prompt in recorder:
        text = prompt + " " + " ".join(argv)
        for needle in forbidden:
            assert needle not in text
