"""Hermetic tests for the agent key pair, agent signing and the read-only rule of an agent approval.

Keys are generated at test time under tmp_path; nothing is committed. No network; stdio stubs
only; synthetic data only.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import operator_terminal
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from reviewed_signing import signed_approval, trust_public_key
from test_kept_program_served_run import _call_run, _ready, _seed, _serve
from test_kept_programs import _fetch_code, _invoke, _root
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls

from ad_mcp import (
    agent_key,
    contract,
    external_config,
    kept_approval,
    kept_programs,
    operator_key,
    reviewed_approval,
)
from ad_mcp.kept_approval import ApprovalRefusal, Approved, ApproverKind

_VERSION = kept_programs.VERSION
_CODE = _fetch_code(1)
_NOT_READ_ONLY = "agent_approval_tool_not_read_only"
_UNDETERMINED = "agent_approval_tools_undetermined"
_OPERATOR = Approved(ApproverKind.OPERATOR)
_AGENT = Approved(ApproverKind.AGENT)
_MIXED = (
    "def run(tools, args):\n"
    '    tools.call("alpha/fetch", {"n": 1})\n'
    '    tools.call("alpha/other", {"n": 1})\n'
    "    return 1\n"
)
_DYNAMIC = 'def run(tools, args):\n    return tools.call("alpha/" + "fetch", {"n": 1})\n'


@pytest.fixture(autouse=True)
def _settings_off(monkeypatch):
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")
    monkeypatch.delenv(external_config.CONFIG_ENV, raising=False)


def _alpha(tools: dict[str, Any] | None) -> dict[str, Any]:
    return {"alpha": {"code_runs_allowed": True, "tools": tools}}


def _path(tmp_path: Path, name: str) -> Path:
    return _root(tmp_path) / f"{name}@{_VERSION}.json"


def _read(tmp_path: Path, name: str) -> dict[str, Any]:
    return json.loads(_path(tmp_path, name).read_text(encoding="utf-8"))


def _edit(tmp_path: Path, name: str, **fields: Any) -> None:
    doc = {**_read(tmp_path, name), **fields}
    _path(tmp_path, name).write_text(json.dumps(doc), encoding="utf-8")


def _trust_operator(tmp_path: Path, name: str) -> dict[str, str]:
    """Trust a fresh operator key and return its approval of ``name``."""
    approval, key = signed_approval(_read(tmp_path, name), tmp_path / "op")
    trust_public_key(key)
    return approval


def _install_agent() -> Path:
    path = kept_approval.trusted_agent_key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(agent_key.agent_key_paths()[1], path)
    return path


def _keys(tmp_path: Path, name: str) -> tuple[dict[str, str], dict[str, str]]:
    """Trust an operator and an agent key; return their (operator, agent) approvals."""
    operator = _trust_operator(tmp_path, name)
    agent_key.create_agent_pair()
    _install_agent()
    return operator, agent_key.sign_as_agent(_read(tmp_path, name), _root(tmp_path))


def _check(tmp_path: Path, name: str, approval: object) -> object:
    return kept_approval.check(_read(tmp_path, name), approval, _root(tmp_path))


def _promote(tmp_path: Path, name: str, approval: object) -> int:
    path = tmp_path / "to-promote.json"
    path.write_text(json.dumps(approval), encoding="utf-8")
    argv = ["promote-kept-program", name, _VERSION, "--approval", str(path)]
    return _invoke([*argv, "--record", str(tmp_path / "promo.jsonl")])


def _rerun(tmp_path: Path, name: str) -> int:
    record = str(tmp_path / "r.jsonl")
    return _invoke(["run-attended-code", "--kept", name, _VERSION, "--record", record])


def _assert_promotion_refused(tmp_path, capsys, name, approval, reason) -> str:
    before = _path(tmp_path, name).read_bytes()
    capsys.readouterr()
    assert _promote(tmp_path, name, approval) == 1
    err = capsys.readouterr().err
    assert f"refused: {reason}\n" in err
    assert _path(tmp_path, name).read_bytes() == before
    (event,) = _events(tmp_path / "promo.jsonl", "refusal")
    assert event["error_type"] == reason
    assert _events(tmp_path / "promo.jsonl", "promotion") == []
    return err


def _assert_run_refused(tmp_path, monkeypatch, root: Path, name: str, reason: str) -> None:
    result = _serve(tmp_path, monkeypatch, _call_run(name))
    assert result.is_error is True
    assert result.content[0].text == reason
    assert _calls(root, "alpha") == ""
    assert [e["error_type"] for e in _events(tmp_path / "r.jsonl", "refusal")] == [reason]


def _child(tmp_path: Path, *argv: str) -> str:
    done = subprocess.run(
        **operator_terminal.command(tmp_path, list(argv)),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "passphrase" not in done.stdout + done.stderr
    return done.stdout + done.stderr


def test_creation_is_separate_and_trusts_nothing(tmp_path, capsys):
    """Fails if creation touches an operator file, trusts the new key, leaves the private half
    readable by others, or a second creation changes anything."""
    operator_files = operator_key.create_pair(b"synthetic-phrase")
    before = {p: p.read_bytes() for p in operator_files}
    private, public = agent_key.create_agent_pair()
    assert (private, public) == agent_key.agent_key_paths()
    assert private.parent == public.parent
    assert private.parent not in {p.parent for p in operator_files}
    assert stat.S_IMODE(private.stat().st_mode) == 0o600
    assert len(public.read_bytes()) == 32
    assert {p: p.read_bytes() for p in operator_files} == before
    assert not os.path.lexists(kept_approval.trusted_agent_key_path())

    pair = private.read_bytes(), public.read_bytes()
    assert _invoke(["create-agent-key"]) == 1
    err = capsys.readouterr().err
    assert "refused: key_exists\n" in err
    assert f"key location: {private}\n" in err
    assert f"key location: {public}\n" in err
    assert (private.read_bytes(), public.read_bytes()) == pair


def test_failed_public_half_leaves_no_private_half(tmp_path):
    """Fails if an existing public half is overwritten or an unpaired private half remains."""
    private, public = agent_key.agent_key_paths()
    public.parent.mkdir(parents=True)
    public.write_bytes(b"existing half")
    with pytest.raises(operator_key.KeyCommandRefused) as caught:
        agent_key.create_agent_pair()
    assert caught.value.reason is operator_key.KeyRefusal.KEY_EXISTS
    assert public.read_bytes() == b"existing half"
    assert not private.exists()


def test_commands_need_no_terminal_and_leak_no_key(tmp_path):
    """Fails if creating or signing prompts, needs a terminal, signs with another key, or shows
    or stores a line of the private key."""
    name = _seed(tmp_path, _CODE, reviewed=False)
    _trust_operator(tmp_path, name)
    shown = _child(tmp_path, "create-agent-key")
    private, public = agent_key.agent_key_paths()
    assert f"trusted_location: {kept_approval.trusted_agent_key_path()}\n" in shown
    _install_agent()
    out = tmp_path / "approval.json"
    shown += _child(tmp_path, "sign-kept-program-as-agent", name, _VERSION, "--approval", str(out))
    approval = json.loads(out.read_text(encoding="ascii"))
    Ed25519PublicKey.from_public_bytes(public.read_bytes()).verify(
        base64.b64decode(approval["signature"]),
        reviewed_approval.signed_bytes(name, _VERSION, contract.code_sha256(_CODE)),
    )
    assert _promote(tmp_path, name, approval) == 1  # no config: leaves a refusal in the record
    files = [out, tmp_path / "promo.jsonl", _path(tmp_path, name)]
    texts = [shown, *(p.read_text(encoding="utf-8") for p in files)]
    for line in private.read_text(encoding="ascii").splitlines():
        assert all(line not in text for text in texts)


def test_signing_refusals_write_no_approval(tmp_path, capsys):
    """Fails if signing with no key, an unreadable key or a taken output path writes anything or
    gives another reason."""
    name = _seed(tmp_path, _CODE, reviewed=False)
    _trust_operator(tmp_path, name)
    out = tmp_path / "approval.json"
    argv = ["sign-kept-program-as-agent", name, _VERSION, "--approval", str(out)]
    private, _ = agent_key.agent_key_paths()
    private.parent.mkdir(parents=True)
    for content, reason in ((None, "key_missing"), (b"not a key", "key_unreadable")):
        if content is not None:
            private.write_bytes(content)
        assert _invoke(argv) == 1
        assert f"refused: {reason}\n" in capsys.readouterr().err
        assert not out.exists()
    out.write_bytes(b"existing approval")
    assert _invoke(argv) == 1
    assert "refused: approval_exists\n" in capsys.readouterr().err
    assert out.read_bytes() == b"existing approval"


def test_kind_comes_only_from_the_verifying_key(tmp_path):
    """Fails if a label in the entry or the approval decides the approver kind."""
    name = _seed(tmp_path, _CODE, reviewed=False)
    operator, agent = _keys(tmp_path, name)
    assert _check(tmp_path, name, operator) == _OPERATOR
    assert _check(tmp_path, name, agent) == _AGENT
    _edit(tmp_path, name, approver_kind="operator")
    assert _check(tmp_path, name, agent) == _AGENT
    labelled = {**agent, "approver_kind": "operator"}
    malformed = reviewed_approval.RefusalReason.MALFORMED_APPROVAL
    assert _check(tmp_path, name, labelled) is malformed


def test_unknown_key_and_altered_code_refused(tmp_path):
    """Fails if a third key's approval, or an agent approval of other code, is accepted."""
    name = _seed(tmp_path, _CODE, reviewed=False)
    _, agent = _keys(tmp_path, name)
    entry = _read(tmp_path, name)
    unknown, _ = signed_approval(entry, tmp_path / "third")
    reasons = reviewed_approval.RefusalReason
    assert _check(tmp_path, name, unknown) is reasons.SIGNATURE_INVALID
    entry["operation"]["code"] = _fetch_code(2)
    verdict = kept_approval.check(entry, agent, _root(tmp_path))
    assert verdict is reasons.CODE_HASH_MISMATCH


