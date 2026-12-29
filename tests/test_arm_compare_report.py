"""Hermetic tests of the pure two-arm comparison core ``ad_mcp.arm_compare_report``.

Every file written here is under ``tmp_path``; the one symlink is created in ``tmp_path``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import cs_task_replay
from ad_mcp.arm_compare_report import (
    ReportError,
    ReportRefusal,
    TaskRow,
    Verdict,
    build_report,
    check_output_path,
    parse_cap,
    rows_from_compare_report,
    validate_cap,
    verdict,
)


def _row(task="t1", finished=True, correct=True, input_tokens=100, model_calls=1):
    return TaskRow(
        task=task,
        finished=finished,
        correct=correct,
        input_tokens=input_tokens,
        model_calls=model_calls,
    )


def _entry(task, status="answered", overall=True, tokens=100, invocations=1, **extra):
    entry = {
        "task": task,
        "status": status,
        "overall": overall,
        "input_tokens_total": tokens,
        "invocations": invocations,
    }
    entry.update(extra)
    return entry


def test_verdict_pass_when_as_correct_and_more_than_twice_cheaper():
    direct = [_row("a", input_tokens=500), _row("b", input_tokens=500)]
    code = [_row("a", input_tokens=100), _row("b", input_tokens=100)]
    assert verdict(direct, code) is Verdict.PASS


def test_verdict_pass_at_exactly_twice_cheaper():
    assert verdict([_row(input_tokens=200)], [_row(input_tokens=100)]) is Verdict.PASS


def test_verdict_fail_below_twice_cheaper():
    assert verdict([_row(input_tokens=199)], [_row(input_tokens=100)]) is Verdict.FAIL


def test_verdict_fail_when_code_mode_fewer_correct():
    direct = [_row("a", input_tokens=1000), _row("b", input_tokens=1000)]
    code = [_row("a", input_tokens=10), _row("b", correct=False, input_tokens=10)]
    assert verdict(direct, code) is Verdict.FAIL


def test_verdict_sums_only_tasks_finished_in_both():
    direct = [_row("a", input_tokens=200), _row("b", input_tokens=10)]
    code = [
        _row("a", input_tokens=100),
        _row("b", finished=False, correct=False, input_tokens=10**9),
    ]
    assert verdict(direct, code) is Verdict.PASS
    report = build_report(direct, code, cap=10, stopped_at_cap=False)
    assert report["verdict"] == "pass"
    assert report["compared_tasks"] == 1
    assert report["partial"] is True
    assert report["input_tokens"] == {"direct": 200, "code_mode": 100}


def test_verdict_no_compared_tasks_when_none_finished_in_both():
    direct = [_row("a"), _row("b", finished=False)]
    code = [_row("a", finished=False), _row("b")]
    assert verdict(direct, code) is Verdict.NO_COMPARED_TASKS
    assert verdict([], []) is Verdict.NO_COMPARED_TASKS


def test_validate_cap_accepts_1_and_60_and_30():
    assert validate_cap(1) == 1
    assert validate_cap(60) == 60
    assert validate_cap(30) == 30


@pytest.mark.parametrize("cap", [0, -1, 61, True, 1.0, "5"])
def test_validate_cap_refuses(cap):
    with pytest.raises(ReportError) as excinfo:
        validate_cap(cap)
    assert excinfo.value.reason is ReportRefusal.CAP_INVALID


@pytest.mark.parametrize("raw", ["", "1e1", " 5", "٣", None, "0", "61"])
def test_parse_cap_refuses_non_digits(raw):
    with pytest.raises(ReportError) as excinfo:
        parse_cap(raw)
    assert excinfo.value.reason is ReportRefusal.CAP_INVALID


def test_parse_cap_accepts_ascii_digits():
    assert parse_cap("12") == 12


def test_build_report_refuses_calls_over_cap():
    direct = [_row("a", model_calls=3)]
    code = [_row("a", model_calls=2)]
    assert build_report(direct, code, cap=5, stopped_at_cap=False)["model_calls"]["total"] == 5
    with pytest.raises(ReportError) as excinfo:
        build_report(direct, code, cap=4, stopped_at_cap=False)
    assert excinfo.value.reason is ReportRefusal.CALLS_OVER_CAP


def test_build_report_refuses_duplicate_task_id():
    with pytest.raises(ReportError) as excinfo:
        build_report([_row("a"), _row("a")], [_row("a")], cap=10, stopped_at_cap=False)
    assert excinfo.value.reason is ReportRefusal.ROWS_INVALID
    with pytest.raises(ReportError) as excinfo:
        verdict([_row("a")], [_row("a"), _row("a")])
    assert excinfo.value.reason is ReportRefusal.ROWS_INVALID


@pytest.mark.parametrize(
    "kwargs",
    [
        {"input_tokens": -1},
        {"input_tokens": True},
        {"task": ""},
        {"model_calls": -1},
        {"finished": 1},
    ],
)
def test_task_row_refuses_bad_types(kwargs):
    with pytest.raises(ReportError) as excinfo:
        _row(**kwargs)
    assert excinfo.value.reason is ReportRefusal.ROWS_INVALID


def test_report_keys_exact():
    direct = [_row("a", model_calls=2), _row("b", model_calls=1)]
    code = [_row("a", input_tokens=40, model_calls=1), _row("c", model_calls=3)]
    report = json.loads(json.dumps(build_report(direct, code, cap=10, stopped_at_cap=False)))
    assert set(report) == {
        "cap",
        "stopped_at_cap",
        "model_calls",
        "tasks",
        "compared_tasks",
        "partial",
        "correct",
        "input_tokens",
        "verdict",
    }
    assert [t["task"] for t in report["tasks"]] == ["a", "b", "c"]
    arm_keys = {"finished", "correct", "input_tokens", "model_calls"}
    for task in report["tasks"]:
        assert set(task) == {"task", "direct", "code_mode"}
        for arm in ("direct", "code_mode"):
            if task[arm] is not None:
                assert set(task[arm]) == arm_keys
    assert report["tasks"][1]["code_mode"] is None
    assert report["tasks"][2]["direct"] is None
    calls = report["model_calls"]
    assert calls == {"direct": 3, "code_mode": 4, "total": 7}
    assert calls["total"] == calls["direct"] + calls["code_mode"]


def test_rows_from_compare_report_reads_only_counted_keys():
    answer = "SENTINEL-ANSWER-7731"
    fact = "SENTINEL-FACT-4410"
    direct_doc = {
        "arm": "direct",
        "outcome": "completed",
        "tasks": [
            _entry("a", tokens=300, answer_text=answer, failed_facts={"k": fact}),
            _entry("b", status="not run", overall=None, tokens=None, invocations=0),
        ],
    }
    code_doc = {
        "arm": "code",
        "outcome": "cap_reached",
        "tasks": [_entry("a", tokens=100, answer_text=answer, failed_facts={"k": fact})],
    }
    direct, direct_stopped = rows_from_compare_report(direct_doc, "direct")
    code, code_stopped = rows_from_compare_report(code_doc, "code")
    assert direct_stopped is False
    assert code_stopped is True
    assert direct[1].finished is False
    assert direct[1].input_tokens == 0
    report = build_report(direct, code, cap=10, stopped_at_cap=direct_stopped or code_stopped)
    text = json.dumps(report)
    assert answer not in text
    assert fact not in text
    assert report["partial"] is True
    with pytest.raises(ReportError) as excinfo:
        rows_from_compare_report(direct_doc, "code")
    assert excinfo.value.reason is ReportRefusal.ARM_REPORT_INVALID


@pytest.mark.parametrize(
    "doc",
    [
        [],
        {"arm": "direct", "outcome": "completed", "tasks": {}},
        {"arm": "direct", "outcome": "aborted", "tasks": []},
        {"arm": "direct", "outcome": "completed", "tasks": ["x"]},
        {"arm": "direct", "outcome": "completed", "tasks": [{"task": "a"}]},
        {"arm": "direct", "outcome": "completed", "tasks": [_entry("a", tokens=-5)]},
        {"arm": "direct", "outcome": "completed", "tasks": [_entry("", tokens=5)]},
    ],
)
def test_rows_from_compare_report_refuses_malformed(doc):
    with pytest.raises(ReportError) as excinfo:
        rows_from_compare_report(doc, "direct")
    assert excinfo.value.reason is ReportRefusal.ARM_REPORT_INVALID


def test_check_output_path_refuses_inside_repository():
    with pytest.raises(ReportError) as excinfo:
        check_output_path(cs_task_replay._REPO_ROOT / "x.json")
    assert excinfo.value.reason is ReportRefusal.OUTPUT_INSIDE_REPOSITORY


def test_check_output_path_refuses_relative_path_inside(monkeypatch):
    monkeypatch.chdir(cs_task_replay._REPO_ROOT)
    with pytest.raises(ReportError) as excinfo:
        check_output_path(Path("sub/report.json"))
    assert excinfo.value.reason is ReportRefusal.OUTPUT_INSIDE_REPOSITORY


def test_check_output_path_refuses_symlink_into_repository(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(cs_task_replay._REPO_ROOT, target_is_directory=True)
    with pytest.raises(ReportError) as excinfo:
        check_output_path(link / "r.json")
    assert excinfo.value.reason is ReportRefusal.OUTPUT_INSIDE_REPOSITORY


def test_check_output_path_accepts_tmp_path(tmp_path):
    target = tmp_path / "report.json"
    assert check_output_path(target) == target.resolve()
    assert not target.exists()
    target.write_text("{}", encoding="utf-8")
    with pytest.raises(ReportError) as excinfo:
        check_output_path(target)
    assert excinfo.value.reason is ReportRefusal.OUTPUT_EXISTS
