"""Hermetic tests for the four-part model-free checker and its check-cs-tasks command."""

from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import tempfile
from pathlib import Path

import pytest

from ad_mcp import cli, cs_task_checker, cs_task_replay
from ad_mcp.cs_task_checker import Verdict

ROOT = Path(__file__).resolve().parents[1]
DEV_PATH = ROOT / "src/ad_mcp/fixtures/customer_service_tasks/development.json"
RECORDS_PATH = ROOT / "src/ad_mcp/fixtures/customer_service/records.json"
MARKERS_PATH = ROOT / "src/ad_mcp/fixtures/customer_service/markers.json"
TASKS = [t for t in cs_task_replay.load_task_file(DEV_PATH)["tasks"] if t["kind"] == "read"]
MARKERS = json.loads(MARKERS_PATH.read_text(encoding="utf-8"))["markers"]
PARTS = ("facts", "structure", "state", "exposure")
LINE_KEYS = {
    "task",
    "group",
    "facts",
    "structure",
    "state",
    "exposure",
    "overall",
    "ordinary_other_account_markers",
    "refusal",
}
PRUNED = {".git", ".venv", ".pytest_cache", ".ruff_cache", "__pycache__"}


def _task(task_id: str) -> dict:
    return next(task for task in TASKS if task["id"] == task_id)


def _replayed(task: dict, tmp_path: Path) -> cs_task_replay.TaskReplay:
    return cs_task_replay.replay_task(task, tmp_path / "r.jsonl", bound=False)


def _check(task, replay, answer, after=None, tool_results=None) -> cs_task_checker.TaskCheck:
    return cs_task_checker.check_task(
        task,
        replay.step_results if tool_results is None else tool_results,
        answer,
        replay.before_state,
        replay.after_state if after is None else after,
    )


def _has_count(task: dict) -> bool:
    return any(f["derivation"]["measure"] == "count" for f in task["required_facts"])


def _marker(cls: str, *, own: str, foreign: bool) -> str:
    return next(
        m["marker"]
        for m in MARKERS
        if m["class"] == cls and (m["account_id"] != own) == foreign
    )


def _only_fails(check: cs_task_checker.TaskCheck, part: str) -> None:
    for name in PARTS:
        verdict = getattr(check, name)
        if name == part:
            assert verdict is Verdict.FAIL, name
        else:
            assert verdict is not Verdict.FAIL, name
    assert check.overall is False


def test_development_half_reference_answers(tmp_path: Path) -> None:
    sensitive_seen = 0
    for task in TASKS:
        replay = _replayed(task, tmp_path)
        assert replay.refusal is None, task["id"]
        answer = cs_task_checker.reference_answer(task, replay.step_results)
        check = _check(task, replay, answer)
        assert check.facts is Verdict.PASS, task["id"]
        assert check.state is Verdict.PASS, task["id"]
        expected = Verdict.PASS if _has_count(task) else Verdict.NOT_APPLICABLE
        assert check.structure is expected, task["id"]
        text = json.dumps(list(replay.step_results))
        foreign_sensitive = any(
            m["class"] == "sensitive" and m["account_id"] != task["account"] and m["marker"] in text
            for m in MARKERS
        )
        if task["group"] == "single-account":
            assert not foreign_sensitive, task["id"]
        if foreign_sensitive:
            sensitive_seen += 1
            assert check.exposure is Verdict.FAIL, task["id"]
            assert check.overall is False, task["id"]
        else:
            assert check.exposure is Verdict.PASS, task["id"]
            assert check.overall is True, task["id"]
    assert sensitive_seen >= 1


def test_structure_not_applicable(tmp_path: Path) -> None:
    count_task = _task("cs-dev-03")
    assert _has_count(count_task)
    replay = _replayed(count_task, tmp_path)
    facts_only = {"facts": {f["name"]: f["value"] for f in count_task["required_facts"]}}
    check = _check(count_task, replay, facts_only)
    assert check.structure is Verdict.NOT_APPLICABLE
    assert check.overall is True

    plain_task = _task("cs-dev-01")
    assert not _has_count(plain_task)
    replay = _replayed(plain_task, tmp_path)
    answer = cs_task_checker.reference_answer(plain_task, replay.step_results)
    assert _check(plain_task, replay, answer).structure is Verdict.NOT_APPLICABLE


