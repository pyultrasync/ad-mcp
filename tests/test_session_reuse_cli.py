"""``ad-mcp run-session-code`` reuse: a need whose exact text matches an earlier clean fresh
need of the same session, with every recorded catalog pin unchanged, runs that kept operation
and is preceded by one ``reuse_hit`` event; every other need is preceded by one ``generation``
event.

Hermetic: no network, no upstream, no live model. Executors that must not run are replaced at
their ``run`` attribute; the switch-on tests use the real Monty executor against the in-process
synthetic tools. Every count is read from the typed execution record.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from ad_mcp import (
    catalog,
    cli,
    container_executor,
    contract,
    executor,
    external_config,
    http_transport,
    monty_executor,
    record,
    upstream_session,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
SWITCH = "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"
_CODE = 'def run(tools, args):\n    return {"customer_id": "c-001", "open_amount_cents": 1}\n'
_VALUE = {"customer_id": "c-001", "open_amount_cents": 1}
_OTHER_CODE = 'def run(tools, args):\n    return {"customer_id": "c-002", "open_amount_cents": 2}\n'
_EXTERNAL_CODE = 'def run(tools, args):\n    return tools.call("external/lookup", {"key": "k"})\n'
_RUN_KINDS = ["demand", "attempt", "result"]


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


def test_identical_need_reuses_kept_operation(tmp_path, monkeypatch, capsys):
    """Fails if a repeated exact need does not run the kept operation after one reuse_hit
    event, runs its own submitted code instead, or an event does not validate. Reuse needs no
    setting beyond the Monty opt-in."""
    monkeypatch.setenv(SWITCH, "1")
    needs = [
        ("same need", _write_submission(tmp_path, "a")),
        ("same need", _write_submission(tmp_path, "b", _OTHER_CODE)),
    ]
    record_path = tmp_path / "record.jsonl"
    _main(needs, record_path)
    events = record.read(record_path)
    assert [e["kind"] for e in _of_task(events, "need-1")] == ["generation", *_RUN_KINDS]
    assert [e["kind"] for e in _of_task(events, "need-2")] == ["reuse_hit", *_RUN_KINDS]
    assert len(_of_kind(events, "generation")) == 1
    assert len(_of_kind(events, "reuse_hit")) == 1
    lines = _lines(capsys.readouterr().out)
    assert [line["outcome"] for line in lines] == ["completed", "completed"]
    assert lines[1]["value"] == _VALUE
    for event in events:
        record.validate_event(event)


def test_pin_change_prevents_reuse(tmp_path, monkeypatch, capsys):
    """Fails if a kept operation is offered after a recorded tool's catalog pin changed."""
    monkeypatch.setenv(SWITCH, "1")
    dependencies = json.loads(EXAMPLE.read_text())["dependencies"]
    tool = dependencies[0]["tool"]
    changed = [{**dependencies[0], "schema_sha256": "f" * 64}]
    flipped = {"on": False}
    real_build = catalog.build_catalog
    real_run = cli.run_submitted_operation

    def _build():
        built = real_build()
        if flipped["on"]:
            built[tool] = dataclasses.replace(built[tool], schema_sha256="f" * 64)
        return built

    def _run(*args, **kwargs):
        outcome = real_run(*args, **kwargs)
        flipped["on"] = True
        return outcome

    monkeypatch.setattr(catalog, "build_catalog", _build)
    monkeypatch.setattr(cli, "run_submitted_operation", _run)
    needs = [
        ("same need", _write_submission(tmp_path, "a")),
        ("same need", _write_submission(tmp_path, "b", dependencies=changed)),
    ]
    record_path = tmp_path / "record.jsonl"
    _main(needs, record_path)
    capsys.readouterr()
    need_two = _of_task(record.read(record_path), "need-2")
    assert len(_of_kind(need_two, "generation")) == 1
    assert _of_kind(need_two, "reuse_hit") == []


