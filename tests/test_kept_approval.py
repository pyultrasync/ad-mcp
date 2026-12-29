"""Hermetic tests for the trusted operator key and the approval check of kept programs.

Fails if a reviewed kept program runs, served or rerun, without an approval signed by the one
trusted operator key for the exact code that runs, or if anything but that key's fixed location
decides which key is trusted. Keys are generated at test time through tests/reviewed_signing.py;
nothing is committed. No network; stdio stubs only; synthetic data only.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import pwd
from pathlib import Path
from typing import Any

import pytest
from reviewed_signing import signed_approval, trust_public_key
from test_kept_program_served_run import _call_run, _ready, _seed, _serve
from test_kept_programs import _fetch_code, _invoke, _root
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls

from ad_mcp import cli, contract, kept_approval, kept_programs, list_upstream_tools, runner

# The real function: tests/conftest.py replaces the attribute for every test.
_REAL_HOME = kept_approval._home
_CODE = _fetch_code(1)
_OTHER_CODE = _fetch_code(2)
_FACES = ("served", "rerun")
_TAMPERS = {
    "mark": "approval_missing",
    "code": "code_hash_mismatch",
    "code_digest": "code_hash_mismatch",
    "all": "signature_invalid",
    "other_key": "signature_invalid",
}
_KEY_FAULTS = {
    "absent": "trusted_key_unreadable",
    "directory": "trusted_key_unreadable",
    "dangling": "trusted_key_unreadable",
    "short": "trusted_key_invalid",
    "file_in_store": "trusted_key_in_store",
    "folder_in_store": "trusted_key_in_store",
}


@pytest.fixture(autouse=True)
def _opt_in_off(monkeypatch):
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")


def _path(tmp_path: Path, name: str) -> Path:
    return _root(tmp_path) / f"{name}@{kept_programs.VERSION}.json"


def _read(tmp_path: Path, name: str) -> dict[str, Any]:
    return json.loads(_path(tmp_path, name).read_text(encoding="utf-8"))


def _promote(tmp_path: Path, name: str, approval: object) -> dict[str, Any]:
    return kept_programs.promote(
        _root(tmp_path),
        tmp_path / "promo.jsonl",
        name,
        kept_programs.VERSION,
        approval=approval,
    )


def _promoted(tmp_path: Path) -> str:
    """Keep one program and promote it the legitimate way, trusting its signer's key."""
    name = _seed(tmp_path, _CODE, reviewed=False)
    approval, key = signed_approval(_read(tmp_path, name), tmp_path / "genuine")
    trust_public_key(key)
    _promote(tmp_path, name, approval)
    return name


def _tamper(tmp_path: Path, name: str, case: str) -> None:
    """Edit the kept JSON file directly; the genuine key stays the trusted one."""
    doc = _read(tmp_path, name)
    if case == "mark":
        doc.pop("approval")
        doc["trust_tier"] = "promoted_reviewed"
    if case in ("code", "code_digest", "all"):
        doc["operation"]["code"] = _OTHER_CODE
    if case in ("code_digest", "all"):
        doc["code_sha256"] = doc["operation"]["code_sha256"] = contract.code_sha256(_OTHER_CODE)
    if case in ("all", "other_key"):
        doc["approval"], key = signed_approval(doc, tmp_path / "other")
    if case == "all":
        doc["public_key"] = doc["approval_key"] = base64.b64encode(key).decode("ascii")
        folder = _root(tmp_path) / "ad-mcp-operator"
        folder.mkdir()
        (folder / "approval.pub").write_bytes(key)
        (_root(tmp_path) / "approval.pub").write_bytes(key)
    _path(tmp_path, name).write_text(json.dumps(doc), encoding="utf-8")