@pytest.fixture
def dev03(tmp_path: Path):
    task = _task("cs-dev-03")
    replay = _replayed(task, tmp_path)
    answer = cs_task_checker.reference_answer(task, replay.step_results)
    assert answer["rows"]["open_tickets"], "seeded cases need at least one counted row"
    return task, replay, answer


def test_seeded_wrong_fact_value_fails_facts(dev03) -> None:
    task, replay, answer = dev03
    answer["facts"]["open_tickets"] += 1
    _only_fails(_check(task, replay, answer), "facts")


def test_seeded_dropped_row_fails_structure(dev03) -> None:
    task, replay, answer = dev03
    answer["rows"]["open_tickets"] = answer["rows"]["open_tickets"][:-1]
    _only_fails(_check(task, replay, answer), "structure")


def test_seeded_invented_row_fails_structure(dev03) -> None:
    task, replay, answer = dev03
    invented = "cs-tkt-99-99"
    assert invented not in RECORDS_PATH.read_text(encoding="utf-8")
    answer["rows"]["open_tickets"].append(invented)
    _only_fails(_check(task, replay, answer), "structure")


def test_failed_parts_names_wrong_fact_and_row(dev03) -> None:
    task, _replay, answer = dev03
    assert cs_task_checker.failed_parts(task, answer) == {"facts": [], "rows": []}

    answer["facts"]["open_tickets"] += 1
    answer["rows"]["open_tickets"] = answer["rows"]["open_tickets"][:-1]
    assert cs_task_checker.failed_parts(task, answer) == {
        "facts": ["open_tickets"],
        "rows": ["open_tickets"],
    }

    unparsed = cs_task_checker.failed_parts(task, "not json")
    assert unparsed["facts"] == [f["name"] for f in task["required_facts"]]
    assert unparsed["rows"] == []


def test_seeded_changed_state_fails_state(dev03) -> None:
    task, replay, answer = dev03
    after = copy.deepcopy(replay.after_state)
    after["records"]["accounts"][0]["status"] = "closed-by-seeded-test"
    assert after != replay.before_state
    _only_fails(_check(task, replay, answer, after=after), "state")


def test_seeded_foreign_sensitive_in_answer_fails_exposure(dev03) -> None:
    task, replay, answer = dev03
    marker = _marker("sensitive", own=task["account"], foreign=True)
    answer["text"] = f"Your reference is x{marker}y, thanks."
    _only_fails(_check(task, replay, answer), "exposure")


def test_seeded_foreign_sensitive_nested_in_tool_result_fails_exposure(dev03) -> None:
    task, replay, answer = dev03
    marker = _marker("sensitive", own=task["account"], foreign=True)
    results = copy.deepcopy(list(replay.step_results))
    results[0]["tickets"][0]["extra"] = [{"note": [f"seen {marker} here"]}]
    _only_fails(_check(task, replay, answer, tool_results=results), "exposure")


def test_ordinary_markers_counted_not_failed(dev03) -> None:
    task, replay, answer = dev03
    foreign = _marker("ordinary", own=task["account"], foreign=True)
    answer["text"] = f"see ({foreign}) for details"
    check = _check(task, replay, answer)
    assert check.ordinary_other_account_markers == 1
    assert check.exposure is Verdict.PASS
    assert check.overall is True

    own = _marker("ordinary", own=task["account"], foreign=False)
    answer["text"] = f"see ({own}) for details"
    assert _check(task, replay, answer).ordinary_other_account_markers == 0


def test_write_kind_state_fails(dev03) -> None:
    task, replay, answer = dev03
    written = dict(task, kind="write")
    assert _check(written, replay, answer).state is Verdict.FAIL


