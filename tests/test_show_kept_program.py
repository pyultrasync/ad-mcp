"""``ad-mcp show-kept-program``: one kept program's code, kept and current pins and run count.

The upstream is the stdio stub that drift_harness writes under tmp_path; the kept store and the
records folder are under ``tmp_path / "home"``. Hermetic: stdio pipes only, synthetic data only.
"""

from __future__ import annotations

import json
from pathlib import Path

import drift_harness
import pytest
from test_e2e_serve_stdio_upstreams import SCHEMA
from test_kept_programs import _fetch_code, _invoke, _root, _run
from test_run_attended_code import _DECLARED

from ad_mcp import contract, erase_records, external_admission, external_config, kept_programs
from ad_mcp import record as execution_record

PIN = external_admission.listed_schema_sha256(SCHEMA)
CODE = _fetch_code(1)
SHA = contract.code_sha256(CODE)
NAME = kept_programs.kept_name(SHA)
VERSION = kept_programs.VERSION
OTHER_SHA = "0" * 64


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "home" / "ad-mcp-records"
    monkeypatch.setattr(erase_records, "records_folder", lambda: path)
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")
    return path


@pytest.fixture
def stubs(tmp_path, monkeypatch, capsys) -> Path:
    root = drift_harness.baseline(tmp_path, monkeypatch, _DECLARED)
    assert _run(tmp_path, CODE) == 0
    capsys.readouterr()
    return root


def _event(path: Path, sha: str = SHA, kind: str = "attempt", outcome: str = "ok") -> None:
    event = execution_record.make_event(
        kind=kind,
        session_id="s",
        task_id="t",
        caller="local",
        provenance_ref="synthetic-author",
        operation={
            "name": kept_programs.kept_name(sha),
            "version": VERSION,
            "code_sha256": sha,
        },
        attempt_no=1,
        attempt_kind="first",
        outcome=outcome,
    )
    execution_record.append(path, event)


def _show(capsys, *records: Path, name: str = NAME) -> str:
    """Run the command, require exit 0 and return its stdout."""
    argv = ["show-kept-program", name, VERSION]
    for path in records:
        argv += ["--record", str(path)]
    assert _invoke(argv) == 0
    return capsys.readouterr().out


def _tool_line(status: str, current: str, kept: str = PIN, reason: str = "") -> str:
    return f"tool: alpha/fetch status={status} kept_pin={kept} current_pin={current}{reason}"


def test_shows_code_pins_and_exact_run_count(tmp_path, stubs, folder, capsys):
    """Fails if the code, a pin or the exact count of matching attempts is not shown."""
    path = folder / "a" / "record.jsonl"
    _event(path)
    _event(path, outcome="error")
    _event(path, sha=OTHER_SHA)
    _event(path, kind="result")
    out = _show(capsys, tmp_path / "r.jsonl")
    assert out.endswith("\ncode:\n" + CODE + "\n")
    lines = out.split("\n")
    assert _tool_line("unchanged", PIN) in lines
    assert "runs: 3" in lines
    assert "record_files_read: 2" in lines
    assert "record_files_not_read: 0" in lines
    assert "record_lines_not_read: 0" in lines
    assert (
        "runs_coverage: runs recorded elsewhere or already erased are not counted, "
        "so this is not a lifetime total"
    ) in lines


def test_changed_pin_shows_both_and_marks_the_tool(tmp_path, stubs, capsys):
    """Fails if a changed input schema is not marked with both the kept and the current pin."""
    drift_harness.input_schema_changed(stubs, drift_harness.pins_path(tmp_path))
    listed = drift_harness.listing()[drift_harness.UPSTREAM][drift_harness.TOOL]
    now = external_admission.listed_schema_sha256(listed.input_schema)
    assert now != PIN
    assert _tool_line("changed", now) in _show(capsys).split("\n")


def test_removed_tool_is_not_listed(tmp_path, stubs, capsys):
    """Fails if a tool its upstream no longer lists is not marked, or loses its kept pin."""
    drift_harness.tool_removed(stubs, drift_harness.pins_path(tmp_path))
    assert _tool_line("not_listed", "not_listed") in _show(capsys).split("\n")


@pytest.mark.parametrize("changed", [False, True], ids=["unchanged", "changed"])
def test_changes_no_file(tmp_path, stubs, folder, capsys, changed):
    """Fails if the command writes a store, record or pin file, or calls a tool."""
    pins = drift_harness.pins_path(tmp_path)
    rec = tmp_path / "r.jsonl"
    _event(folder / "record.jsonl")
    if changed:
        drift_harness.input_schema_changed(stubs, pins)

    def state():
        home = {}
        for path in sorted((tmp_path / "home").rglob("*")):
            if path.is_file():
                stat = path.stat()
                home[path] = (path.read_bytes(), stat.st_mode, stat.st_mtime_ns)
        return home, rec.read_bytes(), pins.read_bytes()

    before = state()
    assert _root(tmp_path) / f"{NAME}@{VERSION}.json" in before[0]
    assert folder / "record.jsonl" in before[0]
    out = _show(capsys, rec)
    assert f"status={'changed' if changed else 'unchanged'} " in out
    assert state() == before
    calls = stubs / drift_harness.UPSTREAM / "calls.log"
    assert calls.read_text(encoding="utf-8") == "fetch\n"


