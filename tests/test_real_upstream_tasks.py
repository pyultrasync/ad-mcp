"""Hermetic tests for the real-upstream task file, its matchers and its CLI command."""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path

import pytest

from ad_mcp import cli, external_config
from ad_mcp.real_upstream_tasks import (
    AnswerResult,
    MatcherKind,
    RealTask,
    TaskFileError,
    TaskFileRefusal,
    check_answer,
    load_task_file,
)

_CONFIG = {
    "servers": {
        "alpha": {
            "transport": "streamable_http",
            "url": "https://alpha.invalid/mcp",
            "code_runs_allowed": True,
        },
        "beta": {"transport": "streamable_http", "url": "https://beta.invalid/mcp"},
    }
}


def _cfg_path(tmp_path: Path) -> Path:
    path = tmp_path / "cfg.json"
    path.write_text(json.dumps(_CONFIG), encoding="utf-8")
    return path


def _specs(tmp_path: Path):
    path = _cfg_path(tmp_path)
    return external_config.load_upstreams({external_config.CONFIG_ENV: str(path)})


def _write(tmp_path: Path, doc: object, name: str = "tasks.json") -> Path:
    path = tmp_path / name
    text = doc if isinstance(doc, str) else json.dumps(doc)
    path.write_text(text, encoding="utf-8")
    return path


def _task(task_id: str, expected: dict) -> dict:
    return {"id": task_id, "upstream": "alpha", "question": f"q {task_id}", "expected": expected}


def _valid() -> dict:
    return {
        "format_version": 1,
        "tasks": [
            _task("t1", {"kind": "exact", "value": {"total": 42, "currency": "SENTINEL-EXPECTED"}}),
            _task("t2", {"kind": "one_of", "values": ["open", "pending"]}),
            _task("t3", {"kind": "number_within", "value": 10.5, "tolerance": 0.5}),
        ],
    }


def _real(tmp_path: Path, expected: dict) -> RealTask:
    doc = {"format_version": 1, "tasks": [_task("x", expected)]}
    return load_task_file(_write(tmp_path, doc, "one.json"), _specs(tmp_path))[0]


def test_valid_file_loads_in_order(tmp_path: Path) -> None:
    tasks = load_task_file(_write(tmp_path, _valid()), _specs(tmp_path))
    assert [t.id for t in tasks] == ["t1", "t2", "t3"]
    assert [t.expected.kind for t in tasks] == [
        MatcherKind.EXACT,
        MatcherKind.ONE_OF,
        MatcherKind.NUMBER_WITHIN,
    ]
    assert all(isinstance(t, RealTask) and t.upstream == "alpha" for t in tasks)


def _mutate(fn):
    def apply() -> dict:
        doc = copy.deepcopy(_valid())
        fn(doc)
        return doc

    return apply


def _set(doc: dict, index: int, key: str, value: object) -> None:
    doc["tasks"][index][key] = value


_CASES = [
    ("expected_removed", _mutate(lambda d: d["tasks"][0].pop("expected")),
     TaskFileRefusal.MISSING_EXPECTED),
    ("kind_regex", _mutate(lambda d: _set(d, 0, "expected", {"kind": "regex", "value": "x"})),
     TaskFileRefusal.UNKNOWN_MATCHER),
    ("kind_absent", _mutate(lambda d: _set(d, 0, "expected", {"value": "x"})),
     TaskFileRefusal.UNKNOWN_MATCHER),
    ("tasks_empty", _mutate(lambda d: d.update(tasks=[])), TaskFileRefusal.EMPTY_TASK_LIST),
    ("id_repeated", _mutate(lambda d: _set(d, 2, "id", "t1")),
     TaskFileRefusal.DUPLICATE_TASK_ID),
    ("upstream_beta", _mutate(lambda d: _set(d, 1, "upstream", "beta")),
     TaskFileRefusal.UPSTREAM_NOT_CODE_RUNS_ALLOWED),
    ("upstream_gamma", _mutate(lambda d: _set(d, 1, "upstream", "gamma")),
     TaskFileRefusal.UPSTREAM_NOT_CODE_RUNS_ALLOWED),
    ("one_of_empty", _mutate(lambda d: _set(d, 1, "expected", {"kind": "one_of", "values": []})),
     TaskFileRefusal.INVALID_EXPECTED),
    ("tolerance_negative",
     _mutate(lambda d: d["tasks"][2]["expected"].update(tolerance=-1)),
     TaskFileRefusal.INVALID_EXPECTED),
    ("exact_extra_key", _mutate(lambda d: d["tasks"][0]["expected"].update(extra=1)),
     TaskFileRefusal.INVALID_EXPECTED),
    ("extra_top_key", _mutate(lambda d: d.update(extra=1)), TaskFileRefusal.INVALID),
    ("format_version_2", _mutate(lambda d: d.update(format_version=2)),
     TaskFileRefusal.INVALID),
    ("extra_task_key", _mutate(lambda d: _set(d, 0, "extra", 1)), TaskFileRefusal.INVALID),
]


@pytest.mark.parametrize(("name", "build", "reason"), _CASES, ids=[c[0] for c in _CASES])
def test_refusals(tmp_path: Path, name: str, build, reason: TaskFileRefusal) -> None:
    with pytest.raises(TaskFileError) as exc:
        load_task_file(_write(tmp_path, build()), _specs(tmp_path))
    assert exc.value.reason is reason


def test_non_json_refused(tmp_path: Path) -> None:
    with pytest.raises(TaskFileError) as exc:
        load_task_file(_write(tmp_path, "{not json"), _specs(tmp_path))
    assert exc.value.reason is TaskFileRefusal.NOT_JSON


