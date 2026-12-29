"""End-to-end: ``ad-mcp run-attended-code --need NEED PATH ...`` runs two or more needs in order.

Each need's bare code is wrapped fresh and run once on Monty against the declared upstreams,
under one fresh session id with task_id need-N; distinct needs are never reused, and the batch stops at the
first failed need. Each upstream is the existing stdio stub; only alpha is declared allowed for
code runs. Every test runs with the synthetic opt-in setting off and on, which must change
nothing. Hermetic: stdio pipes only, every path under tmp_path.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import pytest
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls, _repin, _setup

from ad_mcp import cli, code_wrap, record

_DECLARED = {"alpha": {"code_runs_allowed": True}}


def _fetch_code(*ns: int) -> str:
    """Code calling alpha/fetch once per n and returning the sum of the echoed n values."""
    lines = ["def run(tools, args):", "    total = 0"]
    for n in ns:
        lines.append(f'    total += tools.call("alpha/fetch", {{"n": {n}}})["structuredContent"]["n"]')
    lines.append("    return total")
    return "\n".join(lines) + "\n"


_BETA_CODE = (
    "def run(tools, args):\n"
    '    b = tools.call("beta/fetch", {"n": 2})\n'
    '    return b["structuredContent"]["n"]\n'
)


@pytest.fixture(params=["", "1"], ids=["opt_in_off", "opt_in_on"], autouse=True)
def opt_in(request, monkeypatch):
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", request.param)
    return request.param


def _write_needs(tmp_path: Path, needs: list[tuple[str, str]]) -> list[str]:
    argv: list[str] = []
    for i, (need, code) in enumerate(needs):
        path = tmp_path / f"code{i}.py"
        path.write_text(code, encoding="utf-8")
        argv += ["--need", need, str(path)]
    return argv


def _invoke(argv: list[str]) -> int:
    try:
        cli.main(argv)
    except SystemExit as exc:
        return int(exc.code)
    return 0


def _run(tmp_path: Path, needs: list[tuple[str, str]], *extra: str) -> tuple[int, Path]:
    rec = tmp_path / "r.jsonl"
    argv = ["run-attended-code", "--record", str(rec), *_write_needs(tmp_path, needs), *extra]
    return _invoke(argv), rec


def _lines(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def test_two_needs_share_one_session(tmp_path, monkeypatch, capsys):
    """Fails if two needs do not run in order under one fresh session with need-N task ids."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    code, rec = _run(tmp_path, [("first need", _fetch_code(1)), ("second need", _fetch_code(2, 3))])
    assert code == 0
    lines = _lines(capsys.readouterr().out)
    assert [line["outcome"] for line in lines] == ["completed", "completed"]
    assert [line["value"] for line in lines] == [1, 5]
    assert [line["need"] for line in lines] == ["first need", "second need"]
    session_ids = {line["session_id"] for line in lines}
    assert len(session_ids) == 1
    (session_id,) = session_ids
    assert session_id.startswith("session-")
    assert session_id != code_wrap.DEFAULT_SESSION_ID
    assert {e["session_id"] for e in record.read(rec)} == {session_id}
    generations = _events(rec, "generation")
    assert [(e["task_id"], e["detail"]["need"]) for e in generations] == [
        ("need-1", "first need"),
        ("need-2", "second need"),
    ]
    calls = _events(rec, "tool_call")
    assert len(calls) == 3
    assert Counter(e["task_id"] for e in calls) == {"need-1": 1, "need-2": 2}
    assert {e["outcome"] for e in calls} == {"ok"}
    assert _calls(root, "alpha").splitlines() == ["fetch"] * 3
    attempts = _events(rec, "attempt")
    assert len(attempts) == 2
    assert {e["code_origin"] for e in attempts} == {"model_written"}
    assert _events(rec, "refusal") == []
    assert _events(rec, "reuse_hit") == []


def test_single_need_writes_one_multi_need_events(tmp_path, monkeypatch, capsys):
    """Fails if the single-need path and the multi-need path write different events."""
    _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    first, second = ("first need", _fetch_code(1)), ("second need", _fetch_code(2))
    capsys.readouterr()

    one_rec = tmp_path / "one.jsonl"
    one_argv = ["run-attended-code", "--record", str(one_rec), *_write_needs(tmp_path, [first])]
    assert _invoke(one_argv) == 0
    one_out = capsys.readouterr().out

    two_rec = tmp_path / "two.jsonl"
    two_needs = _write_needs(tmp_path, [first, second])
    assert _invoke(["run-attended-code", "--record", str(two_rec), *two_needs]) == 0
    two_err = capsys.readouterr().err

    def projected(path: Path) -> list[dict]:
        events = []
        for event in record.read(path):
            kept = {
                key: value
                for key, value in event.items()
                if key not in {"event_id", "ts", "latency_ms", "session_id"}
            }
            if isinstance(kept.get("detail"), dict):
                kept["detail"] = {k: v for k, v in kept["detail"].items() if k != "execution_id"}
            # A tool call's provenance_ref repeats the random execution_id; mask only that id.
            ref = kept["provenance_ref"]
            if ref is not None:
                kept["provenance_ref"] = re.sub(r"^execution:[0-9a-f-]{36}$", "execution:ID", ref)
            events.append(kept)
        return events

    one_events = projected(one_rec)
    assert one_events == [e for e in projected(two_rec) if e["task_id"] == "need-1"]
    kinds = [e["kind"] for e in one_events]
    assert kinds == ["generation", "demand", "tool_call", "attempt", "result"]
    (session_id,) = {e["session_id"] for e in record.read(one_rec)}
    assert session_id.startswith("session-")
    (line,) = one_out.splitlines()
    assert set(json.loads(line)) == {"session_id", "need", "outcome", "value"}
    # The single run already kept the first code; only a single stated need reports that.
    assert "need_not_stored" not in two_err