def test_one_key_in_both_places_refuses_everything(tmp_path):
    """Fails if one key trusted as both operator and agent accepts any approval."""
    name = _seed(tmp_path, _CODE, reviewed=False)
    operator, agent = _keys(tmp_path, name)
    same = ApprovalRefusal.AGENT_KEY_SAME_AS_OPERATOR
    trusted_agent = kept_approval.trusted_agent_key_path()
    agent_raw = trusted_agent.read_bytes()
    shutil.copyfile(kept_approval.trusted_key_path(), trusted_agent)
    assert _check(tmp_path, name, operator) is same
    trusted_agent.write_bytes(agent_raw)
    trust_public_key(agent_raw)
    assert _check(tmp_path, name, agent) is same


def test_no_installed_agent_key_trusts_no_agent(tmp_path, monkeypatch, capsys):
    """Fails if an agent signs, promotes or runs a program while its key is not installed."""
    root = _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _CODE, reviewed=False)
    _, agent = _keys(tmp_path, name)
    trusted = kept_approval.trusted_agent_key_path()
    trusted.unlink()
    out = tmp_path / "approval.json"
    capsys.readouterr()
    argv = ["sign-kept-program-as-agent", name, _VERSION, "--approval", str(out)]
    assert _invoke(argv) == 1
    assert "refused: agent_key_not_trusted\n" in capsys.readouterr().err
    assert not out.exists()
    _assert_promotion_refused(tmp_path, capsys, name, agent, "signature_invalid")

    _install_agent()
    assert _promote(tmp_path, name, agent) == 0
    trusted.unlink()
    _assert_run_refused(tmp_path, monkeypatch, root, name, "signature_invalid")


