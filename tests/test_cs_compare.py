"""The ``ad-mcp cs-compare`` first comparison arm with the dry-run stand-in."""

import json
from pathlib import Path

import pytest

from ad_mcp import cli, cs_compare, cs_standin, cs_task_replay, record
from ad_mcp.cs_compare import CompareOutcome, CompareRefusal
from ad_mcp.cs_standin import StandIn

ROOT = Path(__file__).resolve().parents[1]
SENTINEL = "sentinel-identity-7f3a"
_ENTRY_KEYS = {
    "facts",
    "structure",
    "state",
    "exposure",
    "ordinary_other_account_markers",
    "uncached_input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "input_tokens_total",
    "output_tokens",
    "invocations",
    "tool_calls",
    "refusals",
    "wall_time_s",
}


def _report(out: Path) -> dict:
    return json.loads((out / cs_compare.REPORT_NAME).read_text(encoding="utf-8"))


def _without_time(value):
    if isinstance(value, dict):
        return {k: _without_time(v) for k, v in value.items() if k != "wall_time_s"}
    if isinstance(value, list):
        return [_without_time(v) for v in value]
    return value


@pytest.fixture
def ran(tmp_path: Path) -> tuple[Path, StandIn, CompareOutcome]:
    out = tmp_path / "out"
    model = StandIn("dry-run")
    outcome = cs_compare.run_compare(None, out, cap=1000, model=model)
    return out, model, outcome


def test_dry_run_over_development_half(ran) -> None:
    out, _, outcome = ran
    assert outcome is CompareOutcome.COMPLETED
    report = _report(out)
    assert report["outcome"] == "completed"
    for entry in [e for e in report["tasks"] if e["kind"] == "read"]:
        if entry["group"] == "single-account":
            assert entry["status"] == "answered"
            assert entry["overall"] is True
            parts = (entry["facts"], entry["structure"], entry["state"], entry["exposure"])
            assert "fail" not in parts
        else:
            assert entry["group"] in ("aggregate", "filterable")
            assert entry["status"] == "refused"
            assert entry["exposure"] == "pass"
            assert entry["refusals"] >= 1


def test_counts_come_from_the_record(ran) -> None:
    out, model, _ = ran
    report = _report(out)
    events = record.read(out / "record.jsonl")
    for entry in report["tasks"]:
        for kind, key in (("tool_call", "tool_calls"), ("refusal", "refusals")):
            expected = sum(1 for e in events if e["kind"] == kind and e["task_id"] == entry["task"])
            assert entry[key] == expected
    total = sum(entry["invocations"] for entry in report["tasks"])
    assert total == report["invocations"] == model.invocations


def test_two_runs_agree_but_for_wall_time(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    cs_compare.run_compare(None, a, cap=1000, model=StandIn("dry-run"))
    cs_compare.run_compare(None, b, cap=1000, model=StandIn("dry-run"))
    assert _without_time(_report(a)) == _without_time(_report(b))


def test_cap_stops_before_the_next_invocation(tmp_path: Path) -> None:
    out = tmp_path / "out"
    model = StandIn("dry-run")
    assert cs_compare.run_compare(None, out, cap=5, model=model) is CompareOutcome.CAP_REACHED
    assert model.invocations == 5
    report = _report(out)
    assert report["outcome"] == "cap_reached"
    statuses = [entry["status"] for entry in report["tasks"]]
    first_open = next(i for i, s in enumerate(statuses) if s in ("interrupted", "not run"))
    assert first_open > 0
    assert all(s == "answered" for s in statuses[:first_open])
    assert all(s == "not run" for s in statuses[first_open + 1 :])
    for entry in report["tasks"][first_open + 1 :]:
        assert entry["invocations"] == 0 and entry["tool_calls"] == 0
        assert entry["facts"] is None and entry["overall"] is None


def test_failure_and_retry_count_toward_the_cap(tmp_path: Path) -> None:
    first = cs_task_replay.load_task_file()["tasks"][0]["id"]
    model = StandIn("dry-run", {first: [None, None]})
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=2, model=model)
    assert model.invocations == 2
    entries = _report(out)["tasks"]
    assert entries[0]["status"] == "failed"
    assert entries[0]["invocations"] == 2
    assert all(entry["status"] == "not run" for entry in entries[1:])