def _break_key(tmp_path: Path, case: str) -> None:
    """Replace the trusted key file by one that must be refused."""
    path = kept_approval.trusted_key_path()
    good = path.read_bytes()
    path.unlink()
    if case == "directory":
        path.mkdir()
    elif case == "dangling":
        path.symlink_to(tmp_path / "nowhere")
    elif case == "short":
        path.write_bytes(good[:31])
    elif case == "file_in_store":
        inside = _root(tmp_path) / "approval.pub"
        inside.write_bytes(good)
        path.symlink_to(inside)
    elif case == "folder_in_store":
        inside = _root(tmp_path) / "keys"
        inside.mkdir()
        (inside / "approval.pub").write_bytes(good)
        path.parent.rmdir()
        path.parent.symlink_to(inside)


def _rerun(tmp_path: Path, name: str) -> int:
    record = str(tmp_path / "r.jsonl")
    argv = ["run-attended-code", "--kept", name, kept_programs.VERSION, "--record", record]
    return _invoke(argv)


def _assert_refused(
    tmp_path, monkeypatch, capsys, name: str, face: str, reason: str, spy=lambda: None
) -> None:
    """Run at ``face`` and assert the typed refusal. ``spy`` is called just before the run; for
    the served face that is after startup, which itself opens the upstreams."""

    async def scenario(client):
        spy()
        return await _call_run(name)(client)

    if face == "served":
        result = _serve(tmp_path, monkeypatch, scenario)
        assert result.is_error is True
        assert result.content[0].text == reason
    else:
        capsys.readouterr()
        spy()
        assert _rerun(tmp_path, name) == 2
        assert capsys.readouterr().err == f"ad-mcp: run-attended-code: {reason}\n"


@pytest.mark.parametrize("face", _FACES)
@pytest.mark.parametrize("case", _TAMPERS)
def test_tampered_entry_never_runs(tmp_path, monkeypatch, capsys, case, face):
    """Fails if a kept entry edited on disk opens an upstream, starts the executor, or is not
    refused with its exact reason."""
    root = _ready(tmp_path, monkeypatch)
    name = _promoted(tmp_path)
    _tamper(tmp_path, name, case)
    spied: list[str] = []

    def spy() -> None:
        monkeypatch.setattr(runner, "run_task", lambda *a, **k: spied.append("run"))
        monkeypatch.setattr(
            list_upstream_tools, "open_spec", lambda *a, **k: spied.append("open")
        )

    _assert_refused(tmp_path, monkeypatch, capsys, name, face, _TAMPERS[case], spy)
    assert spied == []
    assert _calls(root, "alpha") == ""
    record = tmp_path / "r.jsonl"
    if record.exists():
        for kind in ("attempt", "tool_call", "reuse_hit"):
            assert _events(record, kind) == []


@pytest.mark.parametrize("face", _FACES)
def test_run_refusal_is_one_value_free_event(tmp_path, monkeypatch, capsys, face):
    """Fails if a refused approval is not recorded as exactly one refusal event, or the event
    holds the signature or the code."""
    _ready(tmp_path, monkeypatch)
    name = _promoted(tmp_path)
    _tamper(tmp_path, name, "other_key")
    _assert_refused(tmp_path, monkeypatch, capsys, name, face, "signature_invalid")
    (event,) = _events(tmp_path / "r.jsonl", "refusal")
    assert event["error_type"] == "signature_invalid"
    assert event["detail"] == {"reason": "signature_invalid"}
    text = (tmp_path / "r.jsonl").read_text(encoding="utf-8")
    assert _read(tmp_path, name)["approval"]["signature"] not in text
    assert "structuredContent" not in text


def test_promoted_program_runs_at_both_faces(tmp_path, monkeypatch, capsys):
    """Fails if a program promoted with the trusted key does not run served and rerun."""
    root = _ready(tmp_path, monkeypatch)
    name = _promoted(tmp_path)
    served = _serve(tmp_path, monkeypatch, _call_run(name))
    assert served.is_error is False
    assert served.structured_content == {"value": 1}
    capsys.readouterr()
    assert _rerun(tmp_path, name) == 0
    assert json.loads(capsys.readouterr().out) == 1
    assert _calls(root, "alpha") == "fetch\nfetch\n"


