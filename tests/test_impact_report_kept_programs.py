"""``ad-mcp impact-report`` lists the kept programs a changed upstream tool stops.

The upstreams are the stdio stubs of tests/test_run_operation_named_upstreams.py and the
in-process HTTP stub of tests/test_run_operation.py; the kept store is under ``tmp_path``
through the conftest ``_home`` seam. Hermetic: every path under tmp_path, synthetic data only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import test_run_operation as base
from test_e2e_serve_stdio_upstreams import _tool
from test_impact_report import _OLD, _record
from test_kept_programs import _fetch_code, _invoke, _root, _run
from test_kept_programs_search_rank import _count_opens
from test_run_operation import _events
from test_run_operation_named_upstreams import _calls, _repin, _setup

from ad_mcp import contract, external_config, kept_programs, tool_pins

_RECORD_KEY = "AD_MCP_TOOL_LISTING_RECORD_PATH"
_NO_RECORD = "ad-mcp: impact-report: no observed tool record\n"
_ENTRIES = {
    "alpha": {
        "code_runs_allowed": True,
        "tools": {"fetch": {"read_only": True}, "steady": {"read_only": True}},
    }
}
_STEADY_CODE = (
    "def run(tools, args):\n"
    '    a = tools.call("alpha/steady", {"n": 1})\n'
    '    return a["structuredContent"]["n"]\n'
)
_BOTH_CODE = (
    "def run(tools, args):\n"
    '    tools.call("alpha/steady", {"n": 1})\n'
    '    a = tools.call("alpha/fetch", {"n": 1})\n'
    '    return a["structuredContent"]["n"]\n'
)
_CODES = {
    "fetch_1": _fetch_code(1),
    "fetch_2": _fetch_code(2),
    "steady": _STEADY_CODE,
    "both": _BOTH_CODE,
}
_FETCHING = ("fetch_1", "fetch_2", "both")
_FETCH_CHANGED = [{"tool": "alpha/fetch", "reasons": ["description_changed"]}]


@pytest.fixture(autouse=True)
def _settings_off(monkeypatch):
    # Kept runs must not depend on the first setting; the second would name a default record.
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "")
    monkeypatch.delenv(_RECORD_KEY, raising=False)


def _write_tools(stubs: Path, **descriptions: str) -> None:
    tools = {name: _tool(description) for name, description in descriptions.items()}
    (stubs / "alpha" / "tools.json").write_text(json.dumps(tools), encoding="utf-8")


def _change_fetch(stubs: Path) -> None:
    _write_tools(stubs, fetch="changed fetch", steady="synthetic steady")


def _kept(tmp_path: Path, monkeypatch, capsys) -> tuple[Path, dict[str, str]]:
    """Pin alpha's two tools and keep the four programs; return the stubs root and each
    program's kept name by its key in _CODES."""
    stubs = _setup(tmp_path, monkeypatch, _ENTRIES)
    _write_tools(stubs, fetch="synthetic fetch", steady="synthetic steady")
    _repin(tmp_path, "alpha")
    for code in _CODES.values():
        assert _run(tmp_path, code) == 0
    capsys.readouterr()
    by_code = {}
    for path in _root(tmp_path).glob("*.json"):
        doc = json.loads(path.read_text(encoding="utf-8"))
        by_code[doc["operation"]["code"]] = doc["name"]
    assert len(by_code) == len(_CODES)
    return stubs, {key: by_code[code] for key, code in _CODES.items()}


def _report_text(tmp_path: Path, capsys, tool_record: Path | None = None) -> str:
    store = tmp_path / "store"
    store.mkdir(exist_ok=True)
    argv = ["impact-report", "--store", str(store)]
    if tool_record is not None:
        argv += ["--tool-record", str(tool_record)]
    code = _invoke(argv)
    out, err = capsys.readouterr()
    assert (code, err) == (0, "")
    return out


def _report(tmp_path: Path, capsys, tool_record: Path | None = None) -> dict[str, Any]:
    return json.loads(_report_text(tmp_path, capsys, tool_record))


def _tool_record(tmp_path: Path) -> Path:
    return _record(tmp_path, {"lookup": (_OLD, [])})


