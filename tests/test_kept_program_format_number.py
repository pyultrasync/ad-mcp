"""Hermetic tests for ``format_number``, the format of one kept program file.

A new file holds the known number, a file without one is read as the first format, and a file
with any other value is refused by every reader without repeating the value. The store, keys and
records are under tmp_path, upstreams are stdio stubs, keys are generated at test time and
nothing is committed. Synthetic data only.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from reviewed_signing import reviewed_entry, signed_approval, trust_public_key
from test_kept_programs import _fetch_code, _invoke, _ready, _root, _run
from test_operator_key import _P
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls

from ad_mcp import erase_records, kept_approval, kept_programs, operator_key, store

_VERSION = "1.0.0"
_REASON = "unknown_format_number"
_NUMBER = 987654321
_MARKER = "synthetic-format-marker"


@pytest.fixture(autouse=True)
def _pinned(monkeypatch, tmp_path):
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")
    folder = tmp_path / "home" / "ad-mcp-records"
    monkeypatch.setattr(erase_records, "records_folder", lambda: folder)
    monkeypatch.setattr(operator_key, "require_terminal", lambda: None)
    monkeypatch.setattr(operator_key, "_ask", lambda prompt: _P)


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, doc: object) -> None:
    path.write_text(json.dumps(doc), encoding="utf-8")


def _without_number(doc: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in doc.items() if k != "format_number"}


def _keep_one(tmp_path: Path, monkeypatch) -> tuple[Path, Path, dict[str, Any]]:
    """Keep one program through run-attended-code; return the stubs root, its file and entry."""
    root = _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _fetch_code(1)) == 0
    (path,) = _root(tmp_path).glob("*.json")
    return root, path, _read(path)


def _promote_argv(name: str, approval: Path, record: Path) -> list[str]:
    argv = ["promote-kept-program", name, _VERSION, "--approval", str(approval)]
    return [*argv, "--record", str(record)]


def test_new_keep_writes_the_known_number(tmp_path, monkeypatch):
    """Fails if a newly kept file does not hold the known format number as an integer."""
    _, _, doc = _keep_one(tmp_path, monkeypatch)
    assert type(doc["format_number"]) is int
    assert doc["format_number"] == kept_programs.FORMAT_NUMBER == 1


@pytest.mark.parametrize("numbered", [True, False], ids=["numbered", "no_number"])
def test_promotion_leaves_the_number_as_it_is(tmp_path, monkeypatch, numbered):
    """Fails if promotion adds, drops or changes the format number, or changes any field but the
    tier and the approval."""
    _, path, before = _keep_one(tmp_path, monkeypatch)
    if not numbered:
        before = _without_number(before)
        _write(path, before)
    approval, key = signed_approval(before, tmp_path)
    trust_public_key(key)
    approval_path = tmp_path / "approval.json"
    _write(approval_path, approval)
    argv = _promote_argv(before["name"], approval_path, tmp_path / "promo.jsonl")
    assert _invoke(argv) == 0
    promoted = _read(path)
    assert promoted == {**before, "trust_tier": "promoted_reviewed", "approval": approval}
    assert ("format_number" in promoted) is numbered


def _full_pass(tmp_path: Path, path: Path, name: str, label: str, capsys) -> dict[str, Any]:
    """Run every command on the kept file; return what each gave, with ``label`` taken out."""
    approval, promo = tmp_path / f"{label}.json", tmp_path / f"{label}-promo.jsonl"
    rerun = ["run-attended-code", "--kept", name, _VERSION, "--record"]
    before = path.read_bytes()
    seen: dict[str, Any] = {}

    def step(key: str, argv: list[str]) -> str:
        code = _invoke(argv)
        shown = capsys.readouterr()
        assert code == 0, shown.err
        seen[key] = (code, shown.out.replace(label, "LABEL"), shown.err.replace(label, "LABEL"))
        return shown.out

    step("list", ["list-kept-programs"])
    step("show", ["show-kept-program", name, _VERSION])
    step("sign", ["sign-kept-program", name, _VERSION, "--approval", str(approval)])
    step("run", [*rerun, str(tmp_path / f"{label}-first.jsonl")])
    assert path.read_bytes() == before
    printed = json.loads(step("promote", _promote_argv(name, approval, promo)))
    (event,) = _events(promo, "promotion")
    assert printed == event
    # The rest of the event is its own id and time.
    fields = {k: event[k] for k in ("kind", "operation", "detail")}
    seen["promote"] = (seen["promote"][0], fields, seen["promote"][2])
    step("run_promoted", [*rerun, str(tmp_path / f"{label}-second.jsonl")])
    return seen


def test_file_without_a_number_works_as_a_numbered_one(tmp_path, monkeypatch, capsys):
    """Fails if any command treats a file with no format number differently from the same file
    with the known number, or if listing, showing, signing or running rewrites either."""
    _, path, doc = _keep_one(tmp_path, monkeypatch)
    operator_key.create_pair(_P.encode())
    capsys.readouterr()
    numbered = _full_pass(tmp_path, path, doc["name"], "pass-one", capsys)
    _write(path, _without_number(doc))
    plain = _full_pass(tmp_path, path, doc["name"], "pass-two", capsys)
    assert plain == numbered
    assert "format_number" not in _read(path)


@pytest.mark.parametrize(
    "value",
    [_NUMBER, _MARKER, None, True, 1.0, [_MARKER]],
    ids=["other_int", "string", "null", "true", "float", "list"],
)
def test_unknown_number_refused_everywhere(tmp_path, monkeypatch, capsys, value):
    """Fails if any command accepts a file with an unknown format number, gives another reason,
    repeats the value, writes a page or an approval, calls a tool or changes the file."""
    root, path, doc = _keep_one(tmp_path, monkeypatch)
    name = doc["name"]
    operator_key.create_pair(_P.encode())
    valid, key = signed_approval(doc, tmp_path)
    trust_public_key(key)
    approval = tmp_path / "valid-approval.json"
    _write(approval, valid)
    _write(path, {**doc, "format_number": value})
    before, calls = path.read_bytes(), _calls(root, "alpha")
    page, signed, as_agent = (tmp_path / n for n in ("page.html", "op.json", "agent.json"))
    promo, rerun, served = (tmp_path / n for n in ("promo.jsonl", "rerun.jsonl", "served.jsonl"))
    program = [name, _VERSION]
    quoted = f'"{name}" "{_VERSION}"'
    cases = [
        (["list-kept-programs"], 1, f"bad_file: {path.name}: {_REASON}"),
        (["show-kept-program", *program], 2, f"{_REASON}: {quoted}"),
        (["write-kept-program-page", *program, "--out", str(page)], 2, f"{_REASON}: {quoted}"),
        (["sign-kept-program", *program, "--approval", str(signed)], 1, f"refused: {_REASON}"),
        (
            ["sign-kept-program-as-agent", *program, "--approval", str(as_agent)],
            1,
            f"refused: {_REASON}",
        ),
        (["run-attended-code", "--kept", *program, "--record", str(rerun)], 2, _REASON),
        (_promote_argv(name, approval, promo), 1, f"refused: {_REASON}"),
    ]
    capsys.readouterr()
    for argv, code, line in cases:
        assert _invoke(argv) == code, argv[0]
        shown = capsys.readouterr()
        assert shown.out == ""
        assert shown.err == f"ad-mcp: {argv[0]}: {line}\n"
    with pytest.raises(kept_programs.KeptRunRefused) as caught:
        kept_programs.run_reviewed(served, name, _VERSION, {})
    assert caught.value.reason == _REASON
    shown = capsys.readouterr()
    assert shown.out == shown.err == ""

    assert not any(p.exists() for p in (page, signed, as_agent))
    for record_path in (promo, served):
        (event,) = _events(record_path, "refusal")
        assert event["error_type"] == _REASON
    for record_path in tmp_path.rglob("*.jsonl"):
        text = record_path.read_text(encoding="utf-8")
        assert _MARKER not in text
        assert str(_NUMBER) not in text
    for record_path in (promo, rerun, served):
        assert _events(record_path, "promotion") == []
    assert _calls(root, "alpha") == calls
    assert path.read_bytes() == before


def test_search_skips_an_unknown_number(tmp_path, monkeypatch):
    """Fails if a search returns a program whose file has an unknown format number, or drops the
    other program that matches."""
    _ready(tmp_path, monkeypatch)
    for n in (1, 2):
        assert _run(tmp_path, _fetch_code(n)) == 0
    first, second = sorted(_root(tmp_path).glob("*.json"))
    for path in (first, second):
        _write(path, {**_read(path), "need": "count synthetic widgets"})
    names = {_read(path)["name"] for path in (first, second)}
    assert {r["name"] for r in kept_programs.search(_root(tmp_path), "widgets")} == names
    _write(first, {**_read(first), "format_number": 2})
    (found,) = kept_programs.search(_root(tmp_path), "widgets")
    assert found["name"] == _read(second)["name"]


def test_format_checked_before_the_other_fields(tmp_path):
    """Fails if a file of a later format is reported as damaged because its fields differ."""
    root = _root(tmp_path)
    root.mkdir(parents=True)
    name = "kept.get_" + "0" * 64
    path = root / f"{name}@{_VERSION}.json"
    _write(path, {"format_number": 2})
    assert kept_programs.list_kept(root) == (
        [],
        [store.BadStoreFile(path.name, store.BadFileReason.UNKNOWN_FORMAT)],
    )
    with pytest.raises(kept_programs.KeptLoadError) as caught:
        kept_programs.load(root, name, _VERSION)
    assert caught.value.reason is kept_programs.LoadRefusal.UNKNOWN_FORMAT


def test_approval_in_the_earlier_form_still_verifies(tmp_path, monkeypatch):
    """Fails if the signed bytes or the approval's keys changed, so that an approval signed
    before the format number existed no longer verifies."""
    _, path, doc = _keep_one(tmp_path, monkeypatch)
    _write(path, _without_number(doc))
    entry = kept_programs.load(_root(tmp_path), doc["name"], _VERSION)
    assert "format_number" not in entry
    # Written out here on purpose: these are the bytes signed before the change.
    body = {
        "code_sha256": entry["code_sha256"],
        "name": entry["name"],
        "tier": "promoted_reviewed",
        "version": _VERSION,
    }
    payload = "ad-mcp/reviewed-approval/v1\n" + json.dumps(body, separators=(",", ":"))
    key = Ed25519PrivateKey.generate()
    trust_public_key(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    signature = base64.b64encode(key.sign(payload.encode("ascii"))).decode("ascii")
    approval = {**body, "signature": signature}
    assert kept_approval.check(entry, approval, _root(tmp_path)) == kept_approval.Approved(
        kept_approval.ApproverKind.OPERATOR
    )
    made = reviewed_entry(entry, tmp_path)["approval"]
    assert set(made) == {"name", "version", "code_sha256", "tier", "signature"}
