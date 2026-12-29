"""``ad-mcp run-session-code``: two or more stated needs run once each, on Monty only, against
the synthetic tools, as one session with a freshly minted id.

Hermetic: no network, no upstream, no live model. Executors that must not run are replaced at
their ``run`` attribute; the switch-on tests use the real Monty executor against the in-process
synthetic tools.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import (
    cli,
    container_executor,
    contract,
    executor,
    monty_executor,
    record,
    synthetic_tools,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
SWITCH = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
_CODE = 'def run(tools, args):\n    return {"customer_id": "c-001", "open_amount_cents": 1}\n'
_VALUE = {"customer_id": "c-001", "open_amount_cents": 1}
_RUN_KINDS = ["generation", "demand", "attempt", "result"]


def _write_submission(tmp_path: Path, name: str, code: str = _CODE, **overrides) -> Path:
    operation = json.loads(EXAMPLE.read_text())
    operation["trust_tier"] = "primitive"
    operation["visibility"] = "session:s1"
    operation["provenance"]["session_id"] = "s1"
    operation["inputs"] = {"type": "object", "properties": {}}
    operation["code"] = code
    operation.update(overrides)
    operation["code_sha256"] = contract.code_sha256(operation["code"])
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(operation))
    return path


def _raise(**kw):
    raise AssertionError("this executor must not run")


@pytest.fixture(autouse=True)
def _non_monty_raise(monkeypatch):
    for module in (executor, container_executor):
        monkeypatch.setattr(module, "run", _raise)


def _main(needs: list[tuple[str, Path]], record_path: Path) -> None:
    argv = ["run-session-code"]
    for need, path in needs:
        argv += ["--need", need, str(path)]
    cli.main([*argv, "--record", str(record_path)])


def _of_kind(events, kind):
    return [event for event in events if event["kind"] == kind]


def _of_task(events, task_id):
    return [event for event in events if event["task_id"] == task_id]


def _lines(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def _two_valid(tmp_path: Path) -> list[tuple[str, Path]]:
    return [
        ("need A", _write_submission(tmp_path, "a")),
        ("need B", _write_submission(tmp_path, "b")),
    ]


def test_two_needs_one_fresh_session(tmp_path, monkeypatch, capsys):
    """Fails if the needs do not run once each under one freshly minted session id, a need is
    not recorded on its demand, or an event does not validate."""
    monkeypatch.setenv(SWITCH, "1")
    record_path = tmp_path / "record.jsonl"
    _main(_two_valid(tmp_path), record_path)
    events = record.read(record_path)
    assert len(events) == 8
    for task_id in ("need-1", "need-2"):
        assert [event["kind"] for event in _of_task(events, task_id)] == _RUN_KINDS
    session_ids = {event["session_id"] for event in events}
    assert len(session_ids) == 1
    [session_id] = session_ids
    assert session_id.startswith("session-")
    assert session_id != "s1"
    assert [event["detail"]["need"] for event in _of_kind(events, "demand")] == [
        "need A",
        "need B",
    ]
    lines = _lines(capsys.readouterr().out)
    assert len(lines) == 2
    assert [line["outcome"] for line in lines] == ["completed", "completed"]
    assert [line["need"] for line in lines] == ["need A", "need B"]
    assert {line["session_id"] for line in lines} == {session_id}
    assert all(line["value"] == _VALUE for line in lines)
    for event in events:
        record.validate_event(event)


def test_second_invocation_new_session_no_carry_over(tmp_path, monkeypatch, capsys):
    """Fails if a second invocation reuses the first session id or carries any event over."""
    monkeypatch.setenv(SWITCH, "1")
    needs = _two_valid(tmp_path)
    r1, r2 = tmp_path / "r1.jsonl", tmp_path / "r2.jsonl"
    _main(needs, r1)
    _main(needs, r2)
    capsys.readouterr()
    first, second = record.read(r1), record.read(r2)
    [id1] = {event["session_id"] for event in first}
    [id2] = {event["session_id"] for event in second}
    assert id1 != id2
    assert len(second) == 8
    assert all(event["session_id"] == id2 for event in second)
    assert not {event["event_id"] for event in first} & {event["event_id"] for event in second}

    shared = tmp_path / "shared.jsonl"
    _main(needs, shared)
    after_one = record.read(shared)
    [shared_first] = {event["session_id"] for event in after_one}
    _main(needs, shared)
    capsys.readouterr()
    after_two = record.read(shared)
    later = [event for event in after_two if event["session_id"] != shared_first]
    assert len(later) == 8
    assert len({event["session_id"] for event in later}) == 1
    assert len([e for e in after_two if e["session_id"] == shared_first]) == len(after_one)


def test_opt_in_unset_refuses_before_any_need(tmp_path, monkeypatch, capsys):
    """Fails if, with the opt-in off, any need runs or the session is not refused with one
    typed model_written_code event."""
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.setattr(monty_executor, "run", _raise)
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(SystemExit) as exc:
        _main(_two_valid(tmp_path), record_path)
    assert exc.value.code == 2
    events = record.read(record_path)
    for kind in _RUN_KINDS:
        assert _of_kind(events, kind) == []
    refusals = _of_kind(events, "refusal")
    assert [event["error_type"] for event in refusals] == ["model_written_code"]
    assert len(events) == 1
    record.validate_event(events[0])
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "run-session-code: model_written_code" in captured.err


def test_tool_outside_synthetic_domain_refused(tmp_path, monkeypatch, capsys):
    """Fails if a call outside the synthetic capability reaches a tool, is not a typed refusal,
    or stops the next need from running."""
    monkeypatch.setenv(SWITCH, "1")
    calls = []
    original = synthetic_tools.call

    def _spy(tool_name, args):
        calls.append(tool_name)
        return original(tool_name, args)

    monkeypatch.setattr(synthetic_tools, "call", _spy)
    code = 'def run(tools, args):\n    return tools.call("external/lookup", {"key": "k"})\n'
    needs = [
        ("outside", _write_submission(tmp_path, "outside", code)),
        ("valid", _write_submission(tmp_path, "valid")),
    ]
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(SystemExit) as exc:
        _main(needs, record_path)
    assert exc.value.code == 1
    events = record.read(record_path)
    refusals = _of_kind(_of_task(events, "need-1"), "refusal")
    assert [(r["error_type"], r["detail"]["tool"]) for r in refusals] == [
        ("tool_not_in_capability", "external/lookup")
    ]
    assert "external/lookup" not in calls
    assert _of_kind(events, "tool_call") == []
    assert [event["kind"] for event in _of_task(events, "need-2")] == _RUN_KINDS
    lines = _lines(capsys.readouterr().out)
    assert [line["outcome"] for line in lines] == ["failed", "completed"]
    assert lines[0]["reason"] == "tool_not_in_capability"


def test_undeclared_dependency_refused_before_runner(tmp_path, monkeypatch, capsys):
    """Fails if a need depending on a tool outside the synthetic catalog reaches the runner,
    or its refusal stops the next need."""
    monkeypatch.setenv(SWITCH, "1")
    dependencies = json.loads(EXAMPLE.read_text())["dependencies"] + [
        {"tool": "external/lookup", "schema_sha256": "0" * 64, "effect_class": "read_only"}
    ]
    needs = [
        ("undeclared", _write_submission(tmp_path, "undeclared", dependencies=dependencies)),
        ("valid", _write_submission(tmp_path, "valid")),
    ]
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(SystemExit) as exc:
        _main(needs, record_path)
    assert exc.value.code == 1
    lines = _lines(capsys.readouterr().out)
    assert lines[0]["outcome"] == "refused"
    assert lines[0]["reason"].startswith("contract_invalid")
    assert lines[1]["outcome"] == "completed"
    events = record.read(record_path)
    assert _of_kind(_of_task(events, "need-1"), "attempt") == []
    assert [event["kind"] for event in _of_task(events, "need-2")] == _RUN_KINDS


def test_fewer_than_two_needs_refused(tmp_path, monkeypatch, capsys):
    """Fails if a single need runs or writes a record."""
    monkeypatch.setenv(SWITCH, "1")
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(SystemExit) as exc:
        _main([("only", _write_submission(tmp_path, "only"))], record_path)
    assert exc.value.code == 2
    assert not record_path.exists()
    assert "run-session-code: fewer_than_two_needs" in capsys.readouterr().err


def test_record_inside_repository_refused(tmp_path, monkeypatch, capsys):
    """Fails if a record path inside the repository is accepted or written."""
    monkeypatch.setenv(SWITCH, "1")
    inside = ROOT / "x.jsonl"
    assert not inside.exists()
    with pytest.raises(SystemExit) as exc:
        _main(_two_valid(tmp_path), inside)
    assert exc.value.code == 2
    assert not inside.exists()