@pytest.mark.parametrize("case", ["short", "directory", "dangling", "in_store"])
def test_unusable_agent_key(tmp_path, case):
    """Fails if an unusable agent key accepts an agent approval or blocks an operator's."""
    name = _seed(tmp_path, _CODE, reviewed=False)
    operator, agent = _keys(tmp_path, name)
    path = kept_approval.trusted_agent_key_path()
    raw = path.read_bytes()
    path.unlink()
    if case == "short":
        path.write_bytes(raw[:31])
    elif case == "directory":
        path.mkdir()
    elif case == "dangling":
        path.symlink_to(tmp_path / "nowhere")
    else:
        inside = _root(tmp_path) / "agent.pub"
        inside.write_bytes(raw)
        path.symlink_to(inside)
    assert _check(tmp_path, name, agent) is ApprovalRefusal.AGENT_KEY_UNUSABLE
    assert _check(tmp_path, name, operator) == _OPERATOR


def test_operator_key_fault_refuses_an_agent_approval(tmp_path):
    """Fails if an agent approval is accepted while the operator key is missing."""
    name = _seed(tmp_path, _CODE, reviewed=False)
    _, agent = _keys(tmp_path, name)
    kept_approval.trusted_key_path().unlink()
    assert _check(tmp_path, name, agent) is ApprovalRefusal.TRUSTED_KEY_UNREADABLE


