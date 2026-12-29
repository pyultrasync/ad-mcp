"""Hermetic tests for promoting a kept model-written program with a signed approval.

Fails if an operator-signed approval naming a kept program's exact code hash does not raise it
to the reviewed tier with one value-free event, if any other approval is not refused with one
value-free event and no change to the kept file, or if a promoted program's rerun escapes any
code-run condition. Keys are generated at test time through tests/reviewed_signing.py; nothing
is committed. Synthetic data only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from reviewed_signing import signed_approval, trust_public_key
from test_kept_programs import _fetch_code, _invoke, _root, _run
from test_run_attended_code import _ADMITTED_CODE, _DECLARED, _SENTINEL
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls, _repin, _setup

from ad_mcp import contract, kept_programs, promotion_events, reviewed_approval, spend_ledger

_WRITE_TOOL = {"alpha": {"code_runs_allowed": True, "tools": {"fetch": {"read_only": False}}}}
_DETAIL_KEYS = {"reason", "to_trust_tier", "from_trust_tier", "code_origin", "approver_kind"}


@pytest.fixture(autouse=True)
def _opt_in_off(monkeypatch):
    # Promotion and the kept rerun must not depend on this setting; keep it off.
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")


def _kept_entry(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    (path,) = sorted(_root(tmp_path).glob("*.json"))
    return path, json.loads(path.read_text(encoding="utf-8"))


def _ready(tmp_path: Path, monkeypatch) -> Path:
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    return root


def _promote(tmp_path: Path, record_path: Path, doc: dict[str, Any]) -> dict[str, Any]:
    approval, key = signed_approval(doc, tmp_path)
    trust_public_key(key)
    return kept_programs.promote(
        _root(tmp_path), record_path, doc["name"], "1.0.0", approval=approval
    )


def _keep_write_program(tmp_path: Path, monkeypatch) -> Path:
    root = _setup(tmp_path, monkeypatch, _WRITE_TOOL)
    _repin(tmp_path, "alpha")
    c = _fetch_code(1)
    kept_programs.keep(
        _root(tmp_path),
        {"code": c, "code_sha256": contract.code_sha256(c), "trust_tier": "generated_unreviewed"},
        ["alpha/fetch"],
        None,
    )
    return root


def _set_fields(path: Path, **fields: str) -> None:
    doc = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**doc, **fields}), encoding="utf-8")


def _rerun(name: str, rec2: Path, *extra: str) -> int:
    return _invoke(["run-attended-code", "--kept", name, "1.0.0", "--record", str(rec2), *extra])


def test_valid_approval_promotes_upstream_caller(tmp_path, monkeypatch):
    """Fails if a valid signed approval does not raise a kept upstream caller to the reviewed
    tier with exactly one value-free promotion event and nothing in the promotion ledger."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _fetch_code(1)) == 0
    path, doc = _kept_entry(tmp_path)
    promo = tmp_path / "promo.jsonl"
    approval, key = signed_approval(doc, tmp_path)
    trust_public_key(key)
    kept_programs.promote(_root(tmp_path), promo, doc["name"], "1.0.0", approval=approval)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["trust_tier"] == "promoted_reviewed"
    assert stored["approval"] == approval
    assert stored["called_tools"] == ["alpha/fetch"]
    (event,) = _events(promo, "promotion")
    assert event["error_type"] is None
    assert event["detail"] == {
        "from_trust_tier": "generated_unreviewed",
        "to_trust_tier": "promoted_reviewed",
        "code_origin": "model_written",
        "approver_kind": "operator",
    }
    assert event["operation"] == {
        "name": doc["name"],
        "version": doc["version"],
        "code_sha256": doc["code_sha256"],
    }
    assert _events(promo, "refusal") == []
    assert not promotion_events.ledger_path().exists()


def test_promoted_still_marked_model_written(tmp_path, monkeypatch):
    """Fails if promotion clears the model-written mark, changes the embedded operation, or
    leaves the promoted program unlisted or unloadable."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _fetch_code(1)) == 0
    path, doc = _kept_entry(tmp_path)
    _promote(tmp_path, tmp_path / "promo.jsonl", doc)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["code_origin"] == "model_written"
    assert stored["operation"] == doc["operation"]
    entries, problems = kept_programs.list_kept(_root(tmp_path))
    assert problems == []
    assert entries[0]["code_origin"] == "model_written"
    assert entries[0]["trust_tier"] == "promoted_reviewed"
    kept_programs.load(_root(tmp_path), doc["name"], "1.0.0")


def test_other_code_hash_refused(tmp_path, monkeypatch):
    """Fails if an approval naming another code hash promotes the program, changes its file,
    or is not recorded as exactly one refusal event."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _fetch_code(1)) == 0
    path, doc = _kept_entry(tmp_path)
    before = path.read_bytes()
    other = {**doc, "code_sha256": contract.code_sha256(_fetch_code(2))}
    approval, key = signed_approval(other, tmp_path)
    trust_public_key(key)
    promo = tmp_path / "promo.jsonl"
    with pytest.raises(kept_programs.KeptPromotionRefused) as caught:
        kept_programs.promote(
            _root(tmp_path), promo, doc["name"], "1.0.0", approval=approval
        )
    assert caught.value.reason == "code_hash_mismatch"
    assert path.read_bytes() == before
    (refusal,) = _events(promo, "refusal")
    assert refusal["error_type"] == "code_hash_mismatch"
    assert _events(promo, "promotion") == []


