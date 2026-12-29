"""Hermetic tests for ``ad-mcp write-kept-program-summary`` (ad_mcp.kept_program_summary).

Each test drives the command through ``cli.main``. Hand-made events go through ``record.append``.
No network; stdio stubs only; every path under tmp_path; synthetic data only.
"""

from __future__ import annotations

import ast
import json
import socket
import stat
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from reviewed_signing import signed_approval, trust_public_key
from test_agent_approval import _keys, _promote
from test_kept_program_served_run import _ready, _seed
from test_kept_programs import _fetch_code, _invoke, _root
from test_run_operation_named_upstreams import _setup

from ad_mcp import (
    contract,
    cs_task_replay,
    erase_records,
    external_config,
    gateway,
    kept_approval,
    kept_program_summary,
    kept_programs,
    list_upstream_tools,
    record,
    runner,
)

_REPO = Path(__file__).resolve().parents[1]
_SCHEMA = json.loads(
    (_REPO / "src/ad_mcp/schemas/kept_program_summary.schema.json").read_text(encoding="utf-8")
)
_VALIDATOR = jsonschema.Draft202012Validator(_SCHEMA)
_EXAMPLE = (_REPO / "examples/kept_program_summary.json").read_text(encoding="utf-8")
_EXAMPLE_RECORD_PATH = "/path/to/record.jsonl"
_VERSION = kept_programs.VERSION
_OUTCOMES = ("ok", "error", "timeout", "cancelled", "refused")
_PROGRAM_KEYS = {
    "name",
    "version",
    "code_hash_last6",
    "need",
    "trust_tier",
    "tools",
    "review_state",
    "approval_refusal",
    "approval_key_kind",
    "attempts",
    "distinct_callers",
}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(
        erase_records, "records_folder", lambda: tmp_path / "home" / "ad-mcp-records"
    )
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)


def _event(rec: Path, kind: str, **fields: Any) -> None:
    base = {"session_id": "s1", "task_id": "t1", "caller": "local", "provenance_ref": "author-1"}
    record.append(rec, record.make_event(kind=kind, **{**base, **fields}))


def _identity(name: str) -> dict[str, str]:
    sha = name.removeprefix(kept_programs.NAME_PREFIX)
    return {"name": name, "version": _VERSION, "code_sha256": sha}


def _file(tmp_path: Path, name: str) -> Path:
    return _root(tmp_path) / f"{name}@{_VERSION}.json"


def _alter_code(tmp_path: Path, name: str) -> None:
    doc = json.loads(_file(tmp_path, name).read_text(encoding="utf-8"))
    doc["operation"]["code"] += "# altered\n"
    _file(tmp_path, name).write_text(json.dumps(doc), encoding="utf-8")


def _write(rec: Path, out: Path) -> int:
    return _invoke(["write-kept-program-summary", "--record", str(rec), "--out", str(out)])


def _summary(tmp_path: Path, rec: Path) -> dict[str, Any]:
    """The document the command writes, checked against the committed schema."""
    folder = tmp_path / "summary-out"
    folder.mkdir(exist_ok=True)
    out = folder / "summary.json"
    assert _write(rec, out) == 0
    document = json.loads(out.read_text(encoding="utf-8"))
    _VALIDATOR.validate(document)
    return document


def _snapshot(*folders: Path) -> dict[str, bytes | None]:
    """Every path under ``folders``: a file's bytes, or None for a folder."""
    paths = [p for folder in folders for p in folder.rglob("*")]
    return {str(p): p.read_bytes() if p.is_file() else None for p in paths}


def test_writes_owner_only_file_and_replaces_a_wider_one(tmp_path, capsys):
    """Fails if the file is wider than 0600, is not replaced whole or leaves a temporary file."""
    folder = tmp_path / "out"
    folder.mkdir()
    out = folder / "summary.json"
    rec = tmp_path / "r.jsonl"
    assert _write(rec, out) == 0
    assert capsys.readouterr().out == f"summary: {out.resolve()}\n"
    assert json.loads(out.read_text(encoding="utf-8"))["upstream_config"] == "not_configured"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    out.write_text("old", encoding="utf-8")
    out.chmod(0o644)
    assert _write(rec, out) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["programs"] == []
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert list(folder.iterdir()) == [out]