def _listed(report: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    assert all(p["version"] == "1.0.0" for p in report["kept_programs"])
    listed = {p["name"]: p["tools"] for p in report["kept_programs"]}
    assert len(listed) == len(report["kept_programs"])
    return listed


def _rerun(tmp_path: Path, name: str) -> tuple[int, dict[str, Any]]:
    """Rerun one kept program with its own record; return the exit code and result event."""
    rec = tmp_path / f"rerun-{name}.jsonl"
    code = _invoke(["run-attended-code", "--kept", name, "1.0.0", "--record", str(rec)])
    (result,) = _events(rec, "result")
    return code, result


def _assert_rerun_refused(tmp_path: Path, name: str) -> None:
    code, result = _rerun(tmp_path, name)
    assert code == 1
    assert result["error_type"] == "code_run_pin_mismatch"
    assert result["detail"]["tool"] == "alpha/fetch"


def _assert_all_unchecked(report: dict[str, Any], names: dict[str, str], reason: str) -> None:
    assert report["kept_programs"] == []
    assert report["problems"] == [
        {"source": "kept", "file": f"{name}@1.0.0.json", "reason": reason, "upstream": "alpha"}
        for name in sorted(names.values())
    ]


def test_changed_tool_lists_exactly_the_programs_calling_it(tmp_path, monkeypatch, capsys):
    """Fails if a changed tool does not list exactly the kept programs that call it."""
    stubs, names = _kept(tmp_path, monkeypatch, capsys)
    _change_fetch(stubs)
    report = _report(tmp_path, capsys, _tool_record(tmp_path))
    assert [p["name"] for p in report["kept_programs"]] == sorted(names[k] for k in _FETCHING)
    assert report["problems"] == []


def test_each_listed_program_names_only_its_changed_tools(tmp_path, monkeypatch, capsys):
    """Fails if a listed program names an unchanged tool, or misses one of two changed tools."""
    stubs, names = _kept(tmp_path, monkeypatch, capsys)
    record = _tool_record(tmp_path)
    _change_fetch(stubs)
    listed = _listed(_report(tmp_path, capsys, record))
    assert listed == {names[k]: _FETCH_CHANGED for k in _FETCHING}
    _write_tools(stubs, fetch="changed fetch", steady="changed steady")
    listed = _listed(_report(tmp_path, capsys, record))
    steady_changed = [{"tool": "alpha/steady", "reasons": ["description_changed"]}]
    assert listed[names["both"]] == _FETCH_CHANGED + steady_changed
    assert listed[names["steady"]] == steady_changed


def test_nothing_changed_lists_nothing(tmp_path, monkeypatch, capsys):
    """Fails if an unchanged listing lists a program or problem, or alters the no-record line."""
    _kept(tmp_path, monkeypatch, capsys)
    assert _report_text(tmp_path, capsys) == _NO_RECORD
    report = _report(tmp_path, capsys, _tool_record(tmp_path))
    assert report["kept_programs"] == []
    assert report["problems"] == []


def test_report_writes_nothing_and_calls_no_tool(tmp_path, monkeypatch, capsys):
    """Fails if the report changes a kept file, the pins or the tool record, or calls a tool."""
    stubs, _ = _kept(tmp_path, monkeypatch, capsys)
    record = _tool_record(tmp_path)
    _change_fetch(stubs)

    def snapshot() -> dict[Path, bytes | None]:
        kept = sorted(_root(tmp_path).rglob("*"))
        paths = [*kept, tmp_path / "pins.json", record, stubs / "alpha" / "calls.log"]
        return {p: p.read_bytes() if p.is_file() else None for p in paths}

    before = snapshot()
    assert _calls(stubs, "alpha") != ""
    assert len(_listed(_report(tmp_path, capsys, record))) == len(_FETCHING)
    assert snapshot() == before


def test_report_agrees_with_a_rerun_of_every_program(tmp_path, monkeypatch, capsys):
    """Fails if a listed program's rerun is not refused for fetch, or an unlisted one's is."""
    stubs, names = _kept(tmp_path, monkeypatch, capsys)
    _change_fetch(stubs)
    listed = _listed(_report(tmp_path, capsys, _tool_record(tmp_path)))
    assert set(names.values()) - set(listed) == {names["steady"]}
    for name in names.values():
        if name in listed:
            _assert_rerun_refused(tmp_path, name)
        else:
            assert _rerun(tmp_path, name)[0] == 0
    capsys.readouterr()


@pytest.mark.parametrize("reason", ["tool_removed", "tool_added"])
def test_removed_or_unpinned_tool_is_listed(tmp_path, monkeypatch, capsys, reason):
    """Fails if a tool no longer listed, or listed with no pin, is not reported as a rerun
    refuses it."""
    stubs, names = _kept(tmp_path, monkeypatch, capsys)
    if reason == "tool_removed":
        _write_tools(stubs, steady="synthetic steady")
    else:
        pins = tmp_path / "pins.json"
        document = json.loads(pins.read_text(encoding="utf-8"))
        del document["upstreams"]["alpha"]["fetch"]
        pins.write_text(json.dumps(document), encoding="utf-8")
    listed = _listed(_report(tmp_path, capsys, _tool_record(tmp_path)))
    assert listed == {names[k]: [{"tool": "alpha/fetch", "reasons": [reason]}] for k in _FETCHING}
    for name in listed:
        _assert_rerun_refused(tmp_path, name)


def test_changed_identity_is_unchecked(tmp_path, monkeypatch, capsys):
    """Fails if programs on an upstream whose identity changed are listed or not reported."""
    stubs, names = _kept(tmp_path, monkeypatch, capsys)
    _change_fetch(stubs)
    pins = tmp_path / "pins.json"
    tool_pins.write_pins(pins, "alpha", tool_pins.read_pins(pins, "alpha"), identity="0" * 64)
    report = _report(tmp_path, capsys, _tool_record(tmp_path))
    _assert_all_unchecked(report, names, "discovered_identity_changed")


def test_unreachable_upstream_is_unchecked(tmp_path, monkeypatch, capsys):
    """Fails if programs on an upstream that cannot be listed are listed or not reported."""
    _, names = _kept(tmp_path, monkeypatch, capsys)
    _count_opens(monkeypatch, failing="alpha")
    report = _report(tmp_path, capsys, _tool_record(tmp_path))
    _assert_all_unchecked(report, names, "transport_failed")


def test_no_config_is_one_problem_and_opens_nothing(tmp_path, monkeypatch, capsys):
    """Fails if an unset config is not one not_configured problem, or an upstream is opened."""
    _kept(tmp_path, monkeypatch, capsys)
    monkeypatch.delenv(external_config.CONFIG_ENV)
    opened = _count_opens(monkeypatch)
    report = _report(tmp_path, capsys, _tool_record(tmp_path))
    assert report["kept_programs"] == []
    (problem,) = report["problems"]
    assert (problem["source"], problem["reason"]) == ("kept", "not_configured")
    assert opened == []


def test_undeclared_upstream_lists_no_program_and_no_problem(tmp_path, monkeypatch, capsys):
    """Fails if a program refused for an undeclared upstream is reported as a tool change."""
    stubs, _ = _kept(tmp_path, monkeypatch, capsys)
    _change_fetch(stubs)
    config = tmp_path / "external-server.json"
    document = json.loads(config.read_text(encoding="utf-8"))
    del document["servers"]["alpha"]["code_runs_allowed"]
    config.write_text(json.dumps(document), encoding="utf-8")
    report = _report(tmp_path, capsys, _tool_record(tmp_path))
    assert report["kept_programs"] == []
    assert report["problems"] == []


def test_http_listing_leaves_the_listing_record_unchanged(tmp_path, monkeypatch, capsys):
    """Fails if the report's own HTTP listing is added to the tool-listing record."""
    base._configure(monkeypatch, tmp_path, {"lookup": True})
    config = tmp_path / "external-server.json"
    document = json.loads(config.read_text(encoding="utf-8"))
    config.write_text(json.dumps({**document, "code_runs_allowed": True}), encoding="utf-8")
    record = tmp_path / "listing-record.json"
    monkeypatch.setenv("AD_MCP_TOOL_PIN_PATH", str(tmp_path / "pins.json"))
    monkeypatch.setenv(_RECORD_KEY, str(record))
    _repin(tmp_path, "external")
    # An old last_seen, so a listing written within the clock's resolution would still show.
    observed = json.loads(record.read_text(encoding="utf-8"))
    for tools in observed["servers"].values():
        for entry in tools.values():
            entry["last_seen"] = entry["first_seen"] = "2026-01-01T00:00:00+00:00"
    record.write_text(json.dumps(observed), encoding="utf-8")
    code = 'def run(tools, args):\n    return tools.call("external/lookup", {"key": "k"})\n'
    operation = {
        "code": code,
        "code_sha256": contract.code_sha256(code),
        "trust_tier": "generated_unreviewed",
    }
    kept_programs.keep(kept_programs.store_root(), operation, ["external/lookup"], None)
    capsys.readouterr()
    before = record.read_bytes()
    opened = _count_opens(monkeypatch)
    report = _report(tmp_path, capsys)
    assert opened == ["external"]
    assert record.read_bytes() == before
    assert report["kept_programs"] == []
    assert report["problems"] == []


def test_no_record_still_lists_affected_programs(tmp_path, monkeypatch, capsys):
    """Fails if a missing tool record hides the kept programs a changed tool stops."""
    stubs, names = _kept(tmp_path, monkeypatch, capsys)
    _change_fetch(stubs)
    report = _report(tmp_path, capsys)
    assert report["tools"] == []
    assert report["problems"][0]["reason"] == "no_observed_tool_record"
    assert _listed(report) == {names[k]: _FETCH_CHANGED for k in _FETCHING}


def test_unreadable_kept_file_is_a_problem_and_no_code_is_printed(tmp_path, monkeypatch, capsys):
    """Fails if a kept file of invalid JSON is not reported, or any program code is printed."""
    stubs, names = _kept(tmp_path, monkeypatch, capsys)
    _change_fetch(stubs)
    bad = _root(tmp_path) / "kept.get_bad@1.0.0.json"
    bad.write_text('{"code": "' + _STEADY_CODE, encoding="utf-8")
    out = _report_text(tmp_path, capsys, _tool_record(tmp_path))
    report = json.loads(out)
    assert report["problems"] == [{"source": "kept", "file": bad.name, "reason": "not_json"}]
    assert set(_listed(report)) == {names[k] for k in _FETCHING}
    for fragment in ("def run", "tools.call", "structuredContent"):
        assert fragment not in out


def test_one_report_opens_a_shared_upstream_once(tmp_path, monkeypatch, capsys):
    """Fails if several kept programs on one upstream open it more than once per report."""
    _kept(tmp_path, monkeypatch, capsys)
    opened = _count_opens(monkeypatch)
    _report(tmp_path, capsys, _tool_record(tmp_path))
    assert opened == ["alpha"]
