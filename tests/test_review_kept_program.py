"""Hermetic tests for ``ad-mcp review-kept-program``.

Prompts are answered in a child process on a pseudo-terminal (tests/operator_terminal.py), or
in process with the reading functions patched. Keys, stores, pins and records are under
tmp_path and the upstreams are the local stdio stubs. Synthetic data only.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import operator_terminal
import pytest
from drift_harness import (
    baseline,
    description_changed,
    identity_changed,
    input_schema_changed,
    pins_path,
    tool_removed,
)
from test_kept_programs import _fetch_code, _invoke, _ready, _root, _run
from test_operator_key import _OTHER, _P, _rerun_argv, _rewrite
from test_run_attended_code import _DECLARED
from test_run_operation import _events

from ad_mcp import cli, contract, cs_task_replay, erase_records, operator_key

_COMMAND = "review-kept-program"
_HASH_PROMPT = "Last 6 characters of the code hash only (the passphrase is asked next): "
_PASS_PROMPT = "Operator key passphrase: "
_PROMPTS = [_HASH_PROMPT, _PASS_PROMPT]
_REFUSED = f"ad-mcp: {_COMMAND}: refused: "
_DONE = "is reviewed and runnable"
_SHA = contract.code_sha256(_fetch_code(1))
_TAIL = _SHA[-6:]


@pytest.fixture(autouse=True)
def _pinned(monkeypatch, tmp_path):
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")
    folder = tmp_path / "home" / "ad-mcp-records"
    monkeypatch.setattr(erase_records, "records_folder", lambda: folder)


def _default_record(tmp_path: Path) -> Path:
    return tmp_path / "home" / "ad-mcp-records" / "promotions.jsonl"


def _kept(tmp_path: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in _root(tmp_path).glob("*.json")}


def _keep(tmp_path: Path, monkeypatch, *numbers: int) -> dict[Path, bytes]:
    """Keep one program per number and make the operator key; return the kept files."""
    _ready(tmp_path, monkeypatch)
    for n in numbers:
        assert _run(tmp_path, _fetch_code(n)) == 0
    operator_key.create_pair(_P.encode())
    kept = _kept(tmp_path)
    assert len(kept) == len(numbers)
    return kept


def _assert_no_approval_file(tmp_path: Path) -> None:
    """No file outside the kept store holds a signed approval."""
    for path in tmp_path.rglob("*"):
        if path.is_file() and not path.is_relative_to(_root(tmp_path)):
            assert b'"signature"' not in path.read_bytes(), path


def _assert_nothing_promoted(tmp_path: Path, kept: dict[Path, bytes]) -> None:
    assert kept
    assert _kept(tmp_path) == kept
    assert list(tmp_path.rglob("promotions.jsonl")) == []
    _assert_no_approval_file(tmp_path)


def _review(tmp_path: Path, part: str, answers: list[str], *extra: str) -> tuple[int, str]:
    """Review at a pseudo-terminal, each answer typed at its own prompt."""
    argv = [_COMMAND, part, *extra]
    return operator_terminal.run(tmp_path, argv, answers, prompts=_PROMPTS[: len(answers)])


def _entry(tmp_path: Path) -> dict[str, Any]:
    (path,) = _root(tmp_path).glob(f"*{_SHA}*.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _answer_in_process(monkeypatch, on_hash=lambda: None, on_passphrase=lambda: None) -> None:
    """Answer both prompts correctly in process, calling a hook at each."""

    def ask(prompt: str) -> str:
        if prompt.startswith("Last 6"):
            on_hash()
            return _TAIL
        on_passphrase()
        return _P

    monkeypatch.setattr(operator_key, "require_terminal", lambda: None)
    monkeypatch.setattr(operator_key, "_ask", ask)


def test_help_lists_the_command_and_its_only_options(capsys):
    """Fails if the main help omits the command, or it gains or loses an option."""
    assert _invoke(["--help"]) == 0
    assert _COMMAND in capsys.readouterr().out
    (sub,) = [
        a for a in cli._build_parser()._actions if isinstance(a, argparse._SubParsersAction)
    ]
    options = {o for action in sub.choices[_COMMAND]._actions for o in action.option_strings}
    assert options == {"-h", "--help", "--record"}


def test_without_a_terminal_refused(tmp_path, monkeypatch):
    """Fails if the answers are taken from piped input or the environment."""
    kept = _keep(tmp_path, monkeypatch, 1)
    kwargs = operator_terminal.command(tmp_path, [_COMMAND, _SHA])
    kwargs["env"].update(AD_MCP_OPERATOR_PASSPHRASE=_P, AD_MCP_PASSPHRASE=_P)
    typed = f"{_TAIL}\n{_P}\n".encode()
    done = subprocess.run(**kwargs, input=typed, capture_output=True, timeout=60, check=False)
    assert done.returncode == 1
    assert f"{_REFUSED}not_a_terminal\n".encode() in done.stderr
    assert _P.encode() not in done.stdout + done.stderr
    _assert_nothing_promoted(tmp_path, kept)


@pytest.mark.parametrize(
    ("part", "reason"),
    [("no-such-part", "kept_not_found"), ("kept.get_", "kept_name_ambiguous")],
)
def test_part_must_match_exactly_one_program(tmp_path, monkeypatch, part, reason):
    """Fails if a part matching no program, or two, is reviewed or reaches a prompt."""
    kept = _keep(tmp_path, monkeypatch, 1, 2)
    code, shown = _review(tmp_path, part, [])
    assert code == 1
    assert f"{_REFUSED}{reason}\n" in shown
    assert _HASH_PROMPT not in shown
    assert _PASS_PROMPT not in shown
    _assert_nothing_promoted(tmp_path, kept)


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (input_schema_changed, "tool_not_confirmed: changed"),
        (tool_removed, "tool_not_confirmed: not_listed"),
        (description_changed, "code_run_pin_mismatch"),
        (identity_changed, "tool_not_confirmed: not_checked"),
    ],
    ids=["input_schema", "removed", "description", "identity"],
)
def test_unconfirmed_tool_refused_before_any_prompt(tmp_path, monkeypatch, mutate, reason):
    """Fails if a program whose tool changed or cannot be checked reaches a prompt."""
    stubs = baseline(tmp_path, monkeypatch, _DECLARED)
    assert _run(tmp_path, _fetch_code(1)) == 0
    operator_key.create_pair(_P.encode())
    kept = _kept(tmp_path)
    mutate(stubs, pins_path(tmp_path))
    code, shown = _review(tmp_path, _SHA, [])
    assert code == 1
    assert f'{_REFUSED}{reason}: "alpha/fetch"\n' in shown
    assert _HASH_PROMPT not in shown
    assert _PASS_PROMPT not in shown
    _assert_nothing_promoted(tmp_path, kept)


def test_wrong_hash_entry_refused_and_never_shown(tmp_path, monkeypatch):
    """Fails if a wrong entry at the hash prompt goes on to the passphrase, or is shown or
    stored anywhere, as a passphrase typed there by mistake would be."""
    kept = _keep(tmp_path, monkeypatch, 1)
    code, shown = _review(tmp_path, _SHA, [_OTHER])
    assert code == 1
    assert f"{_REFUSED}hash_tail_wrong\n" in shown
    assert _PASS_PROMPT not in shown
    assert _OTHER not in shown
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert _OTHER.encode() not in path.read_bytes(), path
    _assert_nothing_promoted(tmp_path, kept)


def test_review_takes_a_program_to_a_reviewed_run(tmp_path, monkeypatch, capsys):
    """Fails if a short unique part does not lead to a reviewed, runnable program, if a prompt
    comes before what is signed, if typed text is echoed, or if an approval file is left."""
    kept = _keep(tmp_path, monkeypatch, 1, 2)
    part = _SHA[:8]
    assert sum(part in path.name for path in kept) == 1
    code, shown = _review(tmp_path, part, [_TAIL, _P])
    assert code == 0, shown
    name = f"kept.get_{_SHA}"
    before, rest = shown.split(_HASH_PROMPT)
    between, after = rest.split(_PASS_PROMPT)
    assert _fetch_code(1) in before
    assert f'signing: "{name}" "1.0.0" code_sha256={_SHA}\n' in before
    assert before.endswith(f"last 6 characters of the code hash: {_TAIL}\n")
    assert _TAIL not in between
    assert _P not in shown
    assert f'"{name}" "1.0.0" {_DONE}\n' in after
    assert f"record: {_default_record(tmp_path)}\n" in after
    assert _entry(tmp_path)["trust_tier"] == "promoted_reviewed"
    (event,) = _events(_default_record(tmp_path), "promotion")
    assert event["outcome"] == "ok"
    _assert_no_approval_file(tmp_path)
    capsys.readouterr()
    assert _invoke(_rerun_argv(tmp_path, name)) == 0
    assert json.loads(capsys.readouterr().out) == 1


def test_given_record_takes_the_event(tmp_path, monkeypatch):
    """Fails if --record is ignored or the default record is written as well."""
    _keep(tmp_path, monkeypatch, 1)
    given = tmp_path / "given.jsonl"
    code, shown = _review(tmp_path, _SHA, [_TAIL, _P], "--record", str(given))
    assert code == 0, shown
    assert len(_events(given, "promotion")) == 1
    assert not _default_record(tmp_path).exists()


def test_wrong_passphrase_promotes_nothing(tmp_path, monkeypatch):
    """Fails if a wrong passphrase promotes, or the right one is taken from the environment."""
    kept = _keep(tmp_path, monkeypatch, 1)
    monkeypatch.setenv("AD_MCP_OPERATOR_PASSPHRASE", _P)
    monkeypatch.setenv("AD_MCP_PASSPHRASE", _P)
    code, shown = _review(tmp_path, _SHA, [_TAIL, _OTHER])
    assert code == 1
    assert f"{_REFUSED}passphrase_wrong\n" in shown
    assert _DONE not in shown
    assert _P not in shown
    assert _OTHER not in shown
    _assert_nothing_promoted(tmp_path, kept)


def test_minutes_cover_both_prompts(tmp_path, monkeypatch, capsys):
    """Fails if the printed minutes leave out the time spent at either prompt."""
    _keep(tmp_path, monkeypatch, 1)
    clock = [1000.0]

    def advance(seconds: float) -> None:
        clock[0] += seconds

    _answer_in_process(monkeypatch, lambda: advance(30), lambda: advance(155))
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    assert _invoke([_COMMAND, _SHA]) == 0
    out = capsys.readouterr().out
    assert "minutes from shown to passphrase accepted: 3\n" in out


def test_code_changed_during_the_prompt_refused(tmp_path, monkeypatch, capsys):
    """Fails if code swapped in while the passphrase is asked for gets promoted."""
    ((path, _),) = _keep(tmp_path, monkeypatch, 1).items()
    changed = []

    def swap() -> None:
        _rewrite(path, _fetch_code(2))
        changed.append(path.read_bytes())

    _answer_in_process(monkeypatch, on_passphrase=swap)
    assert _invoke([_COMMAND, _SHA]) == 1
    captured = capsys.readouterr()
    assert f"{_REFUSED}code_hash_mismatch\n" in captured.err
    assert _DONE not in captured.out
    assert _events(_default_record(tmp_path), "promotion") == []
    assert [path.read_bytes()] == changed


@pytest.mark.parametrize("given", [True, False], ids=["given", "default"])
def test_record_inside_repository_refused(tmp_path, monkeypatch, capsys, given):
    """Fails if a given or default record inside the repository is accepted."""
    kept = _keep(tmp_path, monkeypatch, 1)
    repo = tmp_path / ("repo" if given else "home")
    repo.mkdir(exist_ok=True)
    monkeypatch.setattr(cs_task_replay, "_REPO_ROOT", repo.resolve())
    _answer_in_process(monkeypatch)
    before = sorted(tmp_path.rglob("*"))
    extra = ["--record", str(repo / "given.jsonl")] if given else []
    capsys.readouterr()
    assert _invoke([_COMMAND, _SHA, *extra]) == 2
    captured = capsys.readouterr()
    assert captured.err == f"ad-mcp: {_COMMAND}: output_inside_repository\n"
    assert captured.out == ""
    assert sorted(tmp_path.rglob("*")) == before
    _assert_nothing_promoted(tmp_path, kept)