def test_served_check_is_repeated_on_every_run(tmp_path, monkeypatch):
    """Fails if one served session keeps a verdict and runs an entry edited after its first run."""
    root = _ready(tmp_path, monkeypatch)
    name = _promoted(tmp_path)

    async def scenario(client):
        first = await _call_run(name)(client)
        _tamper(tmp_path, name, "all")
        return first, await _call_run(name)(client)

    first, second = _serve(tmp_path, monkeypatch, scenario)
    assert first.is_error is False
    assert second.is_error is True
    assert second.content[0].text == "signature_invalid"
    assert _calls(root, "alpha") == "fetch\n"


def test_rerun_check_is_repeated_on_every_run(tmp_path, monkeypatch, capsys):
    """Fails if one process keeps a verdict and reruns an entry edited after its first rerun."""
    root = _ready(tmp_path, monkeypatch)
    name = _promoted(tmp_path)
    assert _rerun(tmp_path, name) == 0
    _tamper(tmp_path, name, "all")
    _assert_refused(tmp_path, monkeypatch, capsys, name, "rerun", "signature_invalid")
    assert _calls(root, "alpha") == "fetch\n"


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("none", "approval_missing"),
        ("other_hash", "code_hash_mismatch"),
        ("other_key", "signature_invalid"),
    ],
)
def test_promotion_refusals_change_nothing(tmp_path, case, reason):
    """Fails if a missing, wrong-hash or wrong-key approval promotes, changes the kept file, or
    is not recorded as exactly one refusal event."""
    name = _seed(tmp_path, _CODE, reviewed=False)
    doc = _read(tmp_path, name)
    if case == "other_hash":
        doc["code_sha256"] = contract.code_sha256(_OTHER_CODE)
    approval, key = signed_approval(doc, tmp_path / "a")
    if case == "other_key":
        _, key = signed_approval(doc, tmp_path / "b")
    trust_public_key(key)
    before = _path(tmp_path, name).read_bytes()
    with pytest.raises(kept_programs.KeptPromotionRefused) as caught:
        _promote(tmp_path, name, None if case == "none" else approval)
    assert caught.value.reason == reason
    assert _path(tmp_path, name).read_bytes() == before
    (event,) = _events(tmp_path / "promo.jsonl", "refusal")
    assert event["error_type"] == reason
    assert _events(tmp_path / "promo.jsonl", "promotion") == []


def _cli_promote(tmp_path: Path, name: str, approval: Path, *extra: str) -> int:
    argv = ["promote-kept-program", name, kept_programs.VERSION, "--approval", str(approval)]
    return _invoke([*argv, "--record", str(tmp_path / "promo.jsonl"), *extra])


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, "approval_missing"),
        ("null", "approval_missing"),
        ("[" * 200_000, "malformed_approval"),
    ],
    ids=["missing", "null", "deep"],
)
def test_cli_unusable_approval_file(tmp_path, capsys, content, reason):
    """Fails if a missing, null or too deeply nested approval file is not refused with exit 1,
    its typed reason and one event."""
    name = _seed(tmp_path, _CODE, reviewed=False)
    _, key = signed_approval(_read(tmp_path, name), tmp_path / "a")
    trust_public_key(key)
    approval = tmp_path / "approval.json"
    if content is not None:
        approval.write_text(content, encoding="utf-8")
    assert _cli_promote(tmp_path, name, approval) == 1
    assert f"refused: {reason}\n" in capsys.readouterr().err
    assert len(_events(tmp_path / "promo.jsonl", "refusal")) == 1