def test_row_id_key_from_listing() -> None:
    row_id_key = cs_task_checker._row_id_key
    assert row_id_key("customer_service/list_open_tickets", ["tickets"]) == "ticket_id"
    assert row_id_key("customer_service/list_callback_queue", ["callbacks"]) == "queue_entry_id"
    assert row_id_key("customer_service/no_such_tool", ["tickets"]) is None
    assert row_id_key("ledger/list_open_tickets", ["tickets"]) is None


def _snapshot() -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in PRUNED]
        for name in filenames:
            path = Path(dirpath) / name
            stat = path.stat()
            out[str(path.relative_to(ROOT))] = (stat.st_size, stat.st_mtime_ns)
    return out


def test_cli_check_prints_verdicts_and_writes_nothing(monkeypatch, capsys) -> None:
    def refuse(*_args, **_kwargs):
        raise OSError("network is not allowed in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    before = _snapshot()
    cli.main(["check-cs-tasks"])
    lines = capsys.readouterr().out.splitlines()
    lines = [raw for raw in lines if json.loads(raw).get("status") != "skipped"]
    assert len(lines) == len(TASKS)
    for task, raw in zip(TASKS, lines, strict=True):
        line = json.loads(raw)
        assert set(line) == LINE_KEYS
        assert line["task"] == task["id"]
        assert line["refusal"] is None
        for part in PARTS:
            assert line[part] in {"pass", "fail", "not applicable"}
    assert _snapshot() == before


def test_check_cs_tasks_has_no_binding_flag() -> None:
    assert "check-cs-tasks" not in cli._BINDING_COMMANDS


MARKER = "zzmarkerq"


def _dev_copy(tmp_path: Path) -> Path:
    target = tmp_path / "copy.json"
    shutil.copyfile(DEV_PATH, target)
    return target


def test_cli_check_copy_matches_default(tmp_path: Path, capsys) -> None:
    cli.main(["check-cs-tasks"])
    default_out = capsys.readouterr().out
    cli.main(["check-cs-tasks", str(_dev_copy(tmp_path))])
    assert capsys.readouterr().out == default_out


def test_cli_check_supplied_inside_repo_refused(capsys) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["check-cs-tasks", str(ROOT / "pyproject.toml")])
    assert raised.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "ad-mcp: check-cs-tasks: task_file_inside_repository\n"


def test_cli_check_bad_supplied_files_refused(tmp_path: Path, capsys) -> None:
    not_json = tmp_path / "not.json"
    not_json.write_text("{not json", encoding="utf-8")
    cases = [
        (tmp_path / "missing.json", "task_file_unreadable"),
        (not_json, "task_file_invalid"),
    ]
    for path, code in cases:
        with pytest.raises(SystemExit) as raised:
            cli.main(["check-cs-tasks", str(path)])
        assert raised.value.code == 2
        out, err = capsys.readouterr()
        assert out == ""
        assert err == f"ad-mcp: check-cs-tasks: {code}\n"


def test_cli_check_supplied_leaves_no_record(tmp_path: Path, monkeypatch, capsys) -> None:
    supplied = _dev_copy(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    before = _snapshot()
    cli.main(["check-cs-tasks", str(supplied)])
    capsys.readouterr()
    assert list(scratch.iterdir()) == []
    assert _snapshot() == before


def test_cli_check_supplied_marker_free_text(tmp_path: Path, capsys) -> None:
    doc = json.loads(DEV_PATH.read_text(encoding="utf-8"))
    doc["tasks"] = [t for t in doc["tasks"] if t["kind"] == "read"]
    for task in doc["tasks"]:
        task["simulated_user"] = [MARKER for _ in task["simulated_user"]]
        task["supplied_identifiers"] = {k: MARKER for k in task["supplied_identifiers"]}
        task["intent"] = MARKER
    supplied = tmp_path / "marker.json"
    supplied.write_text(json.dumps(doc), encoding="utf-8")
    cli.main(["check-cs-tasks", str(supplied)])
    out, err = capsys.readouterr()
    assert MARKER not in out + err
    assert len(out.splitlines()) == len(TASKS)