def test_program_fields_match_the_store(tmp_path):
    """Fails if a program field differs from the store, or a field is added or dropped."""
    _seed(tmp_path, _fetch_code(1))
    code = _fetch_code(2)
    operation = {
        "code": code,
        "code_sha256": contract.code_sha256(code),
        "trust_tier": "generated_unreviewed",
    }
    tools = ["alpha/other", "alpha/fetch"]
    assert kept_programs.keep(_root(tmp_path), operation, tools, "widgets of the depot")
    programs = _summary(tmp_path, tmp_path / "r.jsonl")["programs"]
    assert len(programs) == 2
    assert {p["need"] for p in programs} == {None, "widgets of the depot"}
    for program in programs:
        stored = json.loads(_file(tmp_path, program["name"]).read_text(encoding="utf-8"))
        assert set(program) == _PROGRAM_KEYS
        for field in ("name", "version", "need", "trust_tier"):
            assert program[field] == stored[field]
        assert program["tools"] == stored["called_tools"]
        assert program["code_hash_last6"] == stored["code_sha256"][-6:]
        rest = {k: v for k, v in program.items() if k != "name"}
        assert stored["code_sha256"] not in json.dumps(rest)


@pytest.mark.parametrize("kind", ["operator", "agent"])
def test_review_states(tmp_path, monkeypatch, kind):
    """Fails if a review state, its refusal reason or its key kind is wrong."""
    _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _fetch_code(1), reviewed=False)
    approval = dict(zip(("operator", "agent"), _keys(tmp_path, name), strict=True))[kind]

    def review() -> tuple[Any, ...]:
        document = _summary(tmp_path, tmp_path / "r.jsonl")
        (program,) = document["programs"]
        fields = ("review_state", "approval_refusal", "approval_key_kind")
        return (document["upstream_config"], *(program[f] for f in fields))

    assert review() == ("loaded", "not reviewed", None, None)
    assert _promote(tmp_path, name, approval) == 0
    assert review() == ("loaded", "reviewed", None, kind)
    not_accepted = "reviewed but approval not accepted"
    if kind == "operator":
        trust_public_key(signed_approval(_identity(name), tmp_path / "other")[1])
        assert review() == ("loaded", not_accepted, "signature_invalid", None)
    else:
        monkeypatch.delenv(external_config.CONFIG_ENV)
        reason = "agent_approval_tool_not_read_only"
        assert review() == ("not_configured", not_accepted, reason, None)


def test_altered_reviewed_code_is_not_accepted(tmp_path):
    """Fails if a reviewed program whose code was changed is still shown as reviewed."""
    name = _seed(tmp_path, _fetch_code(1))
    _alter_code(tmp_path, name)
    (program,) = _summary(tmp_path, tmp_path / "r.jsonl")["programs"]
    assert program["review_state"] == "reviewed but approval not accepted"
    assert program["approval_refusal"] == "code_hash_mismatch"
    assert program["approval_key_kind"] is None


def test_counts_equal_an_independent_count(tmp_path):
    """Fails if an attempt, caller or refusal count differs from a recount of the raw lines."""
    first = _seed(tmp_path, _fetch_code(1), reviewed=False)
    second = _seed(tmp_path, _fetch_code(2), reviewed=False)
    unknown = kept_programs.kept_name("0" * 64)
    rec = tmp_path / "r.jsonl"
    attempts = [(first, outcome, "caller-a") for outcome in (*_OUTCOMES, "ok", None)]
    attempts += [(first, "ok", "caller-b"), (second, "error", "caller-c"), (unknown, "ok", "x")]
    for name, outcome, caller in attempts:
        _event(rec, "attempt", operation=_identity(name), outcome=outcome, caller=caller)
    detail = {"args": {"n": 41}, "result": {"rows": [1, 2]}}
    for name, reason in [
        (first, "invalid_args"),
        (first, "invalid_args"),
        (second, "invalid_args"),
        (second, "deadline_passed"),
        (None, "deadline_passed"),
    ]:
        operation = None if name is None else _identity(name)
        _event(rec, "refusal", operation=operation, error_type=reason, detail=detail)
    _event(rec, "result", operation=_identity(first), outcome="ok", caller="caller-z")

    outcomes: dict[str, Counter[str]] = {n: Counter() for n in (first, second, unknown)}
    callers: dict[str, set[str]] = {n: set() for n in outcomes}
    refusals: Counter[tuple[str, str | None]] = Counter()
    lines = rec.read_text(encoding="utf-8").splitlines()
    for event in map(json.loads, lines):
        name = event["operation"]["name"] if event["operation"] else None
        if event["kind"] == "attempt":
            outcomes[name][event["outcome"] or "not_recorded"] += 1
            callers[name].add(event["caller"])
        elif event["kind"] == "refusal":
            refusals[event["error_type"], name] += 1

    document = _summary(tmp_path, rec)
    assert document["record"]["events_read"] == len(lines)
    assert document["record"]["status"] == "read"
    assert {p["name"] for p in document["programs"]} == {first, second}
    for program in document["programs"]:
        name = program["name"]
        assert program["attempts"] == {**dict.fromkeys(_OUTCOMES, 0), **outcomes[name]}
        assert program["distinct_callers"] == len(callers[name])
    found = {(r["reason"], r["program"]): r["count"] for r in document["refusals"]}
    assert len(found) == len(document["refusals"])
    assert found == dict(refusals)