def test_no_reuse_across_invocations(tmp_path, monkeypatch, capsys):
    """Fails if a need kept in one invocation is offered in a later invocation."""
    monkeypatch.setenv(SWITCH, "1")
    a = _write_submission(tmp_path, "a")
    b = _write_submission(tmp_path, "b")
    c = _write_submission(tmp_path, "c")
    _main([("X", a), ("Y", b)], tmp_path / "r1.jsonl")
    second = tmp_path / "r2.jsonl"
    _main([("X", a), ("Z", c)], second)
    capsys.readouterr()
    events = record.read(second)
    assert _of_kind(events, "reuse_hit") == []
    assert len(_of_kind(_of_task(events, "need-1"), "generation")) == 1


def test_only_clean_runs_are_kept(tmp_path, monkeypatch, capsys):
    """Fails if a failed or refused need's operation is kept and offered to a later need."""
    monkeypatch.setenv(SWITCH, "1")
    bad = _write_submission(tmp_path, "bad", _EXTERNAL_CODE)
    failed_record = tmp_path / "failed.jsonl"
    with pytest.raises(SystemExit) as exc:
        _main([("bad", bad), ("bad", bad)], failed_record)
    assert exc.value.code == 1
    events = record.read(failed_record)
    assert len(_of_kind(events, "generation")) == 2
    assert _of_kind(events, "reuse_hit") == []

    dependencies = json.loads(EXAMPLE.read_text())["dependencies"] + [
        {"tool": "external/lookup", "schema_sha256": "0" * 64, "effect_class": "read_only"}
    ]
    invalid = _write_submission(tmp_path, "inv", dependencies=dependencies)
    invalid_record = tmp_path / "invalid.jsonl"
    with pytest.raises(SystemExit) as exc:
        _main([("inv", invalid), ("inv", _write_submission(tmp_path, "valid"))], invalid_record)
    assert exc.value.code == 1
    capsys.readouterr()
    need_two = _of_task(record.read(invalid_record), "need-2")
    assert len(_of_kind(need_two, "generation")) == 1
    assert _of_kind(need_two, "reuse_hit") == []


def test_configured_upstream_is_never_opened_or_reused(tmp_path, monkeypatch, capsys):
    """Fails if a configured upstream is opened, a call outside the synthetic capability is
    forwarded, or such a need is kept and offered again."""
    monkeypatch.setenv(SWITCH, "1")
    config = tmp_path / "upstreams.json"
    config.write_text(json.dumps({"upstreams": {}}))
    monkeypatch.setenv("AD_MCP_EXTERNAL_SERVER_CONFIG", str(config))

    def _never(*args, **kwargs):
        raise AssertionError("no upstream may be opened")

    monkeypatch.setattr(upstream_session, "open_stdio_session", _never)
    monkeypatch.setattr(http_transport, "open_session", _never)
    monkeypatch.setattr(external_config, "load_upstreams", _never)
    path = _write_submission(tmp_path, "ext", _EXTERNAL_CODE)
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(SystemExit) as exc:
        _main([("ext", path), ("ext", path)], record_path)
    assert exc.value.code == 1
    capsys.readouterr()
    events = record.read(record_path)
    for task_id in ("need-1", "need-2"):
        refusals = _of_kind(_of_task(events, task_id), "refusal")
        assert [r["error_type"] for r in refusals] == ["tool_not_in_capability"]
    assert _of_kind(events, "tool_call") == []
    assert _of_kind(events, "reuse_hit") == []
    assert len(_of_kind(events, "generation")) == 2


def test_opt_in_off_writes_no_generation_or_reuse(tmp_path, monkeypatch, capsys):
    """Fails if, with the opt-in off, identical needs write a generation or reuse_hit event or
    the session is not refused with one typed model_written_code event."""
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.setattr(monty_executor, "run", _raise)
    path = _write_submission(tmp_path, "a")
    record_path = tmp_path / "record.jsonl"
    with pytest.raises(SystemExit) as exc:
        _main([("same need", path), ("same need", path)], record_path)
    assert exc.value.code == 2
    capsys.readouterr()
    events = record.read(record_path)
    assert [e["error_type"] for e in _of_kind(events, "refusal")] == ["model_written_code"]
    assert _of_kind(events, "generation") == []
    assert _of_kind(events, "reuse_hit") == []