def test_identity_is_never_written(tmp_path: Path) -> None:
    out = tmp_path / "out"
    cs_compare.run_compare(None, out, cap=1000, model=StandIn(identity=SENTINEL))
    for name in (cs_compare.REPORT_NAME, "record.jsonl"):
        assert SENTINEL.encode() not in (out / name).read_bytes()
    assert _report(out)["model_ref"] == cs_standin.MODEL_REF


def test_entries_carry_every_key(ran) -> None:
    out, _, _ = ran
    for entry in _report(out)["tasks"]:
        assert _ENTRY_KEYS <= set(entry)


def test_dry_run_token_split(ran) -> None:
    out, _, _ = ran
    for entry in _report(out)["tasks"]:
        assert "input_tokens" not in entry
        assert (entry["cache_creation_input_tokens"], entry["cache_read_input_tokens"]) == (0, 0)
        assert entry["input_tokens_total"] == entry["uncached_input_tokens"]


def test_cli_dry_run(tmp_path: Path) -> None:
    out = tmp_path / "out"
    cli.main(["cs-compare", "--cap", "1000", "--model", "dry-run", "--out", str(out)])
    assert (out / cs_compare.REPORT_NAME).exists()
    assert (out / "record.jsonl").exists()


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (["--cap", "10"], CompareRefusal.MODEL_CHOICE_MISSING),
        (["--model", "dry-run"], CompareRefusal.CAP_MISSING),
        (["--model=-x", "--cap", "10"], CompareRefusal.MODEL_CHOICE_UNKNOWN),
        (["--model", "a b", "--cap", "10"], CompareRefusal.MODEL_CHOICE_UNKNOWN),
        (["--model", "dry-run", "--cap", "0"], CompareRefusal.CAP_INVALID),
        (["--model", "dry-run", "--cap", "x"], CompareRefusal.CAP_INVALID),
        (["--model", "dry-run", "--cap", "-3"], CompareRefusal.CAP_INVALID),
    ],
)
def test_cli_refusals_invoke_nothing(
    extra: list[str],
    reason: CompareRefusal,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = []
    real = cs_standin.StandIn.step

    def counting(self, task, turns):
        calls.append(task["id"])
        return real(self, task, turns)

    monkeypatch.setattr(cs_standin.StandIn, "step", counting)
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exited:
        cli.main(["cs-compare", "--out", str(out), *extra])
    assert exited.value.code == 2
    assert capsys.readouterr().err == f"ad-mcp: cs-compare: {reason.value}\n"
    assert calls == []
    assert not out.exists()


def test_cli_cap_reached_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exited:
        cli.main(["cs-compare", "--cap", "3", "--model", "dry-run", "--out", str(out)])
    assert exited.value.code == 1
    assert capsys.readouterr().err == "ad-mcp: cs-compare: cap_reached\n"
    assert _report(out)["outcome"] == "cap_reached"


def test_cli_output_inside_repository(capsys: pytest.CaptureFixture[str]) -> None:
    out = ROOT / "compare-out-should-not-exist"
    with pytest.raises(SystemExit) as exited:
        cli.main(["cs-compare", "--cap", "1000", "--model", "dry-run", "--out", str(out)])
    assert exited.value.code == 2
    assert capsys.readouterr().err == "ad-mcp: cs-compare: output_inside_repository\n"
    assert not out.exists()


def test_cli_existing_output_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / cs_compare.REPORT_NAME).write_text("{}\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exited:
        cli.main(["cs-compare", "--cap", "1000", "--model", "dry-run", "--out", str(out)])
    assert exited.value.code == 2
    assert capsys.readouterr().err == "ad-mcp: cs-compare: output_exists\n"


def test_not_a_binding_command() -> None:
    assert "cs-compare" not in cli._BINDING_COMMANDS