def test_refusal_names_a_program_only_when_the_event_does(tmp_path):
    """Fails if a refusal is not tied to the program its event identifies, or is tied by a guess."""
    name = _seed(tmp_path, _fetch_code(1), reviewed=False)
    damaged = _seed(tmp_path, _fetch_code(2), reviewed=False)
    _alter_code(tmp_path, damaged)
    rec = tmp_path / "promo.jsonl"  # the record _promote writes
    with pytest.raises(kept_programs.KeptRunRefused):
        kept_programs.run_reviewed(rec, name, _VERSION, {})
    assert _promote(tmp_path, name, {}) == 1
    # A program that cannot be loaded is refused with no operation on the event.
    assert _promote(tmp_path, damaged, {}) == 1
    _event(rec, "refusal", operation=_identity(name), error_type="invalid_args")
    session = kept_programs.RUN_SESSION
    _event(rec, "refusal", session_id=session, task_id="kept-rerun", error_type="deadline_passed")
    task = f"run-kept:{name}@{_VERSION}"
    _event(rec, "refusal", session_id="other", task_id=task, error_type="result_too_large")
    refusals = _summary(tmp_path, rec)["refusals"]
    assert {(r["reason"], r["program"], r["count"]) for r in refusals} == {
        ("kept_not_reviewed", name, 1),
        ("trusted_key_unreadable", name, 1),
        ("kept_bad_entry", damaged, 1),
        ("invalid_args", name, 1),
        ("deadline_passed", None, 1),
        ("result_too_large", None, 1),
    }


def test_nothing_planted_reaches_the_file(tmp_path):
    """Fails if a value, caller, code literal, secret, free text or signature is written out."""
    name = _seed(tmp_path, 'def run(tools, args):\n    return "PLANTED-LITERAL"\n')
    signature = json.loads(_file(tmp_path, name).read_text(encoding="utf-8"))["approval"][
        "signature"
    ]
    rec = tmp_path / "r.jsonl"
    detail = {"args": "PLANTED-ARG", "result": "PLANTED-RESULT", "token": "PLANTED-SECRET"}
    common = {"operation": _identity(name), "caller": "PLANTED-CALLER", "detail": detail}
    _event(rec, "attempt", outcome="ok", **common)
    _event(rec, "refusal", error_type="PLANTED-REASON of free text", **common)
    document = _summary(tmp_path, rec)
    text = (tmp_path / "summary-out" / "summary.json").read_text(encoding="utf-8")
    assert "PLANTED" not in text
    assert signature not in text
    assert document["programs"][0]["attempts"]["ok"] == 1
    assert document["refusals"] == [{"reason": "unrecognised_reason", "program": name, "count": 1}]


def test_unreadable_lines_are_counted(tmp_path):
    """Fails if a damaged line stops the run, is not counted or hides a valid event."""
    name = _seed(tmp_path, _fetch_code(1), reviewed=False)
    rec = tmp_path / "r.jsonl"
    _event(rec, "attempt", operation=_identity(name), outcome="ok")
    line = rec.read_bytes().rstrip(b"\n")
    not_utf8 = line.replace(b'"local"', b'"\xff"')
    assert not_utf8 != line
    with rec.open("ab") as handle:
        handle.write(b"\n".join([line[:40], not_utf8, b"[1, 2]", b'{"kind": "attempt"}', b""]))
    _event(rec, "attempt", operation=_identity(name), outcome="error")
    document = _summary(tmp_path, rec)
    assert document["record"]["lines_unreadable"] == 4
    assert document["record"]["events_read"] == 2
    assert document["record"]["path"] == str(rec)
    attempts = document["programs"][0]["attempts"]
    assert attempts == {**dict.fromkeys(_OUTCOMES, 0), "ok": 1, "error": 1}