def test_same_need_text_reruns_first_code(tmp_path, monkeypatch, capsys):
    """Fails if a repeated clean need text does not rerun its first code after one reuse_hit."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    code, rec = _run(tmp_path, [("same need", _fetch_code(1)), ("same need", _fetch_code(2))])
    assert code == 0
    assert [line["value"] for line in _lines(capsys.readouterr().out)] == [1, 1]
    assert [e["task_id"] for e in _events(rec, "generation")] == ["need-1"]
    assert [e["task_id"] for e in _events(rec, "reuse_hit")] == ["need-2"]
    assert _events(rec, "promotion") == []
    task_ids = [e["task_id"] for e in _events(rec, "attempt")]
    assert len(task_ids) == 2
    assert len(set(task_ids)) == 2
    assert _calls(root, "alpha").splitlines() == ["fetch", "fetch"]


def test_undeclared_upstream_need_refused_and_stops_batch(tmp_path, monkeypatch, capsys):
    """Fails if a need calling an undeclared upstream is sent, or later needs still run."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    needs = [("one", _fetch_code(1)), ("two", _BETA_CODE), ("three", _fetch_code(3))]
    code, rec = _run(tmp_path, needs)
    assert code == 1
    captured = capsys.readouterr()
    assert (
        "ad-mcp: run-attended-code: failed: code_run_upstream_not_declared" in captured.err
    )
    lines = _lines(captured.out)
    assert len(lines) == 2
    assert lines[0]["need"] == "one"
    assert lines[0]["outcome"] == "completed"
    assert lines[1]["need"] == "two"
    assert lines[1]["outcome"] == "failed"
    assert lines[1]["reason"] == "code_run_upstream_not_declared"
    (refusal,) = _events(rec, "refusal")
    assert refusal["task_id"] == "need-2"
    assert refusal["detail"]["pep"] == "upstream_code_run_gate"
    assert refusal["detail"]["tool"] == "beta/fetch"
    assert _calls(root, "beta") == ""
    assert not (root / "beta" / "pid").exists()
    assert [e["task_id"] for e in _events(rec, "generation")] == ["need-1", "need-2"]
    assert all(e["task_id"] != "need-3" for e in record.read(rec))


@pytest.mark.parametrize(
    ("shape", "reason"),
    [
        ("path_and_needs", "path_with_need"),
        ("nothing", "no_code"),
        ("needs_and_arg", "arg_with_need"),
    ],
)
def test_shape_refused(tmp_path, monkeypatch, capsys, shape, reason):
    """Fails if a malformed invocation is not refused before any record is written or call sent."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    rec = tmp_path / "r.jsonl"
    two = _write_needs(tmp_path, [("a", _fetch_code(1)), ("b", _fetch_code(2))])
    argv = ["run-attended-code", "--record", str(rec)]
    if shape == "path_and_needs":
        bare = tmp_path / "bare.py"
        bare.write_text(_fetch_code(1), encoding="utf-8")
        argv += [str(bare), *two]
    elif shape == "needs_and_arg":
        argv += [*two, "--arg=n=1"]
    assert _invoke(argv) == 2
    assert f"ad-mcp: run-attended-code: {reason}" in capsys.readouterr().err
    assert not rec.exists()
    assert _calls(root, "alpha") == ""


def test_unreadable_second_code_runs_nothing(tmp_path, monkeypatch, capsys):
    """Fails if any need runs before every need's code file has been read."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    rec = tmp_path / "r.jsonl"
    first = _write_needs(tmp_path, [("a", _fetch_code(1))])
    argv = ["run-attended-code", "--record", str(rec), *first]
    argv += ["--need", "b", str(tmp_path / "missing.py")]
    assert _invoke(argv) == 2
    assert "unreadable: code" in capsys.readouterr().err
    assert _calls(root, "alpha") == ""
    assert not rec.exists() or _events(rec, "generation") == []


def test_help_names_stop_on_first_failure(capsys):
    """Fails if the command help does not state the stop-on-first-failure policy."""
    with pytest.raises(SystemExit):
        cli.main(["run-attended-code", "--help"])
    assert "stops at the first need that fails" in " ".join(capsys.readouterr().out.split())