def test_other_key_refused(tmp_path, monkeypatch):
    """Fails if an approval signed by a key other than the trusted key promotes the
    program, changes its file, or is not recorded as exactly one refusal event."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _fetch_code(1)) == 0
    path, doc = _kept_entry(tmp_path)
    before = path.read_bytes()
    approval, _ = signed_approval(doc, tmp_path / "a")
    _, other_key = signed_approval(doc, tmp_path / "b")
    trust_public_key(other_key)
    promo = tmp_path / "promo.jsonl"
    with pytest.raises(kept_programs.KeptPromotionRefused) as caught:
        kept_programs.promote(
            _root(tmp_path), promo, doc["name"], "1.0.0", approval=approval
        )
    assert caught.value.reason == reviewed_approval.RefusalReason.SIGNATURE_INVALID.value
    assert caught.value.reason == "signature_invalid"
    assert path.read_bytes() == before
    assert len(_events(promo, "refusal")) == 1
    assert _events(promo, "promotion") == []


def test_unknown_and_already_reviewed_refused_one_event_each(tmp_path, monkeypatch):
    """Fails if promoting an unknown name or an already reviewed program is not refused with
    exactly one refusal event, or if the second promotion changes the kept file."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _fetch_code(1)) == 0
    path, doc = _kept_entry(tmp_path)

    unknown = {**doc, "name": "kept.get_" + "0" * 64}
    approval, key = signed_approval(unknown, tmp_path / "u")
    trust_public_key(key)
    rec_unknown = tmp_path / "unknown.jsonl"
    with pytest.raises(kept_programs.KeptPromotionRefused) as caught:
        kept_programs.promote(
            _root(tmp_path),
            rec_unknown,
            unknown["name"],
            "1.0.0",
            approval=approval,
        )
    assert caught.value.reason == "kept_not_found"
    assert len(_events(rec_unknown, "refusal")) == 1

    _promote(tmp_path, tmp_path / "promo.jsonl", doc)
    before = path.read_bytes()
    third = tmp_path / "third.jsonl"
    approval, _ = signed_approval(doc, tmp_path / "again")
    with pytest.raises(kept_programs.KeptPromotionRefused) as caught:
        kept_programs.promote(
            _root(tmp_path), third, doc["name"], "1.0.0", approval=approval
        )
    assert caught.value.reason == "kept_already_reviewed"
    assert len(_events(third, "refusal")) == 1
    assert _events(third, "promotion") == []
    assert path.read_bytes() == before


def test_events_value_free(tmp_path, monkeypatch, capsys):
    """Fails if a promotion or a refused promotion records an argument or result value, or
    carries a detail key outside the fixed set."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _ADMITTED_CODE, f"--arg=n={_SENTINEL}") == 0
    capsys.readouterr()
    _, doc = _kept_entry(tmp_path)
    promo = tmp_path / "promo.jsonl"
    other = {**doc, "code_sha256": contract.code_sha256(_fetch_code(2))}
    approval, key = signed_approval(other, tmp_path / "wrong")
    trust_public_key(key)
    with pytest.raises(kept_programs.KeptPromotionRefused):
        kept_programs.promote(
            _root(tmp_path), promo, doc["name"], "1.0.0", approval=approval
        )
    _promote(tmp_path, promo, doc)
    assert str(_SENTINEL) not in promo.read_text(encoding="utf-8")
    events = _events(promo, "refusal") + _events(promo, "promotion")
    assert len(events) == 2
    for event in events:
        assert set(event["detail"]) <= _DETAIL_KEYS


def test_cli_promote_kept_program(tmp_path, monkeypatch, capsys):
    """Fails if `ad-mcp promote-kept-program` does not refuse a wrong-hash approval with exit 1
    and a typed reason, or does not promote with a valid approval and print the event."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _fetch_code(1)) == 0
    _, doc = _kept_entry(tmp_path)
    record_path = str(tmp_path / "promo.jsonl")

    def files(operation: dict[str, Any], label: str) -> str:
        approval, key = signed_approval(operation, tmp_path / label)
        approval_path = tmp_path / f"{label}-approval.json"
        approval_path.write_text(json.dumps(approval), encoding="utf-8")
        trust_public_key(key)
        return str(approval_path)

    capsys.readouterr()
    wrong = files({**doc, "code_sha256": contract.code_sha256(_fetch_code(2))}, "wrong")
    argv = ["promote-kept-program", doc["name"], "1.0.0"]
    tail = ["--record", record_path]
    assert _invoke([*argv, "--approval", wrong, *tail]) == 1
    assert "refused: code_hash_mismatch" in capsys.readouterr().err
    good = files(doc, "good")
    assert _invoke([*argv, "--approval", good, *tail]) == 0
    assert json.loads(capsys.readouterr().out)["kind"] == "promotion"