@pytest.mark.parametrize("status", ["missing", "no_events", "unreadable"])
def test_no_event_read_is_not_zero(tmp_path, status):
    """Fails if a record that gave no event is shown as a count of 0 or is created."""
    _seed(tmp_path, _fetch_code(1), reviewed=False)
    rec = tmp_path / "r.jsonl"
    if status == "no_events":
        rec.touch()
    elif status == "unreadable":
        rec.mkdir()
    document = _summary(tmp_path, rec)
    assert document["record"]["status"] == status
    (program,) = document["programs"]
    assert program["attempts"] is None
    assert program["distinct_callers"] is None
    assert document["refusals"] is None
    assert rec.exists() is (status != "missing")


def test_changes_no_input(tmp_path):
    """Fails if the run changes, adds or removes a file in a folder it reads."""
    name = _seed(tmp_path, _fetch_code(1))
    rec = tmp_path / "records" / "r.jsonl"
    _event(rec, "attempt", operation=_identity(name), outcome="ok")
    folders = (_root(tmp_path), kept_approval.trusted_key_path().parent, rec.parent)
    before = _snapshot(*folders)
    assert len(before) == 3
    _summary(tmp_path, rec)
    assert _snapshot(*folders) == before


def test_opens_nothing(tmp_path, monkeypatch):
    """Fails if the run starts a process, uses a socket or opens an upstream."""
    missing = {"code_runs_allowed": True, "command": str(tmp_path / "no-such-command")}
    _setup(tmp_path, monkeypatch, {name: missing for name in ("alpha", "beta", "gamma")})
    _seed(tmp_path, _fetch_code(1))

    def refuse(*args, **kwargs):
        raise AssertionError("the summary opened something")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(socket.socket, "bind", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(list_upstream_tools, "open_spec", refuse)
    document = _summary(tmp_path, tmp_path / "r.jsonl")
    assert document["upstream_config"] == "loaded"
    assert document["programs"][0]["review_state"] == "reviewed"


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("record", "output_is_an_input"),
        ("record_symlink", "output_is_an_input"),
        ("kept_store", "output_is_an_input"),
        ("trusted_key", "output_is_an_input"),
        ("records_folder", "output_is_an_input"),
        ("missing_parent", "output_unwritable"),
        ("repository", "output_inside_repository"),
    ],
)
def test_refused_output_paths(tmp_path, monkeypatch, capsys, case, reason):
    """Fails if an output path that would harm an input or cannot be written is accepted."""
    name = _seed(tmp_path, _fetch_code(1))
    rec = tmp_path / "r.jsonl"
    _event(rec, "attempt", operation=_identity(name), outcome="ok")
    link = tmp_path / "link.json"
    link.symlink_to(rec)
    erase_records.records_folder().mkdir(parents=True)
    repository = tmp_path / "stand-in-repository"
    repository.mkdir()
    monkeypatch.setattr(cs_task_replay, "_REPO_ROOT", repository.resolve())
    out = {
        "record": rec,
        "record_symlink": link,
        "kept_store": _root(tmp_path) / "new.json",
        "trusted_key": kept_approval.trusted_key_path(),
        "records_folder": erase_records.records_folder() / "new.json",
        "missing_parent": tmp_path / "absent" / "new.json",
        "repository": repository / "new.json",
    }[case]
    before = _snapshot(tmp_path)
    assert _write(rec, out) == 2
    captured = capsys.readouterr()
    assert captured.err == f"ad-mcp: write-kept-program-summary: {reason}\n"
    assert captured.out == ""
    assert _snapshot(tmp_path) == before
    assert link.is_symlink()


