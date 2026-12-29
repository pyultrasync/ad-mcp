"""Hermetic tests for ``ad-mcp create-operator-key`` and ``ad-mcp sign-kept-program``.

Every prompt is answered in a child process on a pseudo-terminal (tests/operator_terminal.py),
never inside the pytest process. Keys are generated at test time under tmp_path; nothing is
committed. Synthetic data only.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import stat
import subprocess
from pathlib import Path
from typing import Any

import operator_terminal
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_pem_private_key,
)
from test_kept_programs import _fetch_code, _invoke, _ready, _root, _run

from ad_mcp import cli, contract, erase_records, operator_key

_P = "synthetic-phrase-7431"
_OTHER = "synthetic-phrase-9902"
_PROMPT = "passphrase: "
_VERSION = "1.0.0"
_SETUP = Path(__file__).resolve().parents[1] / "docs" / "SETUP.md"


@pytest.fixture(autouse=True)
def _pinned(monkeypatch, tmp_path):
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")
    # The program view counts runs in this folder; keep in-process calls off the real one.
    folder = tmp_path / "home" / "ad-mcp-records"
    monkeypatch.setattr(erase_records, "records_folder", lambda: folder)


def _private(tmp_path: Path) -> Path:
    return tmp_path / "operator-home" / "ad-mcp-operator-private" / "approval.key"


def _public(tmp_path: Path) -> Path:
    return tmp_path / "operator-home" / "ad-mcp-operator" / "approval.pub"


def _operator_files(tmp_path: Path) -> list[Path]:
    return [p for p in (tmp_path / "operator-home").rglob("*") if not p.is_dir()]


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _create(tmp_path: Path) -> str:
    code, shown = operator_terminal.run(tmp_path, ["create-operator-key"], [_P, _P])
    assert code == 0, shown
    return shown


def _keep(tmp_path: Path, monkeypatch) -> tuple[Path, dict[str, Any]]:
    """Keep one program through run-attended-code; return its file and entry."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _fetch_code(1)) == 0
    (path,) = _root(tmp_path).glob("*.json")
    return path, json.loads(path.read_text(encoding="utf-8"))


