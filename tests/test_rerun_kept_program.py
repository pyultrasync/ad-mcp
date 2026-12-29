"""Hermetic tests for `ad-mcp run-attended-code --kept NAME VERSION`, rerunning a kept program.

Fails if a kept model-written program cannot be rerun by name with no model call and no approval,
if a rerun writes a value into its record, or if a write tool, a drifted or changed upstream, an
undeclared upstream or a spent call total is not refused before any call with no reuse_hit.
Synthetic data only.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest
from test_kept_programs import _fetch_code, _invoke, _root, _run
from test_run_attended_code import _ADMITTED_CODE, _DECLARED, _SENTINEL
from test_run_attended_code_reuse import _redescribe
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls, _repin, _setup

from ad_mcp import (
    cli,
    contract,
    cs_model_client,
    external_config,
    kept_programs,
    reviewed_approval,
    spend_ledger,
    tool_pins,
)


@pytest.fixture(autouse=True)
def _opt_in_off(monkeypatch):
    # The kept rerun must not depend on this setting; keep it off.
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")


def _kept(tmp_path: Path) -> tuple[str, str]:
    (path,) = sorted(_root(tmp_path).glob("*.json"))
    name, version = path.stem.split("@")
    return name, version


def _rerun(tmp_path: Path, name: str, *extra: str) -> tuple[int, Path]:
    rec2 = tmp_path / "rerun.jsonl"
    argv = ["run-attended-code", "--kept", name, "1.0.0", "--record", str(rec2), *extra]
    return _invoke(argv), rec2


def test_fresh_entry_reruns_kept_program(tmp_path, monkeypatch, capsys):
    """Fails if a fresh command-line rerun of a kept program does not run it once, with one
    value-free reuse_hit naming it, no generation and one more call counted against alpha."""
    root = _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    assert _run(tmp_path, _fetch_code(1)) == 0
    capsys.readouterr()
    name, version = _kept(tmp_path)
    assert version == "1.0.0"
    code, rec2 = _rerun(tmp_path, name)
    assert code == 0
    assert json.loads(capsys.readouterr().out) == 1
    hits = _events(rec2, "reuse_hit")
    assert len(hits) == 1
    assert hits[0]["detail"] == {"name": name, "version": "1.0.0", "upstreams": ["alpha"]}
    assert _events(rec2, "generation") == []
    assert len(_calls(root, "alpha").splitlines()) == 2
    assert spend_ledger.count("alpha") == 2


def test_reuse_hit_value_free(tmp_path, monkeypatch, capsys):
    """Fails if a rerun's record holds an argument or result value."""
    _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    assert _run(tmp_path, _ADMITTED_CODE, f"--arg=n={_SENTINEL}") == 0
    capsys.readouterr()
    name, _ = _kept(tmp_path)
    code, rec2 = _rerun(tmp_path, name, f"--arg=n={_SENTINEL}")
    assert code == 0
    assert len(_events(rec2, "reuse_hit")) == 1
    assert str(_SENTINEL) not in rec2.read_text(encoding="utf-8")


def test_no_model_call_no_approval(tmp_path, monkeypatch, capsys):
    """Fails if a kept rerun calls the model client or asks for a signed approval."""
    _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    assert _run(tmp_path, _fetch_code(1)) == 0
    capsys.readouterr()
    name, _ = _kept(tmp_path)

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("a kept rerun must not reach this")

    monkeypatch.setattr(reviewed_approval, "verify", _forbidden)
    for attr, obj in vars(cs_model_client).items():
        if inspect.isfunction(obj) and obj.__module__ == cs_model_client.__name__:
            monkeypatch.setattr(cs_model_client, attr, _forbidden)
    rec2 = tmp_path / "rerun.jsonl"
    result = cli.rerun_kept_program(name, "1.0.0", {}, external_config.load_upstreams(), rec2)
    assert result.ok is True


def test_write_tool_refused_with_writes_enabled(tmp_path, monkeypatch, capsys):
    """Fails if a kept program calling a tool declared not read-only is not refused before any
    call while AD_MCP_WRITES_ENABLED is on."""
    root = _setup(
        tmp_path,
        monkeypatch,
        {"alpha": {"code_runs_allowed": True, "tools": {"fetch": {"read_only": False}}}},
    )
    _repin(tmp_path, "alpha")
    code = _fetch_code(1)
    kept_programs.keep(
        _root(tmp_path),
        {
            "code": code,
            "code_sha256": contract.code_sha256(code),
            "trust_tier": "generated_unreviewed",
        },
        ["alpha/fetch"],
        None,
    )
    name, _ = _kept(tmp_path)
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    exit_code, rec2 = _rerun(tmp_path, name)
    assert exit_code == 1
    assert "failed: code_run_write_attempted" in capsys.readouterr().err
    assert _events(rec2, "reuse_hit") == []
    assert _calls(root, "alpha") == ""