def test_promoted_rerun_counts_like_unpromoted(tmp_path, monkeypatch, capsys):
    """Fails if a promoted program's rerun is not counted against its upstream exactly as an
    unpromoted rerun is, is not marked model-written, or rewrites the stored tier."""
    root = _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _fetch_code(1)) == 0
    assert spend_ledger.count("alpha") == 1
    path, doc = _kept_entry(tmp_path)
    _promote(tmp_path, tmp_path / "promo.jsonl", doc)
    capsys.readouterr()
    rec2 = tmp_path / "rerun.jsonl"
    assert _rerun(doc["name"], rec2) == 0
    assert json.loads(capsys.readouterr().out) == 1
    assert spend_ledger.count("alpha") == 2
    assert len(_calls(root, "alpha").splitlines()) == 2
    assert len(_events(rec2, "reuse_hit")) == 1
    attempts = _events(rec2, "attempt")
    assert attempts
    assert all(a["code_origin"] == "model_written" for a in attempts)
    assert json.loads(path.read_text(encoding="utf-8"))["trust_tier"] == "promoted_reviewed"


def test_promoted_rerun_value_free(tmp_path, monkeypatch, capsys):
    """Fails if a promoted program's rerun, its promotion record or its kept file holds an
    argument or result value."""
    _ready(tmp_path, monkeypatch)
    assert _run(tmp_path, _ADMITTED_CODE, f"--arg=n={_SENTINEL}") == 0
    path, doc = _kept_entry(tmp_path)
    promo = tmp_path / "promo.jsonl"
    _promote(tmp_path, promo, doc)
    capsys.readouterr()
    rec2 = tmp_path / "rerun.jsonl"
    assert _rerun(doc["name"], rec2, f"--arg=n={_SENTINEL}") == 0
    assert str(_SENTINEL) not in rec2.read_text(encoding="utf-8")
    assert str(_SENTINEL) not in promo.read_text(encoding="utf-8")
    assert str(_SENTINEL) not in path.read_text(encoding="utf-8")


def test_promoted_write_tool_refused_with_writes_enabled(tmp_path, monkeypatch, capsys):
    """Fails if a promoted program calling a tool declared not read-only is not refused before
    any call while AD_MCP_WRITES_ENABLED is on."""
    root = _keep_write_program(tmp_path, monkeypatch)
    _, doc = _kept_entry(tmp_path)
    _promote(tmp_path, tmp_path / "promo.jsonl", doc)
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    capsys.readouterr()
    rec2 = tmp_path / "rerun.jsonl"
    assert _rerun(doc["name"], rec2) == 1
    assert "failed: code_run_write_attempted" in capsys.readouterr().err
    assert _calls(root, "alpha") == ""
    assert _events(rec2, "reuse_hit") == []


def test_flipped_tier_write_tool_still_refused(tmp_path, monkeypatch, capsys):
    """Fails if a kept file edited by hand to the reviewed tier with no signed approval is
    run at all, or lets a write tool be called while AD_MCP_WRITES_ENABLED is on."""
    root = _keep_write_program(tmp_path, monkeypatch)
    path, doc = _kept_entry(tmp_path)
    _set_fields(path, trust_tier=reviewed_approval.REVIEWED_TIER)
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    capsys.readouterr()
    assert _rerun(doc["name"], tmp_path / "rerun.jsonl") == 2
    assert "approval_missing" in capsys.readouterr().err
    assert _calls(root, "alpha") == ""


def test_gating_keys_on_mark_not_tier(tmp_path, monkeypatch, capsys):
    """Fails if a reviewed-tier kept program is not counted per call like any model-written
    run, or if an entry whose model-written mark is edited away is not refused before any call."""
    root = _ready(tmp_path, monkeypatch)
    c = _fetch_code(1)
    kept_programs.keep(
        _root(tmp_path),
        {"code": c, "code_sha256": contract.code_sha256(c), "trust_tier": "generated_unreviewed"},
        ["alpha/fetch"],
        None,
    )
    path, doc = _kept_entry(tmp_path)
    _promote(tmp_path, tmp_path / "promo.jsonl", doc)
    assert spend_ledger.count("alpha") == 0
    rec2 = tmp_path / "rerun.jsonl"
    assert _rerun(doc["name"], rec2) == 0
    assert spend_ledger.count("alpha") == 1
    assert _rerun(doc["name"], rec2) == 0
    assert spend_ledger.count("alpha") == 2
    _set_fields(path, code_origin="operator")
    with pytest.raises(kept_programs.KeptLoadError) as caught:
        kept_programs.load(_root(tmp_path), doc["name"], "1.0.0")
    assert caught.value.reason is kept_programs.LoadRefusal.BAD_ENTRY
    capsys.readouterr()
    assert _rerun(doc["name"], rec2) == 2
    assert len(_calls(root, "alpha").splitlines()) == 2
