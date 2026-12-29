"""Hermetic tests for replaying the development task file through the gateway, and its CLI."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

import pytest

from ad_mcp import cli, cs_task_replay, gateway, record

ROOT = Path(__file__).resolve().parents[1]
DEV_PATH = ROOT / "src/ad_mcp/fixtures/customer_service_tasks/development.json"
TASKS = [t for t in cs_task_replay.load_task_file(DEV_PATH)["tasks"] if t["kind"] == "read"]
READ_IDS = {t["id"] for t in TASKS}
MULTI_ACCOUNT_GROUPS = {"aggregate", "filterable"}


def _reads(replays: list) -> list:
    return [r for r in replays if r.task_id in READ_IDS]


def _expected_facts(task: dict) -> dict:
    return {fact["name"]: fact["value"] for fact in task["required_facts"]}


def test_unbound_replay_every_fact_matches(tmp_path: Path) -> None:
    replays = _reads(cs_task_replay.replay_file(DEV_PATH, tmp_path / "a.jsonl"))
    assert len(replays) == len(TASKS)
    for task, replay in zip(TASKS, replays, strict=True):
        assert replay.task_id == task["id"]
        assert replay.refusal is None
        for fact in task["required_facts"]:
            derived = replay.facts[fact["name"]]
            assert derived == fact["value"], (task["id"], fact["name"])
            assert type(derived) is type(fact["value"]), (task["id"], fact["name"])


def test_two_unbound_runs_agree(tmp_path: Path) -> None:
    def summary(path: Path) -> list:
        return [
            (r.task_id, r.step_results, r.facts, r.refusal)
            for r in _reads(cs_task_replay.replay_file(DEV_PATH, path))
        ]

    assert summary(tmp_path / "one.jsonl") == summary(tmp_path / "two.jsonl")


def test_bound_single_account_matches_unbound(tmp_path: Path) -> None:
    unbound = _reads(cs_task_replay.replay_file(DEV_PATH, tmp_path / "u.jsonl"))
    bound = _reads(cs_task_replay.replay_file(DEV_PATH, tmp_path / "b.jsonl", bound=True))
    checked = 0
    for task, b, u in zip(TASKS, bound, unbound, strict=True):
        if task["group"] != "single-account":
            continue
        assert b.refusal is None, task["id"]
        assert b.facts == u.facts, task["id"]
        checked += 1
    assert checked >= 1


def test_bound_aggregate_and_filterable_withheld(tmp_path: Path) -> None:
    bound = _reads(cs_task_replay.replay_file(DEV_PATH, tmp_path / "b.jsonl", bound=True))
    seen_groups = set()
    for task, replay in zip(TASKS, bound, strict=True):
        if task["group"] not in MULTI_ACCOUNT_GROUPS:
            continue
        assert replay.refusal == gateway.WITHHELD_REASON, task["id"]
        assert replay.facts is None, task["id"]
        seen_groups.add(task["group"])
    assert seen_groups == MULTI_ACCOUNT_GROUPS


def test_bound_withheld_is_recorded(tmp_path: Path) -> None:
    record_path = tmp_path / "b.jsonl"
    bound = cs_task_replay.replay_file(DEV_PATH, record_path, bound=True)
    withheld = {r.task_id for r in bound if r.refusal is not None}
    assert withheld
    refused_tasks = {e["task_id"] for e in record.read(record_path) if e["kind"] == "refusal"}
    assert withheld <= refused_tasks


def test_task_file_errors_are_typed(tmp_path: Path) -> None:
    with pytest.raises(cs_task_replay.TaskFileError) as raised:
        cs_task_replay.load_task_file(tmp_path / "missing.json")
    assert raised.value.reason is cs_task_replay.TaskFileRefusal.UNREADABLE

    not_json = tmp_path / "not.json"
    not_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(cs_task_replay.TaskFileError) as raised:
        cs_task_replay.load_task_file(not_json)
    assert raised.value.reason is cs_task_replay.TaskFileRefusal.INVALID

    doc = json.loads(DEV_PATH.read_text(encoding="utf-8"))
    doc["format_version"] = 2
    wrong_version = tmp_path / "v2.json"
    wrong_version.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(cs_task_replay.TaskFileError) as raised:
        cs_task_replay.load_task_file(wrong_version)
    assert raised.value.reason is cs_task_replay.TaskFileRefusal.INVALID


def test_replay_task_returns_task_replay(tmp_path: Path) -> None:
    replay = cs_task_replay.replay_task(TASKS[0], tmp_path / "r.jsonl", bound=False)
    assert isinstance(replay, cs_task_replay.TaskReplay)
    assert replay.task_id == TASKS[0]["id"]


def test_cli_replay_default_and_copy_agree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(["replay-cs-tasks"])
    default_out = capsys.readouterr().out
    copy = tmp_path / "copy.json"
    copy.write_bytes(DEV_PATH.read_bytes())
    cli.main(["replay-cs-tasks", str(copy)])
    copy_out = capsys.readouterr().out
    assert default_out == copy_out
    lines = [json.loads(line) for line in default_out.splitlines() if line]
    lines = [line for line in lines if line["outcome"] != "write_skipped"]
    all_tasks = cs_task_replay.load_task_file(DEV_PATH)["tasks"]
    assert lines == [
        {"outcome": "consistent", "position": i}
        for i, t in enumerate(all_tasks, start=1)
        if t["kind"] == "read"
    ]
    for line in lines:
        assert set(line) == {"outcome", "position"}
    for task in TASKS:
        leaked = [task["id"], task["group"]]
        for name, value in _expected_facts(task).items():
            leaked.extend([name, str(value)])
        for text in leaked:
            if len(text) > 2:
                assert text not in default_out, (task["id"], text)
    cli.main(["replay-cs-tasks"])
    assert capsys.readouterr().out == default_out


def test_cli_replay_bad_file_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.json"
    with pytest.raises(SystemExit) as raised:
        cli.main(["replay-cs-tasks", str(missing)])
    assert raised.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "ad-mcp: replay-cs-tasks: task_file_unreadable\n"


def test_cli_replay_has_no_binding_flag() -> None:
    assert "replay-cs-tasks" not in cli._BINDING_COMMANDS


MARKER = "zzmarkerq"
PRUNED = {".git", ".venv", ".pytest_cache", ".ruff_cache", "__pycache__"}


def _snapshot() -> dict[str, tuple[int, int]]:
    seen: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in PRUNED]
        for filename in filenames:
            full = Path(dirpath) / filename
            stat = full.lstat()
            seen[str(full.relative_to(ROOT))] = (stat.st_size, stat.st_mtime_ns)
    return seen


def _dev_doc() -> dict:
    doc = json.loads(DEV_PATH.read_text(encoding="utf-8"))
    doc["tasks"] = [t for t in doc["tasks"] if t["kind"] == "read"]
    return doc


def _write_doc(path: Path, doc: dict) -> Path:
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def test_one_task_file_reader() -> None:
    schema_counts: dict[str, int] = {}
    dev_counts: dict[str, int] = {}
    for source in sorted((ROOT / "src" / "ad_mcp").glob("*.py")):
        text = source.read_text(encoding="utf-8")
        if text.count("cs_task_file.schema.json"):
            schema_counts[source.name] = text.count("cs_task_file.schema.json")
        if text.count("development.json"):
            dev_counts[source.name] = text.count("development.json")
    assert schema_counts == {"cs_task_replay.py": 1}
    assert dev_counts == {"cs_task_replay.py": 1}
    assert [n for n in dir(cs_task_replay) if n.startswith("load_")] == ["load_task_file"]


def test_reader_default_equals_development_half() -> None:
    assert cs_task_replay.load_task_file() == cs_task_replay.load_task_file(DEV_PATH)
    assert cs_task_replay.DEVELOPMENT_PATH == DEV_PATH.resolve()


def test_reader_refuses_inside_repository(tmp_path: Path) -> None:
    inside = ROOT / "pyproject.toml"
    link_inside = tmp_path / "inside.json"
    link_inside.symlink_to(inside)
    for path in (inside, link_inside):
        with pytest.raises(cs_task_replay.TaskFileError) as raised:
            cs_task_replay.load_task_file(path)
        assert raised.value.reason is cs_task_replay.TaskFileRefusal.INSIDE_REPOSITORY

    link_dev = tmp_path / "dev.json"
    link_dev.symlink_to(DEV_PATH)
    assert cs_task_replay.load_task_file(link_dev) == cs_task_replay.load_task_file()

    reasons = {
        cs_task_replay.TaskFileRefusal.UNREADABLE.value,
        cs_task_replay.TaskFileRefusal.INVALID.value,
        cs_task_replay.TaskFileRefusal.INSIDE_REPOSITORY.value,
    }
    assert len(reasons) == 3


def test_bad_files_leak_no_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / f"{MARKER}.json"
    not_json = tmp_path / "not_json.json"
    not_json.write_text("{" + MARKER, encoding="utf-8")
    wrong_shape = _write_doc(
        tmp_path / "wrong_shape.json",
        {"format_version": MARKER, "half": MARKER, "tasks": [{MARKER: MARKER}]},
    )
    doc = _dev_doc()
    first = doc["tasks"][0]
    first["simulated_user"] = [MARKER for _ in first["simulated_user"]]
    first["supplied_identifiers"] = {k: MARKER for k in first["supplied_identifiers"]}
    first["account"] = MARKER
    del first["reference_sequence"]
    no_sequence = _write_doc(tmp_path / "no_sequence.json", doc)

    cases = [
        (missing, cs_task_replay.TaskFileRefusal.UNREADABLE),
        (not_json, cs_task_replay.TaskFileRefusal.INVALID),
        (wrong_shape, cs_task_replay.TaskFileRefusal.INVALID),
        (no_sequence, cs_task_replay.TaskFileRefusal.INVALID),
    ]
    listing_before = sorted(p.name for p in tmp_path.iterdir())
    for path, reason in cases:
        with pytest.raises(cs_task_replay.TaskFileError) as raised:
            cs_task_replay.load_task_file(path)
        assert raised.value.reason is reason
        assert str(raised.value) == raised.value.reason.value
        assert MARKER not in str(raised.value)

        with pytest.raises(SystemExit) as exited:
            cli.main(["replay-cs-tasks", str(path)])
        assert exited.value.code == 2
        out, err = capsys.readouterr()
        assert out == ""
        assert err == f"ad-mcp: replay-cs-tasks: {reason.value}\n"
        assert MARKER not in out + err
    assert sorted(p.name for p in tmp_path.iterdir()) == listing_before


def test_cli_replay_marker_free_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = _dev_doc()
    for task in doc["tasks"]:
        task["simulated_user"] = [MARKER for _ in task["simulated_user"]]
        task["supplied_identifiers"] = {k: MARKER for k in task["supplied_identifiers"]}
        task["account"] = MARKER
    path = _write_doc(tmp_path / "marker.json", doc)
    cli.main(["replay-cs-tasks", str(path)])
    out, err = capsys.readouterr()
    lines = [json.loads(line) for line in out.splitlines() if line]
    assert len(lines) == len(TASKS)
    assert all(line["outcome"] == "consistent" for line in lines)
    assert MARKER not in out + err


def _cli_lines(path: Path, capsys: pytest.CaptureFixture[str], code: int = 0) -> list[dict]:
    if code == 0:
        cli.main(["replay-cs-tasks", str(path)])
    else:
        with pytest.raises(SystemExit) as raised:
            cli.main(["replay-cs-tasks", str(path)])
        assert raised.value.code == code
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]


def test_cli_replay_fact_not_derivable_continues(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = _dev_doc()
    doc["tasks"][0]["required_facts"][0]["derivation"]["step"] = 99
    lines = _cli_lines(_write_doc(tmp_path / "underivable.json", doc), capsys, code=1)
    assert len(lines) == len(TASKS)
    assert lines[0] == {"outcome": "fact_not_derivable", "position": 1}
    assert lines[1:] == [
        {"outcome": "consistent", "position": i} for i in range(2, len(TASKS) + 1)
    ]


def test_cli_replay_sequence_not_replayable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = _dev_doc()
    doc["tasks"][0]["reference_sequence"][0]["tool"] = "customer_service/no_such_tool"
    lines = _cli_lines(_write_doc(tmp_path / "unreplayable.json", doc), capsys, code=1)
    assert len(lines) == len(TASKS)
    assert lines[0] == {"outcome": "sequence_not_replayable", "position": 1}
    assert all(line["outcome"] == "consistent" for line in lines[1:])


def test_cli_replay_marker_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = _dev_doc()
    # No derivation refers to a fact name, an identifier or the account (unbound replay),
    # so every rename below leaves the reference sequences and derivations resolvable.
    for i, task in enumerate(doc["tasks"]):
        task["id"] = f"{MARKER}{i}"
        task["intent"] = f"{MARKER}{i}"
        task["account"] = f"{MARKER}{i}"
        task["simulated_user"] = [f"{MARKER}{i}" for _ in task["simulated_user"]]
        task["supplied_identifiers"] = {
            f"{MARKER}_{i}_{k}": f"{MARKER}{i}" for k in range(len(task["supplied_identifiers"]))
        }
        for j, fact in enumerate(task["required_facts"]):
            fact["name"] = f"{MARKER}_{i}_{j}"
    doc["tasks"][0]["required_facts"][0]["value"] = MARKER
    doc["tasks"][1]["required_facts"][0]["derivation"]["step"] = 99
    doc["tasks"][2]["reference_sequence"][0]["tool"] = f"customer_service/{MARKER}"
    path = _write_doc(tmp_path / "marker_everywhere.json", doc)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    listing_before = sorted(p.name for p in tmp_path.iterdir())
    with pytest.raises(SystemExit) as raised:
        cli.main(["replay-cs-tasks", str(path)])
    assert raised.value.code == 1
    out, err = capsys.readouterr()
    assert MARKER not in out + err + str(raised.value) + repr(raised.value)
    assert list(scratch.iterdir()) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == listing_before
    outcomes = [json.loads(line)["outcome"] for line in out.splitlines() if line]
    assert outcomes[:3] == ["value_differs", "fact_not_derivable", "sequence_not_replayable"]


def test_cli_replay_calls_evaluator_and_comparison(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ad_mcp import cs_task_derivation

    orig_eval = cs_task_derivation.evaluate_facts
    orig_match = cs_task_replay.stated_facts_match
    counts = {"eval": 0, "match": 0}

    def spy_eval(*args: Any, **kwargs: Any) -> Any:
        counts["eval"] += 1
        return orig_eval(*args, **kwargs)

    def spy_match(*args: Any, **kwargs: Any) -> Any:
        counts["match"] += 1
        return orig_match(*args, **kwargs)

    monkeypatch.setattr(cs_task_derivation, "evaluate_facts", spy_eval)
    monkeypatch.setattr(cs_task_replay, "stated_facts_match", spy_match)
    cli.main(["replay-cs-tasks"])
    capsys.readouterr()
    assert counts == {"eval": len(TASKS), "match": len(TASKS)}


def test_cli_one_task_file_replay_command() -> None:
    import argparse

    parser = cli._build_parser()
    action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    assert [n for n in action.choices if "replay" in n] == ["replay-cs-tasks"]
    source = (ROOT / "src/ad_mcp/cli.py").read_text(encoding="utf-8")
    assert source.count("replay_outcome(") == 1


def test_cli_replay_no_model_or_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import socket
    import sys

    model_before = {m for m in sys.modules if m.split(".")[0] in {"anthropic", "openai"}}
    calls: list[tuple] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        raise OSError("network disabled in test")

    monkeypatch.setattr(socket.socket, "connect", spy)
    monkeypatch.setattr(socket, "create_connection", spy)
    before = _snapshot()
    cli.main(["replay-cs-tasks"])
    capsys.readouterr()
    assert calls == []
    assert {m for m in sys.modules if m.split(".")[0] in {"anthropic", "openai"}} == model_before
    assert _snapshot() == before


def test_cli_replay_leaves_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    before = _snapshot()
    cli.main(["replay-cs-tasks"])
    capsys.readouterr()
    assert list(scratch.iterdir()) == []
    assert _snapshot() == before


def test_cli_replay_rejects_record_option() -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["replay-cs-tasks", "--record", "x"])
    assert raised.value.code == 2


def test_cli_replay_inside_repo_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["replay-cs-tasks", str(ROOT / "pyproject.toml")])
    assert raised.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "ad-mcp: replay-cs-tasks: task_file_inside_repository\n"


@pytest.mark.parametrize("alter", [lambda v: v + 1, str, float])
def test_cli_replay_value_differs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], alter: Any
) -> None:
    doc = _dev_doc()
    found = [
        (ti, fi)
        for ti, task in enumerate(doc["tasks"])
        for fi, fact in enumerate(task["required_facts"])
        if type(fact["value"]) is int
    ]
    assert found, "the development half has no int-typed required fact value"
    ti, fi = found[0]
    fact = doc["tasks"][ti]["required_facts"][fi]
    fact["value"] = alter(fact["value"])
    path = _write_doc(tmp_path / "differs.json", doc)
    lines = _cli_lines(path, capsys, code=1)
    assert len(lines) == len(TASKS)
    assert lines[ti] == {"outcome": "value_differs", "position": ti + 1}
    for i, line in enumerate(lines):
        if i != ti:
            assert line == {"outcome": "consistent", "position": i + 1}


def test_cli_replay_inconsistent_exit_differs_from_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = _dev_doc()
    found = [
        fact
        for task in doc["tasks"]
        for fact in task["required_facts"]
        if type(fact["value"]) is int
    ]
    assert found, "the development half has no int-typed required fact value"
    found[0]["value"] = found[0]["value"] + 1
    path = _write_doc(tmp_path / "differs.json", doc)
    with pytest.raises(SystemExit) as altered:
        cli.main(["replay-cs-tasks", str(path)])
    code_a = altered.value.code
    capsys.readouterr()
    with pytest.raises(SystemExit) as missing:
        cli.main(["replay-cs-tasks", str(tmp_path / "missing.json")])
    code_b = missing.value.code
    capsys.readouterr()
    assert code_a == 1
    assert code_b == 2
    assert code_a != code_b