def _mutate_drift(tmp_path: Path, root: Path) -> None:
    _redescribe(root)


def _mutate_identity(tmp_path: Path, root: Path) -> None:
    pins = tmp_path / "pins.json"
    tool_pins.write_pins(pins, "alpha", tool_pins.read_pins(pins, "alpha"), identity="0" * 64)


def _mutate_undeclared(tmp_path: Path, root: Path) -> None:
    config = tmp_path / "external-server.json"
    doc = json.loads(config.read_text(encoding="utf-8"))
    doc["servers"]["alpha"].pop("code_runs_allowed")
    config.write_text(json.dumps(doc), encoding="utf-8")


def _mutate_none(tmp_path: Path, root: Path) -> None:
    pass


@pytest.mark.parametrize(
    ("entries", "mutate", "reason"),
    [
        (_DECLARED, _mutate_drift, "code_run_pin_mismatch"),
        (_DECLARED, _mutate_identity, "discovered_identity_changed"),
        (_DECLARED, _mutate_undeclared, "code_run_upstream_not_declared"),
        (
            {"alpha": {"code_runs_allowed": True, "code_call_bound": 1}},
            _mutate_none,
            "code_call_bound_reached",
        ),
    ],
    ids=["drift", "identity", "undeclared", "spent"],
)
def test_refused_before_any_call(tmp_path, monkeypatch, capsys, entries, mutate, reason):
    """Fails if a drifted description, a changed upstream identity, an undeclared upstream or a
    spent call total does not refuse a kept rerun with its typed reason before any call, with one
    result event and no reuse_hit."""
    root = _setup(tmp_path, monkeypatch, entries)
    _repin(tmp_path, "alpha")
    assert _run(tmp_path, _fetch_code(1)) == 0
    capsys.readouterr()
    name, _ = _kept(tmp_path)
    before = len(_calls(root, "alpha").splitlines())
    mutate(tmp_path, root)
    exit_code, rec2 = _rerun(tmp_path, name)
    assert exit_code == 1
    assert reason in capsys.readouterr().err
    assert _events(rec2, "reuse_hit") == []
    assert [e["error_type"] for e in _events(rec2, "result")] == [reason]
    assert len(_calls(root, "alpha").splitlines()) == before


def test_unknown_kept_program(tmp_path, monkeypatch, capsys):
    """Fails if an unknown kept name is not refused kept_not_found with exit 2 and no record."""
    _setup(tmp_path, monkeypatch, _DECLARED)
    exit_code, rec2 = _rerun(tmp_path, "kept.get_" + "0" * 64)
    assert exit_code == 2
    assert "kept_not_found" in capsys.readouterr().err
    assert not rec2.exists()


def test_kept_with_path_refused(tmp_path, monkeypatch, capsys):
    """Fails if --kept given together with a code PATH is not refused kept_with_code."""
    _setup(tmp_path, monkeypatch, _DECLARED)
    path = tmp_path / "code.py"
    path.write_text(_fetch_code(1), encoding="utf-8")
    argv = [
        "run-attended-code",
        str(path),
        "--kept",
        "kept.get_" + "0" * 64,
        "1.0.0",
        "--record",
        str(tmp_path / "rerun.jsonl"),
    ]
    assert _invoke(argv) == 2
    assert "kept_with_code" in capsys.readouterr().err


def test_load_refuses_tampered_and_traversal(tmp_path, monkeypatch, capsys):
    """Fails if a kept file whose code was edited loads, or a traversal name is not refused."""
    _setup(tmp_path, monkeypatch, _DECLARED)
    _repin(tmp_path, "alpha")
    assert _run(tmp_path, _fetch_code(1)) == 0
    name, version = _kept(tmp_path)
    path = _root(tmp_path) / f"{name}@{version}.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["operation"]["code"] = _fetch_code(2)
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(kept_programs.KeptLoadError) as caught:
        kept_programs.load(_root(tmp_path), name, version)
    assert caught.value.reason is kept_programs.LoadRefusal.BAD_ENTRY
    with pytest.raises(kept_programs.KeptLoadError) as caught:
        kept_programs.load(_root(tmp_path), "../x", "1")
    assert caught.value.reason is kept_programs.LoadRefusal.NOT_FOUND