def _literal_reasons(source: str) -> set[str]:
    """The string constants ``source`` passes as a refusal reason."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        called = getattr(node.func, "attr", getattr(node.func, "id", None))
        values: list[ast.expr] = []
        if called in ("Decision", "Refused", "_record_refusal"):
            values = node.args
        elif called == "emit" and node.args and ast.unparse(node.args[0]) == "'refusal'":
            values = [k.value for k in node.keywords if k.arg == "error_type"]
        found |= {
            v.value
            for v in values
            if isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value
        }
    return found


@pytest.mark.parametrize("module", [gateway, runner], ids=["gateway", "runner"])
def test_every_literal_refusal_reason_is_recognised(module):
    """Fails if the gateway or runner writes a literal refusal reason the summary does not know."""
    found = _literal_reasons(Path(module.__file__).read_text(encoding="utf-8"))
    assert found
    assert found <= kept_program_summary._REASONS


def test_schema_is_valid_and_fixes_the_current_number():
    """Fails if the schema is malformed or its number is not the one the command writes."""
    jsonschema.Draft202012Validator.check_schema(_SCHEMA)
    assert _SCHEMA["properties"]["format_number"]["const"] == kept_program_summary.FORMAT_NUMBER


def test_example_equals_what_the_command_writes(tmp_path, monkeypatch):
    """Fails if the committed example differs from the written file in more than the record path."""
    _setup(tmp_path, monkeypatch)
    reviewed = _seed(tmp_path, _fetch_code(1))
    code = _fetch_code(2)
    sha = contract.code_sha256(code)
    operation = {"code": code, "code_sha256": sha, "trust_tier": "generated_unreviewed"}
    assert kept_programs.keep(_root(tmp_path), operation, ["alpha/fetch"], "widgets of the depot")
    rec = tmp_path / "r.jsonl"
    _event(rec, "attempt", operation=_identity(reviewed), outcome="ok")
    unreviewed = _identity(kept_programs.kept_name(sha))
    _event(rec, "refusal", operation=unreviewed, error_type="kept_not_reviewed")
    document = _summary(tmp_path, rec)
    assert type(document["format_number"]) is int
    assert {p["review_state"] for p in document["programs"]} == {"reviewed", "not reviewed"}
    written = (tmp_path / "summary-out" / "summary.json").read_text(encoding="utf-8")
    path = json.dumps(str(rec))
    assert written.count(path) == 1
    assert written.replace(path, json.dumps(_EXAMPLE_RECORD_PATH)) == _EXAMPLE


def test_example_is_valid_and_holds_no_machine_path():
    """Fails if the example breaks the schema or holds a path other than the placeholder."""
    document = json.loads(_EXAMPLE)
    _VALIDATOR.validate(document)
    assert document["record"]["path"] == _EXAMPLE_RECORD_PATH
    rest = _EXAMPLE.replace(_EXAMPLE_RECORD_PATH, "")
    # The one other slash is the invented tool name's.
    assert "/" not in rest.replace("alpha/fetch", "")
    assert "\\" not in rest


def test_empty_store_and_missing_record_fit_the_schema(tmp_path):
    """Fails if a summary of no program or of no record lacks the number or breaks the schema."""
    missing = tmp_path / "missing.jsonl"
    rec = tmp_path / "r.jsonl"
    _event(rec, "refusal", error_type="deadline_passed")
    empty_store = _summary(tmp_path, rec)
    assert (empty_store["programs"], empty_store["record"]["status"]) == ([], "read")
    nothing = _summary(tmp_path, missing)
    _seed(tmp_path, _fetch_code(1), reviewed=False)
    no_record = _summary(tmp_path, missing)
    assert len(no_record["programs"]) == 1
    assert nothing["record"]["status"] == no_record["record"]["status"] == "missing"
    for document in (empty_store, nothing, no_record):
        assert document["format_number"] == kept_program_summary.FORMAT_NUMBER


@pytest.mark.parametrize(
    "where",
    [(), ("record",), ("programs", 0), ("programs", 0, "attempts"), ("refusals", 0)],
    ids=lambda where: ".".join(map(str, where)) or "top",
)
def test_schema_rejects_an_unknown_or_missing_field(where):
    """Fails if the schema accepts an added field, or a removed one, at any object level."""

    def changed() -> tuple[dict[str, Any], dict[str, Any]]:
        document = json.loads(_EXAMPLE)
        target = document
        for step in where:
            target = target[step]
        return document, target

    document, target = changed()
    fields = list(target)
    target["unknown_field"] = 1
    assert [e.validator for e in _VALIDATOR.iter_errors(document)] == ["additionalProperties"]
    for field in fields:
        document, target = changed()
        del target[field]
        assert [e.validator for e in _VALIDATOR.iter_errors(document)] == ["required"], field


@pytest.mark.parametrize("number", [0, 2, "1", True, None])
def test_schema_rejects_another_format_number(number):
    """Fails if the schema accepts any format number but the current one."""
    document = {**json.loads(_EXAMPLE), "format_number": number}
    assert not _VALIDATOR.is_valid(document)