def test_unknown_program(tmp_path, capsys):
    """Fails if an unknown program exits 0, prints a report, is not named or creates a folder."""
    name = "kept.get_" + OTHER_SHA
    assert _invoke(["show-kept-program", name, VERSION]) != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "kept_not_found" in captured.err
    assert name in captured.err
    assert not (tmp_path / "home").exists()


def test_no_record_read_is_not_zero(stubs, folder, capsys):
    """Fails if reading no record file is shown as a count, or creates the records folder."""
    assert "runs: not counted: no record files read" in _show(capsys).split("\n")
    assert not folder.exists()


def test_zero_only_when_a_record_was_read(stubs, folder, capsys):
    """Fails if a record that holds only another program's attempt does not give zero runs."""
    _event(folder / "record.jsonl", sha=OTHER_SHA)
    lines = _show(capsys).split("\n")
    assert "runs: 0" in lines
    assert "record_files_read: 1" in lines


def test_file_under_folder_and_named_is_read_once(tmp_path, stubs, folder, capsys):
    """Fails if one record file reached by three paths is counted more than once."""
    path = folder / "record.jsonl"
    _event(path)
    link = tmp_path / "link.jsonl"
    link.symlink_to(path)
    lines = _show(capsys, path, link).split("\n")
    assert "runs: 1" in lines
    assert "record_files_read: 1" in lines


def test_unreadable_records_are_reported(tmp_path, stubs, folder, capsys):
    """Fails if a file or line that could not be read is not reported, or is created."""
    path = folder / "record.jsonl"
    _event(path)
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"torn\n[]\n')
    binary = folder / "bytes.bin"
    binary.write_bytes(b"\xff\xfe")
    store = folder / "store.json"
    store.write_text(json.dumps({"code_sha256": SHA}, indent=2), encoding="utf-8")
    missing = tmp_path / "missing.jsonl"
    lines = _show(capsys, missing).split("\n")
    assert "runs: 1" in lines
    assert "record_files_read: 1" in lines
    assert "record_files_not_read: 3" in lines
    assert "record_lines_not_read: 2" in lines
    assert sorted(line for line in lines if line.startswith("record_not_read: ")) == sorted(
        [
            f"record_not_read: {missing}: missing",
            f"record_not_read: {binary}: unreadable",
            f"record_not_read: {store}: not_an_execution_record",
        ]
    )
    assert not missing.exists()


def _unconfigured(tmp_path: Path, root: Path, monkeypatch) -> None:
    monkeypatch.delenv(external_config.CONFIG_ENV)


def _identity(tmp_path: Path, root: Path, monkeypatch) -> None:
    drift_harness.identity_changed(root, drift_harness.pins_path(tmp_path))


def _unreachable(tmp_path: Path, root: Path, monkeypatch) -> None:
    # Without a pin file there is no recorded identity for the changed command to differ from.
    monkeypatch.delenv("AD_MCP_TOOL_PIN_PATH")
    config = tmp_path / "external-server.json"
    doc = json.loads(config.read_text(encoding="utf-8"))
    doc["servers"][drift_harness.UPSTREAM]["command"] = str(tmp_path / "no-such-command")
    config.write_text(json.dumps(doc), encoding="utf-8")


@pytest.mark.parametrize(
    ("break_it", "reason"),
    [
        (_unconfigured, "not_configured"),
        (_identity, "discovered_identity_changed"),
        (_unreachable, "transport_failed:stdio_spawn_failed"),
    ],
    ids=["unconfigured", "identity", "unreachable"],
)
def test_unchecked_pins_still_show_the_program(
    tmp_path, stubs, monkeypatch, capsys, break_it, reason
):
    """Fails if an upstream that cannot be checked hides the program, its reason, or is opened."""
    break_it(tmp_path, stubs, monkeypatch)
    pid = stubs / drift_harness.UPSTREAM / "pid"
    pid.unlink()
    out = _show(capsys, tmp_path / "r.jsonl")
    lines = out.split("\n")
    assert _tool_line("not_checked", "not_checked", reason=f" reason={reason}") in lines
    assert "runs: 1" in lines
    assert out.endswith("\ncode:\n" + CODE + "\n")
    assert not pid.exists()


def test_control_characters_are_escaped(tmp_path, monkeypatch, capsys):
    """Fails if stored text can act on the terminal or imitate a line of the report."""
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)
    # Built with chr: ruff PLE2502 refuses the bidirectional character as a literal.
    escape, override = chr(27), chr(0x202E)
    code = f"def run(tools, args):\n    return '{escape}[2J{override}'\n"
    sha = contract.code_sha256(code)
    operation = {"trust_tier": "generated_unreviewed", "code_sha256": sha, "code": code}
    kept_programs.keep(_root(tmp_path), operation, ["alpha/fetch"], "a need\nruns: 9")
    out = _show(capsys, name=kept_programs.kept_name(sha))
    assert escape not in out
    assert override not in out
    lines = out.splitlines()
    assert lines[-2] == "code_json:"
    assert json.loads(lines[-1]) == code
    assert "runs: 9" not in lines
    expected = _tool_line(
        "not_checked", "not_checked", kept="not_recorded", reason=" reason=not_configured"
    )
    assert expected in lines