def test_agent_approval_end_to_end(tmp_path, monkeypatch):
    """Fails if the commands alone cannot take a declared read-only program from an agent
    signature to a served run, or its promotion is not recorded as an agent's."""
    root = _ready(tmp_path, monkeypatch, _alpha({"fetch": {"read_only": True}}))
    name = _seed(tmp_path, _CODE, reviewed=False)
    _trust_operator(tmp_path, name)
    assert _invoke(["create-agent-key"]) == 0
    _install_agent()
    out = tmp_path / "approval.json"
    argv = ["sign-kept-program-as-agent", name, _VERSION, "--approval", str(out)]
    assert _invoke(argv) == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert _promote(tmp_path, name, json.loads(out.read_text(encoding="ascii"))) == 0
    (event,) = _events(tmp_path / "promo.jsonl", "promotion")
    assert event["detail"]["approver_kind"] == "agent"
    result = _serve(tmp_path, monkeypatch, _call_run(name))
    assert result.is_error is False
    assert result.structured_content == {"value": 1}
    assert _calls(root, "alpha") == "fetch\n"


@pytest.mark.parametrize(
    "case", ["write", "undeclared", "no_config", "broken_config", "mixed", "writes_enabled"]
)
def test_promotion_needs_every_tool_declared_read_only(tmp_path, monkeypatch, capsys, case):
    """Fails if an agent approval promotes a program with any tool the operator's config does
    not declare read-only."""
    declared = {"fetch": {"read_only": case in ("mixed", "no_config", "broken_config")}}
    _ready(tmp_path, monkeypatch, _alpha(None if case == "undeclared" else declared))
    if case == "no_config":
        monkeypatch.delenv(external_config.CONFIG_ENV)
    if case == "broken_config":
        Path(os.environ[external_config.CONFIG_ENV]).write_text("{", encoding="utf-8")
    if case == "writes_enabled":
        monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    name = _seed(tmp_path, _MIXED if case == "mixed" else _CODE, reviewed=False)
    _, agent = _keys(tmp_path, name)
    err = _assert_promotion_refused(tmp_path, capsys, name, agent, _NOT_READ_ONLY)
    assert ("invalid_config: " in err) is (case == "broken_config")


@pytest.mark.parametrize("case", ["hint", "called_tools", "effect_class"])
def test_no_claim_replaces_the_operator_declaration(tmp_path, monkeypatch, capsys, case):
    """Fails if an upstream's readOnlyHint or an edited kept entry stands in for the config."""
    root = _ready(tmp_path, monkeypatch, _alpha(None))
    listed = json.loads((root / "alpha" / "tools.json").read_text(encoding="utf-8"))
    assert listed["fetch"]["annotations"]["readOnlyHint"] is True
    name = _seed(tmp_path, _CODE, reviewed=False)
    if case == "called_tools":
        _edit(tmp_path, name, called_tools=[])
    if case == "effect_class":
        operation = {**_read(tmp_path, name)["operation"], "effect_class": "read_only"}
        _edit(tmp_path, name, effect_class="read_only", operation=operation)
    _, agent = _keys(tmp_path, name)
    _assert_promotion_refused(tmp_path, capsys, name, agent, _NOT_READ_ONLY)


