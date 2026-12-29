"""Hermetic tests of ``ad-mcp cs-compare-verdict``: two cs-compare-shaped report.json files
written under ``tmp_path`` are combined into one two-arm report. No model, network or
upstream is reached, and nothing is written outside ``tmp_path``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ad_mcp import cli, cs_task_replay

ANSWER = "SENTINEL-ANSWER-7731"
FACT = "SENTINEL-FACT-4410"


def _entry(task, *, status="answered", overall=True, tokens=100, invocations=1):
    return {
        "task": task,
        "status": status,
        "overall": overall,
        "input_tokens_total": tokens,
        "invocations": invocations,
        "answer_text": ANSWER,
        "failed_facts": {"k": FACT},
    }


def _write_reports(
    tmp_path: Path,
    direct_tasks=None,
    code_tasks=None,
    *,
    direct_outcome="completed",
    code_outcome="completed",
) -> tuple[Path, Path]:
    if direct_tasks is None:
        direct_tasks = [_entry("t1", tokens=400), _entry("t2", tokens=400), _entry("t3")]
    if code_tasks is None:
        code_tasks = [_entry("t1"), _entry("t2"), _entry("t3", tokens=50)]
    direct = tmp_path / "direct-report.json"
    code = tmp_path / "code-report.json"
    direct.write_text(
        json.dumps({"arm": "direct", "outcome": direct_outcome, "tasks": direct_tasks}),
        encoding="utf-8",
    )
    code.write_text(
        json.dumps({"arm": "code", "outcome": code_outcome, "tasks": code_tasks}),
        encoding="utf-8",
    )
    return direct, code


def _run(direct: Path, code: Path, out: Path, cap: str | None = "10") -> None:
    argv = ["cs-compare-verdict", str(direct), str(code), "--out", str(out)]
    if cap is not None:
        argv += ["--cap", cap]
    cli.main(argv)


def _refused(capsys, direct, code, out, cap="10") -> str:
    with pytest.raises(SystemExit) as excinfo:
        _run(direct, code, out, cap)
    assert excinfo.value.code == 2
    return capsys.readouterr().err


def test_writes_both_arms_per_task_and_verdict(tmp_path, capsys):
    direct, code = _write_reports(tmp_path)
    out = tmp_path / "verdict.json"
    _run(direct, code, out)
    report = json.loads(out.read_text(encoding="utf-8"))
    assert [t["task"] for t in report["tasks"]] == ["t1", "t2", "t3"]
    for task in report["tasks"]:
        assert task["direct"] is not None
        assert task["code_mode"] is not None
    assert report["compared_tasks"] == 3
    assert report["input_tokens"] == {"direct": 900, "code_mode": 250}
    assert report["model_calls"] == {"direct": 3, "code_mode": 3, "total": 6}
    assert report["verdict"] == "pass"
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"verdict": "pass"}


def test_report_holds_no_answer_or_fact_values(tmp_path):
    direct, code = _write_reports(tmp_path)
    out = tmp_path / "verdict.json"
    _run(direct, code, out)
    text = out.read_text(encoding="utf-8")
    assert ANSWER not in text
    assert FACT not in text


def test_out_inside_repository_exits_2_and_writes_nothing(tmp_path, capsys):
    direct, code = _write_reports(tmp_path)
    out = cs_task_replay._REPO_ROOT / "verdict-should-not-exist.json"
    err = _refused(capsys, direct, code, out)
    assert "ad-mcp: cs-compare-verdict: output_inside_repository" in err
    assert not out.exists()


@pytest.mark.parametrize("cap", [None, "0", "61"])
def test_cap_missing_or_out_of_range_exits_2(tmp_path, capsys, cap):
    direct, code = _write_reports(tmp_path)
    out = tmp_path / "verdict.json"
    err = _refused(capsys, direct, code, out, cap)
    assert "ad-mcp: cs-compare-verdict: cap_invalid" in err
    assert not out.exists()


def test_calls_over_cap_exits_2(tmp_path, capsys):
    direct, code = _write_reports(
        tmp_path,
        [_entry("t1", invocations=2), _entry("t2", invocations=1)],
        [_entry("t1", invocations=1), _entry("t2", invocations=1)],
    )
    out = tmp_path / "verdict.json"
    err = _refused(capsys, direct, code, out, "4")
    assert "ad-mcp: cs-compare-verdict: calls_over_cap" in err
    assert not out.exists()


def test_wrong_arm_or_unreadable_report_exits_2(tmp_path, capsys):
    direct, code = _write_reports(tmp_path)
    out = tmp_path / "verdict.json"
    not_json = tmp_path / "not-json.json"
    not_json.write_text("{not json", encoding="utf-8")
    cases = [
        (code, direct),
        (tmp_path / "missing.json", code),
        (direct, not_json),
    ]
    for direct_path, code_path in cases:
        err = _refused(capsys, direct_path, code_path, out)
        assert "ad-mcp: cs-compare-verdict: arm_report_invalid" in err
        assert not out.exists()


def test_existing_out_exits_2_and_is_unchanged(tmp_path, capsys):
    direct, code = _write_reports(tmp_path)
    out = tmp_path / "verdict.json"
    out.write_text("keep me\n", encoding="utf-8")
    err = _refused(capsys, direct, code, out)
    assert "ad-mcp: cs-compare-verdict: output_exists" in err
    assert out.read_text(encoding="utf-8") == "keep me\n"


def test_cap_reached_input_marks_stopped_and_partial(tmp_path):
    direct, code = _write_reports(
        tmp_path,
        code_tasks=[
            _entry("t1"),
            _entry("t2"),
            _entry("t3", status="not run", overall=None, tokens=None, invocations=0),
        ],
        code_outcome="cap_reached",
    )
    out = tmp_path / "verdict.json"
    _run(direct, code, out)
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["stopped_at_cap"] is True
    assert report["partial"] is True
    assert report["compared_tasks"] == 2
    assert report["tasks"][2]["code_mode"]["finished"] is False