def test_cli_takes_no_key(tmp_path):
    """Fails if promote-kept-program offers any option beyond the approval and the record, or a
    caller can still name the key that decides."""
    parser = cli._build_parser()
    (subparsers,) = (a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    options = subparsers.choices["promote-kept-program"]._option_string_actions
    assert set(options) == {"-h", "--help", "--approval", "--record"}

    name = _seed(tmp_path, _CODE, reviewed=False)
    doc = _read(tmp_path, name)
    _, trusted = signed_approval(doc, tmp_path / "a")
    trust_public_key(trusted)
    other, other_key = signed_approval(doc, tmp_path / "b")
    approval, key_file = tmp_path / "approval.json", tmp_path / "other.pub"
    approval.write_text(json.dumps(other), encoding="utf-8")
    key_file.write_bytes(other_key)
    assert _cli_promote(tmp_path, name, approval, "--public-key", str(key_file)) == 2
    assert _read(tmp_path, name) == doc


@pytest.mark.parametrize("case", _KEY_FAULTS)
def test_unusable_key_refuses_promotion(tmp_path, capsys, case):
    """Fails if a promotion passes with an unusable trusted key, changes the kept file, or the
    command does not say where the key belongs."""
    name = _seed(tmp_path, _CODE, reviewed=False)
    approval, key = signed_approval(_read(tmp_path, name), tmp_path / "a")
    trust_public_key(key)
    _break_key(tmp_path, case)
    before = _path(tmp_path, name).read_bytes()
    approval_path = tmp_path / "approval.json"
    approval_path.write_text(json.dumps(approval), encoding="utf-8")
    assert _cli_promote(tmp_path, name, approval_path) == 1
    err = capsys.readouterr().err
    assert f"refused: {_KEY_FAULTS[case]}\n" in err
    assert f"trusted key location: {kept_approval.trusted_key_path()}\n" in err
    assert _path(tmp_path, name).read_bytes() == before
    assert len(_events(tmp_path / "promo.jsonl", "refusal")) == 1


@pytest.mark.parametrize("face", _FACES)
@pytest.mark.parametrize("case", _KEY_FAULTS)
def test_unusable_key_refuses_run(tmp_path, monkeypatch, capsys, case, face):
    """Fails if a promoted program still runs once the trusted key is unusable."""
    root = _ready(tmp_path, monkeypatch)
    name = _promoted(tmp_path)
    _break_key(tmp_path, case)
    _assert_refused(tmp_path, monkeypatch, capsys, name, face, _KEY_FAULTS[case])
    assert _calls(root, "alpha") == ""


def test_no_password_entry_is_a_typed_refusal(tmp_path, monkeypatch):
    """Fails if an account with no password-database entry crashes the check."""

    def _no_entry() -> Path:
        raise KeyError("uid")

    name = _promoted(tmp_path)
    monkeypatch.setattr(kept_approval, "_home", _no_entry)
    assert kept_approval.trusted_key_path() is None
    entry = _read(tmp_path, name)
    verdict = kept_approval.check(entry, entry["approval"], _root(tmp_path))
    assert verdict is kept_approval.ApprovalRefusal.TRUSTED_KEY_UNREADABLE


def test_home_variable_does_not_move_the_key(tmp_path, monkeypatch):
    """Fails if the HOME variable decides where the trusted key is read from."""
    monkeypatch.setenv("HOME", str(tmp_path))
    assert _REAL_HOME() == Path(pwd.getpwuid(os.getuid()).pw_dir)
    assert _REAL_HOME() != tmp_path


def test_unapproved_mark_can_be_promoted_once(tmp_path):
    """Fails if an entry marked reviewed with no approval cannot be promoted, or if one whose
    approval passes can be promoted again."""
    name = _promoted(tmp_path)
    approval = _read(tmp_path, name)["approval"]
    _tamper(tmp_path, name, "mark")
    assert _promote(tmp_path, name, approval)["kind"] == "promotion"
    assert _read(tmp_path, name)["approval"] == approval
    with pytest.raises(kept_programs.KeptPromotionRefused) as caught:
        _promote(tmp_path, name, approval)
    assert caught.value.reason == "kept_already_reviewed"


def test_approval_is_never_listed(tmp_path):
    """Fails if search or describe returns the kept approval."""
    name = _promoted(tmp_path)
    (found,) = kept_programs.search(_root(tmp_path), name)
    described = kept_programs.describe(_root(tmp_path), name, kept_programs.VERSION)
    assert "approval" not in found
    assert "approval" not in described