def _rewrite(path: Path, code: str) -> str:
    """Put other code, with its matching digest, in a kept file; return that digest."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    digest = contract.code_sha256(code)
    doc["code_sha256"] = digest
    doc["operation"] = {**doc["operation"], "code": code, "code_sha256": digest}
    path.write_text(json.dumps(doc), encoding="utf-8")
    return digest


def _sign_argv(name: str, approval: Path) -> list[str]:
    return ["sign-kept-program", name, _VERSION, "--approval", str(approval)]


def _promote_argv(tmp_path: Path, name: str, approval: Path) -> list[str]:
    argv = ["promote-kept-program", name, _VERSION, "--approval", str(approval)]
    return [*argv, "--record", str(tmp_path / "promo.jsonl")]


def _rerun_argv(tmp_path: Path, name: str) -> list[str]:
    record = str(tmp_path / "rerun.jsonl")
    return ["run-attended-code", "--kept", name, _VERSION, "--record", record]


def _assert_no_secret(tmp_path: Path, text: str) -> None:
    assert _P not in text
    assert _OTHER not in text
    assert "PRIVATE KEY" not in text
    if _private(tmp_path).exists():
        for line in _private(tmp_path).read_text(encoding="ascii").splitlines():
            assert line not in text


def test_creation_makes_an_encrypted_pair(tmp_path):
    """Fails if creation does not ask twice, shows the passphrase, leaves the private half
    unencrypted or readable by others, or writes a public half of another key."""
    shown = _create(tmp_path)
    assert shown.count(_PROMPT) == 2
    _assert_no_secret(tmp_path, shown)
    private, public = _private(tmp_path), _public(tmp_path)
    assert _mode(private) == 0o600
    raw = public.read_bytes()
    assert len(raw) == 32
    pem = private.read_bytes()
    with pytest.raises(TypeError):
        load_pem_private_key(pem, password=None)
    with pytest.raises(ValueError):
        load_pem_private_key(pem, password=_OTHER.encode())
    key = load_pem_private_key(pem, password=_P.encode())
    assert key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw) == raw


@pytest.mark.parametrize(
    ("answers", "reason"),
    [([""], "passphrase_empty"), ([_P, _OTHER], "passphrase_mismatch")],
    ids=["empty", "mismatch"],
)
def test_bad_passphrase_creates_nothing(tmp_path, answers, reason):
    """Fails if an empty or mismatched passphrase is accepted or leaves any file."""
    code, shown = operator_terminal.run(tmp_path, ["create-operator-key"], answers)
    assert code == 1
    assert f"refused: {reason}\n" in shown
    _assert_no_secret(tmp_path, shown)
    assert _operator_files(tmp_path) == []


@pytest.mark.parametrize("existing", ["both", "private", "public", "dangling"])
def test_existing_half_is_never_overwritten(tmp_path, existing):
    """Fails if creation prompts, changes an existing half or makes the missing one when
    either half, a dangling private symlink included, is already there."""
    private, public = _private(tmp_path), _public(tmp_path)
    target = tmp_path / "missing-target"
    for path, cases in ((private, ("both", "private")), (public, ("both", "public"))):
        if existing in cases:
            path.parent.mkdir(parents=True)
            path.write_bytes(b"existing " + path.name.encode())
    if existing == "dangling":
        private.parent.mkdir(parents=True)
        private.symlink_to(target)
    before = {p: None if p.is_symlink() else p.read_bytes() for p in _operator_files(tmp_path)}
    assert len(before) == (2 if existing == "both" else 1)
    code, shown = operator_terminal.run(tmp_path, ["create-operator-key"], [])
    assert code == 1
    assert "refused: key_exists\n" in shown
    assert _PROMPT not in shown
    after = {p: None if p.is_symlink() else p.read_bytes() for p in _operator_files(tmp_path)}
    assert after == before
    assert not target.exists()
    if existing == "dangling":
        assert private.readlink() == target


@pytest.mark.parametrize("present", [_private, _public], ids=["private", "public"])
def test_half_appearing_after_the_check_is_kept(tmp_path, present):
    """Fails if create_pair itself, with no earlier check, overwrites a half that is already
    there or leaves the other half behind."""
    path = present(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"existing half")
    with pytest.raises(operator_key.KeyCommandRefused) as caught:
        operator_key.create_pair(b"x")
    assert caught.value.reason is operator_key.KeyRefusal.KEY_EXISTS
    assert _operator_files(tmp_path) == [path]
    assert path.read_bytes() == b"existing half"


@pytest.mark.parametrize("linked", [False, True], ids=["home_inside", "private_symlinked_inside"])
def test_key_location_inside_repository_refused(tmp_path, linked):
    """Fails if a key file is written where the location resolves inside the repository."""
    repo = tmp_path
    if linked:
        repo = tmp_path / "repo"
        (repo / "keys").mkdir(parents=True)
        (tmp_path / "operator-home").mkdir()
        _private(tmp_path).parent.symlink_to(repo / "keys", target_is_directory=True)
    code, shown = operator_terminal.run(tmp_path, ["create-operator-key"], [], repo=repo)
    assert code == 1
    assert "refused: inside_repository\n" in shown
    assert list(tmp_path.rglob("approval.*")) == []
    if linked:
        assert list((repo / "keys").iterdir()) == []


@pytest.mark.parametrize("command", ["create-operator-key", "sign-kept-program"])
def test_without_a_terminal_refused(tmp_path, monkeypatch, command):
    """Fails if either command takes the passphrase from piped input or the environment."""
    approval = tmp_path / "approval.json"
    argv = [command]
    if command == "sign-kept-program":
        _, doc = _keep(tmp_path, monkeypatch)
        operator_key.create_pair(_P.encode())
        argv = _sign_argv(doc["name"], approval)
    before = {p: p.read_bytes() for p in _operator_files(tmp_path)}
    kwargs = operator_terminal.command(tmp_path, argv)
    kwargs["env"].update(AD_MCP_OPERATOR_PASSPHRASE=_P, AD_MCP_PASSPHRASE=_P)
    typed = f"{_P}\n{_P}\n".encode()
    done = subprocess.run(
        **kwargs, input=typed, capture_output=True, timeout=60, check=False
    )
    assert done.returncode == 1
    assert b"refused: not_a_terminal\n" in done.stderr
    assert _P.encode() not in done.stdout + done.stderr
    assert {p: p.read_bytes() for p in _operator_files(tmp_path)} == before
    assert not approval.exists()


def test_no_option_supplies_a_passphrase(tmp_path, capsys):
    """Fails if either command gains any option beyond the fixed set, or accepts a passphrase
    or passphrase file on the command line."""
    (sub,) = [
        a for a in cli._build_parser()._actions if isinstance(a, argparse._SubParsersAction)
    ]
    options = {
        name: {o for action in sub.choices[name]._actions for o in action.option_strings}
        for name in ("create-operator-key", "sign-kept-program")
    }
    assert options == {
        "create-operator-key": {"-h", "--help"},
        "sign-kept-program": {"-h", "--help", "--approval"},
    }
    secret = tmp_path / "phrase.txt"
    secret.write_text(_P, encoding="utf-8")
    approval = tmp_path / "approval.json"
    for argv in (["create-operator-key"], _sign_argv("kept.get_" + "0" * 64, approval)):
        for extra in (["--passphrase", _P], ["--passphrase-file", str(secret)]):
            assert _invoke([*argv, *extra]) == 2
            assert "unrecognized arguments" in capsys.readouterr().err
    assert sorted(tmp_path.rglob("*")) == [secret]


@pytest.mark.parametrize("how", ["open", "pathlib", "caught"])
def test_code_run_cannot_read_the_private_key(tmp_path, monkeypatch, capsys, how):
    """Fails if a model-written program in a code run reads the private key file, or if any
    line of that file reaches the output, the record or the kept store."""
    _create(tmp_path)
    private = _private(tmp_path)
    pem_lines = private.read_text(encoding="ascii").splitlines()
    assert pem_lines[0] == "-----BEGIN ENCRYPTED PRIVATE KEY-----"
    _ready(tmp_path, monkeypatch)
    where = repr(str(private))
    body = {
        "open": f"    return open({where}).read()\n",
        "pathlib": f"    return pathlib.Path({where}).read_text()\n",
        "caught": (
            "    try:\n"
            f"        return open({where}).read()\n"
            "    except Exception as e:\n"
            "        return str(e)\n"
        ),
    }[how]
    code = (
        ("import pathlib\n" if how == "pathlib" else "")
        + "def run(tools, args):\n"
        + '    tools.call("alpha/fetch", {"n": 1})\n'
        + body
    )
    capsys.readouterr()
    exit_code = _run(tmp_path, code)
    captured = capsys.readouterr()
    if how == "caught":
        assert exit_code == 0, captured.err
        assert json.loads(captured.out).startswith("Permission denied")
    else:
        assert exit_code == 1
        assert "PermissionError" in captured.err
    written = [tmp_path / "r.jsonl", *(p for p in _root(tmp_path).rglob("*") if p.is_file())]
    texts = [captured.out, captured.err, *(p.read_text(encoding="utf-8") for p in written)]
    for line in pem_lines:
        assert all(line not in text for text in texts)


def test_commands_alone_take_a_program_to_a_reviewed_run(tmp_path, monkeypatch, capsys):
    """Fails if the commands alone cannot create a key, show, sign, promote and rerun a kept
    program, if the prompt comes before what is signed, or if signing changes the kept file."""
    path, doc = _keep(tmp_path, monkeypatch)
    name, digest = doc["name"], doc["code_sha256"]
    before = path.read_bytes()
    _create(tmp_path)
    capsys.readouterr()
    assert _invoke(["show-kept-program", name, _VERSION]) == 0
    assert _fetch_code(1) in capsys.readouterr().out

    approval = tmp_path / "approval.json"
    code, shown = operator_terminal.run(tmp_path, _sign_argv(name, approval), [_P])
    assert code == 0, shown
    _assert_no_secret(tmp_path, shown)
    assert shown.count(_PROMPT) == 1
    prompt_at = shown.index(_PROMPT)
    signing = f'signing: "{name}" "{_VERSION}" code_sha256={digest}\n'
    assert 0 <= shown.find(_fetch_code(1)) < shown.find(signing) < prompt_at
    assert _mode(approval) == 0o600
    assert json.loads(approval.read_text(encoding="ascii"))["code_sha256"] == digest
    assert path.read_bytes() == before

    assert _invoke(_promote_argv(tmp_path, name, approval)) == 0
    promoted = json.loads(path.read_text(encoding="utf-8"))
    assert promoted["trust_tier"] == "promoted_reviewed"
    capsys.readouterr()
    assert _invoke(_rerun_argv(tmp_path, name)) == 0
    assert json.loads(capsys.readouterr().out) == 1


@pytest.mark.parametrize("promoted", [False, True], ids=["before_promotion", "after_promotion"])
def test_code_changed_after_signing_is_refused(tmp_path, monkeypatch, capsys, promoted):
    """Fails if a signed approval still promotes, or still runs, a program whose code and
    stored digests were changed after signing."""
    path, doc = _keep(tmp_path, monkeypatch)
    operator_key.create_pair(_P.encode())
    approval = tmp_path / "approval.json"
    code, shown = operator_terminal.run(tmp_path, _sign_argv(doc["name"], approval), [_P])
    assert code == 0, shown
    promote = _promote_argv(tmp_path, doc["name"], approval)
    if promoted:
        assert _invoke(promote) == 0
    _rewrite(path, _fetch_code(2))
    changed = path.read_bytes()
    capsys.readouterr()
    if promoted:
        assert _invoke(_rerun_argv(tmp_path, doc["name"])) != 0
    else:
        assert _invoke(promote) == 1
    captured = capsys.readouterr()
    assert "code_hash_mismatch" in captured.err
    assert captured.out == ""
    assert path.read_bytes() == changed


def test_the_code_shown_is_the_code_signed(tmp_path, monkeypatch, capsys):
    """Fails if signing reads the kept file again after showing it, so that a file changed
    during the prompt gets its new code approved."""
    path, doc = _keep(tmp_path, monkeypatch)
    operator_key.create_pair(_P.encode())
    rewritten = []

    def swap(*, confirm: bool) -> bytes:
        assert confirm is False
        rewritten.append(_rewrite(path, _fetch_code(2)))
        return _P.encode()

    monkeypatch.setattr(operator_key, "require_terminal", lambda: None)
    monkeypatch.setattr(operator_key, "read_passphrase", swap)
    approval = tmp_path / "approval.json"
    capsys.readouterr()
    assert _invoke(_sign_argv(doc["name"], approval)) == 0
    out = capsys.readouterr().out
    (shown,) = re.findall(r"^signing: .* code_sha256=(\w+)$", out, re.MULTILINE)
    signed = json.loads(approval.read_text(encoding="ascii"))["code_sha256"]
    assert signed == shown == doc["code_sha256"]
    assert rewritten and rewritten != [signed]


@pytest.mark.parametrize(
    ("case", "answers"),
    [
        ("passphrase_wrong", [_OTHER]),
        ("key_missing", []),
        ("kept_not_found", []),
        ("signature_invalid", [_P]),
        ("inside_repository", []),
    ],
)
def test_sign_refusals_write_no_approval(tmp_path, monkeypatch, case, answers):
    """Fails if a signing that must be refused exits 0, gives another reason, writes an
    approval, or shows a passphrase or key line."""
    _, doc = _keep(tmp_path, monkeypatch)
    name = doc["name"]
    repo = tmp_path / "repo"
    repo.mkdir()
    approval = tmp_path / "approval.json"
    if case != "key_missing":
        operator_key.create_pair(_P.encode())
    if case == "kept_not_found":
        name = "kept.get_" + "0" * 64
    if case == "signature_invalid":
        other = Ed25519PrivateKey.generate().public_key()
        _public(tmp_path).write_bytes(other.public_bytes(Encoding.Raw, PublicFormat.Raw))
    if case == "inside_repository":
        approval = repo / "approval.json"
    code, shown = operator_terminal.run(tmp_path, _sign_argv(name, approval), answers, repo=repo)
    assert code == 1
    assert f"refused: {case}\n" in shown
    _assert_no_secret(tmp_path, shown)
    assert not approval.exists()


def test_existing_approval_is_never_overwritten(tmp_path, monkeypatch):
    """Fails if signing prompts for, or overwrites, an approval path that is already taken."""
    _, doc = _keep(tmp_path, monkeypatch)
    operator_key.create_pair(_P.encode())
    approval = tmp_path / "approval.json"
    approval.write_bytes(b"existing approval")
    code, shown = operator_terminal.run(tmp_path, _sign_argv(doc["name"], approval), [])
    assert code == 1
    assert "refused: approval_exists\n" in shown
    assert _PROMPT not in shown
    _assert_no_secret(tmp_path, shown)
    assert approval.read_bytes() == b"existing approval"


def test_setup_doc_gives_the_commands_in_order():
    """Fails if the approval section of docs/SETUP.md drops, reorders or misspells a command,
    or does not name where the private key is kept."""
    text = _SETUP.read_text(encoding="utf-8")
    section = text.split("\n## Approving a kept program\n")[1].split("\n## ")[0]
    fenced = "\n".join(re.findall(r"^ *```\n(.*?)^ *```$", section, re.MULTILINE | re.DOTALL))
    commands = [shlex.split(line) for line in fenced.splitlines() if "ad-mcp " in line]
    assert all(words[:3] == ["uv", "run", "ad-mcp"] for words in commands)
    parsed = [cli._build_parser().parse_args(words[3:]).command for words in commands]
    assert parsed == [
        "create-operator-key",
        "show-kept-program",
        "sign-kept-program",
        "promote-kept-program",
    ]
    assert "ad-mcp-operator-private/approval.key" in section