def test_dynamic_tool_name_refused(tmp_path, monkeypatch, capsys):
    """Fails if an agent approval counts for code whose tools cannot be read from it."""
    root = _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _DYNAMIC, reviewed=False)
    _, agent = _keys(tmp_path, name)
    _assert_promotion_refused(tmp_path, capsys, name, agent, _UNDETERMINED)
    _edit(tmp_path, name, trust_tier=reviewed_approval.REVIEWED_TIER, approval=agent)
    _assert_run_refused(tmp_path, monkeypatch, root, name, _UNDETERMINED)


@pytest.mark.parametrize("face", ["served", "rerun"])
def test_declaration_withdrawn_after_promotion(tmp_path, monkeypatch, capsys, face):
    """Fails if an agent-approved program still runs once its tool is declared a write tool."""
    root = _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _CODE, reviewed=False)
    _, agent = _keys(tmp_path, name)
    assert _promote(tmp_path, name, agent) == 0
    config = Path(os.environ[external_config.CONFIG_ENV])
    doc = json.loads(config.read_text(encoding="utf-8"))
    doc["servers"]["alpha"]["tools"]["fetch"]["read_only"] = False
    config.write_text(json.dumps(doc), encoding="utf-8")
    if face == "served":
        _assert_run_refused(tmp_path, monkeypatch, root, name, _NOT_READ_ONLY)
        return
    capsys.readouterr()
    assert _rerun(tmp_path, name) == 2
    assert capsys.readouterr().err == f"ad-mcp: run-attended-code: {_NOT_READ_ONLY}\n"
    assert _calls(root, "alpha") == ""
    (event,) = _events(tmp_path / "r.jsonl", "refusal")
    assert event["error_type"] == _NOT_READ_ONLY


@pytest.mark.parametrize("case", ["read_only", "write", "broken_config"])
def test_operator_approval_ignores_the_read_only_rule(tmp_path, monkeypatch, case):
    """Fails if the agent rule or an unusable config blocks an operator promotion, or an
    operator-approved write program gets past the code-run gate."""
    root = _ready(tmp_path, monkeypatch, _alpha({"fetch": {"read_only": case != "write"}}))
    if case == "broken_config":
        Path(os.environ[external_config.CONFIG_ENV]).write_text("{", encoding="utf-8")
    name = _seed(tmp_path, _CODE, reviewed=False)
    operator, _ = _keys(tmp_path, name)
    assert _promote(tmp_path, name, operator) == 0
    (event,) = _events(tmp_path / "promo.jsonl", "promotion")
    assert event["detail"]["approver_kind"] == "operator"
    if case == "write":
        result = _serve(tmp_path, monkeypatch, _call_run(name))
        assert result.is_error is True
        assert result.content[0].text == "code_run_write_attempted"
        assert _calls(root, "alpha") == ""


@pytest.mark.parametrize("kind", ["operator", "agent"])
def test_promotion_event_holds_no_key_or_signature(tmp_path, monkeypatch, kind):
    """Fails if a promotion event holds a private key line, a public key or the signature."""
    _ready(tmp_path, monkeypatch)
    name = _seed(tmp_path, _CODE, reviewed=False)
    approvals = dict(zip(("operator", "agent"), _keys(tmp_path, name), strict=True))
    assert _promote(tmp_path, name, approvals[kind]) == 0
    data = (tmp_path / "promo.jsonl").read_bytes()
    assert f'"approver_kind": "{kind}"'.encode() in data
    for path in (kept_approval.trusted_key_path(), kept_approval.trusted_agent_key_path()):
        raw = path.read_bytes()
        for form in (raw, raw.hex().encode(), base64.b64encode(raw)):
            assert form not in data
    for line in agent_key.agent_key_paths()[0].read_bytes().splitlines():
        assert line not in data
    assert approvals[kind]["signature"].encode() not in data
