"""The ``ad-mcp cs-context-ledger`` command: hermetic, deterministic, record-derived counts."""

import json
from pathlib import Path

import pytest

from ad_mcp import catalog, cli, cs_task_replay, record

ROOT = Path(__file__).resolve().parents[1]
_COMPACT = {"sort_keys": True, "separators": (",", ":"), "ensure_ascii": False}


def _compact(value) -> int:
    return len(json.dumps(value, **_COMPACT).encode())


def _run(out: Path, *maybe_path: str) -> None:
    cli.main(["cs-context-ledger", "--out", str(out), *maybe_path])


def _ledger(out: Path) -> dict:
    return json.loads((out / "ledger.json").read_text(encoding="utf-8"))


@pytest.fixture
def ran(tmp_path: Path) -> Path:
    out = tmp_path / "out"
    _run(out)
    return out


def test_two_runs_are_byte_identical(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    _run(a)
    _run(b)
    assert (a / "ledger.json").read_bytes() == (b / "ledger.json").read_bytes()


def test_tool_calls_equal_record_events(ran: Path) -> None:
    events = record.read(ran / "record.jsonl")
    for entry in [e for e in _ledger(ran)["tasks"] if e["kind"] == "read"]:
        expected = sum(
            1 for e in events if e["kind"] == "tool_call" and e["task_id"] == entry["task"]
        )
        assert entry["tool_calls"] == expected


def test_groups_and_refusals(ran: Path) -> None:
    ledger = _ledger(ran)
    events = record.read(ran / "record.jsonl")
    for entry in [e for e in ledger["tasks"] if e["kind"] == "read"]:
        if entry["group"] == "single-account":
            assert entry["status"] == "measured"
            assert entry["refusal"] is None
            assert isinstance(entry["context_bytes"], int)
        else:
            assert entry["group"] in ("aggregate", "filterable")
            assert entry["status"] == "refused"
            assert entry["context_bytes"] is None
            refusal = next(
                e for e in events if e["kind"] == "refusal" and e["task_id"] == entry["task"]
            )
            assert entry["refusal"] == refusal["error_type"]
            assert isinstance(entry["refusal"], str) and entry["refusal"]
    measured = [e for e in ledger["tasks"] if e["status"] == "measured"]
    assert ledger["totals"]["tool_calls"] == sum(e["tool_calls"] for e in measured)
    assert ledger["totals"]["context_bytes"] == sum(e["context_bytes"] for e in measured)
    assert ledger["totals"]["measured_tasks"] == 19


def test_hand_computed_task_and_cell(ran: Path, tmp_path: Path) -> None:
    ledger = _ledger(ran)
    tools = [
        catalog.tool_definition(k)
        for k, e in sorted(catalog.build_catalog().items())
        if k.startswith("customer_service/") and e.effect_class == "read_only"
    ]
    T = len(json.dumps(tools, **_COMPACT).encode())
    assert ledger["offered_tools_bytes"] == T

    doc = cs_task_replay.load_task_file(None)
    task = next(t for t in doc["tasks"] if t["id"] == "cs-dev-04")
    assert len(task["reference_sequence"]) == 2
    replay = cs_task_replay.replay_task(task, tmp_path / "r.jsonl", bound=True)
    U = _compact(task["simulated_user"])
    step1, step2 = task["reference_sequence"]
    r1, r2 = replay.step_results
    C1 = _compact({"tool": step1["tool"], "arguments": step1["arguments"], "result": r1})
    C2 = _compact({"tool": step2["tool"], "arguments": step2["arguments"], "result": r2})
    entry = next(e for e in ledger["tasks"] if e["task"] == "cs-dev-04")
    assert entry["context_bytes"] == 3 * (T + U) + 2 * C1 + C2

    cell = next(c for c in ledger["sensitivity"] if c["calls"] == 4 and c["result_bytes"] == 1024)
    assert cell["context_bytes"] == 5 * T + 1024 * (1 + 2 + 3 + 4)


def test_write_task_is_skipped(tmp_path: Path) -> None:
    doc = cs_task_replay.load_task_file(None)
    read_task = next(t for t in doc["tasks"] if t["id"] == "cs-dev-01")
    task = dict(
        read_task,
        kind="write",
        bound_account=read_task["account"],
        consented_write={"tool": "customer_service/refund_payment", "arguments": {}},
        expected_state=[],
    )
    task_file = tmp_path / "tasks.json"
    task_file.write_text(json.dumps({**doc, "tasks": [task]}), encoding="utf-8")
    out = tmp_path / "out"
    _run(out, str(task_file))
    (entry,) = _ledger(out)["tasks"]
    assert entry["status"] == "skipped"
    assert entry["tool_calls"] is None
    assert entry["context_bytes"] is None
    record_path = out / "record.jsonl"
    if record_path.exists():
        assert not any(
            e["kind"] == "tool_call" and e["task_id"] == "cs-dev-01"
            for e in record.read(record_path)
        )


def test_output_inside_repository_refused(capsys: pytest.CaptureFixture[str]) -> None:
    out = ROOT / "ledger-out-should-not-exist"
    with pytest.raises(SystemExit) as raised:
        _run(out)
    assert raised.value.code == 2
    assert capsys.readouterr().err == "ad-mcp: cs-context-ledger: output_inside_repository\n"
    assert not out.exists()


def test_existing_output_refused(ran: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = (ran / "ledger.json").read_bytes()
    capsys.readouterr()
    with pytest.raises(SystemExit) as raised:
        _run(ran)
    assert raised.value.code == 2
    assert capsys.readouterr().err == "ad-mcp: cs-context-ledger: output_exists\n"
    assert (ran / "ledger.json").read_bytes() == before


def _keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


def test_no_wall_clock_fields(ran: Path) -> None:
    forbidden = {"ts", "event_id", "latency_ms", "execution_id", "provenance_ref"}
    assert not _keys(_ledger(ran)) & forbidden


def test_not_a_binding_command() -> None:
    assert "cs-context-ledger" not in cli._BINDING_COMMANDS