def test_missing_path_refused(tmp_path: Path) -> None:
    with pytest.raises(TaskFileError) as exc:
        load_task_file(tmp_path / "absent.json", _specs(tmp_path))
    assert exc.value.reason is TaskFileRefusal.UNREADABLE


def test_error_and_repr_hold_no_value(tmp_path: Path) -> None:
    doc = _valid()
    doc["tasks"][0]["upstream"] = "beta"
    with pytest.raises(TaskFileError) as exc:
        load_task_file(_write(tmp_path, doc), _specs(tmp_path))
    assert str(exc.value) == exc.value.reason.value
    assert "SENTINEL-EXPECTED" not in str(exc.value)
    task = load_task_file(_write(tmp_path, _valid()), _specs(tmp_path))[0]
    assert "SENTINEL-EXPECTED" not in repr(task.expected)
    assert "SENTINEL-EXPECTED" not in repr(task)


def test_check_answer_matchers(tmp_path: Path) -> None:
    exact, one_of, within = load_task_file(_write(tmp_path, _valid()), _specs(tmp_path))
    assert check_answer(exact, {"currency": "SENTINEL-EXPECTED", "total": 42}) is AnswerResult.PASS
    assert check_answer(exact, {"currency": "SENTINEL-EXPECTED", "total": 43}) is AnswerResult.FAIL
    assert check_answer(exact, object()) is AnswerResult.FAIL
    one = _real(tmp_path, {"kind": "exact", "value": 1})
    assert check_answer(one, 1) is AnswerResult.PASS
    assert check_answer(one, True) is AnswerResult.FAIL
    assert check_answer(one, 1.0) is AnswerResult.FAIL
    assert check_answer(one_of, "pending") is AnswerResult.PASS
    assert check_answer(one_of, "closed") is AnswerResult.FAIL
    assert check_answer(within, 11.0) is AnswerResult.PASS
    assert check_answer(within, 11.01) is AnswerResult.FAIL
    assert check_answer(within, True) is AnswerResult.FAIL
    assert check_answer(within, "10.5") is AnswerResult.FAIL


def test_check_answer_logs_nothing(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    tasks = load_task_file(_write(tmp_path, _valid()), _specs(tmp_path))
    caplog.set_level(logging.DEBUG)
    results = [check_answer(t, "SENTINEL-OBSERVED") for t in tasks]
    assert caplog.records == []
    assert all(isinstance(r, AnswerResult) for r in results)


def _run(argv: list[str]) -> int | None:
    try:
        cli.main(argv)
    except SystemExit as exc:
        return exc.code  # type: ignore[return-value]
    return None


def _lines(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines() if line.strip()]


_CMD = "check-real-upstream-tasks"


def test_cli_not_configured(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    assert _run([_CMD, str(_write(tmp_path, _valid()))]) == 2
    assert "not_configured" in capsys.readouterr().err


def test_cli_validate_only(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv(external_config.CONFIG_ENV, str(_cfg_path(tmp_path)))
    assert _run([_CMD, str(_write(tmp_path, _valid()))]) is None
    lines = _lines(capsys.readouterr().out)
    assert len(lines) == 3
    assert all(set(line) == {"task", "upstream", "result"} for line in lines)
    assert all(line["result"] is None for line in lines)


def test_cli_answers(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv(external_config.CONFIG_ENV, str(_cfg_path(tmp_path)))
    tasks = str(_write(tmp_path, _valid()))
    good = {"t1": {"total": 42, "currency": "SENTINEL-EXPECTED"}, "t2": "open", "t3": 10.4}
    assert _run([_CMD, tasks, "--answers", str(_write(tmp_path, good, "a.json"))]) is None
    captured = capsys.readouterr()
    assert [line["result"] for line in _lines(captured.out)] == ["pass"] * 3
    assert "SENTINEL-EXPECTED" not in captured.out + captured.err

    bad = {"t1": "SENTINEL-OBSERVED", "t2": "open"}
    assert _run([_CMD, tasks, "--answers", str(_write(tmp_path, bad, "b.json"))]) == 1
    captured = capsys.readouterr()
    assert [line["result"] for line in _lines(captured.out)] == ["fail", "pass", "missing"]
    for sentinel in ("SENTINEL-EXPECTED", "SENTINEL-OBSERVED"):
        assert sentinel not in captured.out + captured.err


def test_cli_task_file_refusal(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv(external_config.CONFIG_ENV, str(_cfg_path(tmp_path)))
    doc = _valid()
    doc["tasks"][0]["upstream"] = "beta"
    assert _run([_CMD, str(_write(tmp_path, doc))]) == 2
    captured = capsys.readouterr()
    assert "real_task_upstream_not_code_runs_allowed" in captured.err
    assert "SENTINEL-EXPECTED" not in captured.out + captured.err


def test_cli_answers_unknown_task(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv(external_config.CONFIG_ENV, str(_cfg_path(tmp_path)))
    tasks = str(_write(tmp_path, _valid()))
    answers = _write(tmp_path, {"nope": "SENTINEL-OBSERVED"}, "a.json")
    assert _run([_CMD, tasks, "--answers", str(answers)]) == 2
    captured = capsys.readouterr()
    assert "real_task_answers_invalid" in captured.err
    assert "SENTINEL-OBSERVED" not in captured.out + captured.err


def test_parser_accepts_command() -> None:
    args = cli._build_parser().parse_args([_CMD, "x", "--answers", "y"])
    assert args.command == _CMD
    assert args.answers == "y"
