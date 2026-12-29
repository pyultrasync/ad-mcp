"""Hermetic: synthetic record, store and operation files under tmp_path; no network."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ad_mcp import cli, external_admission, tool_listing_record
from ad_mcp.external_admission import AdmissionReason, ExternalServer
from ad_mcp.external_config import Secret

_KEY = "AD_MCP_TOOL_LISTING_RECORD_PATH"
_URL = "http://127.0.0.1:8000/mcp"
_NO_RECORD = "ad-mcp: impact-report: no observed tool record\n"
_TOOL = external_admission.TOOL_PREFIX + "lookup"
_OLD = {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}
_NEW = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
_OLD_SHA = external_admission.listed_schema_sha256(_OLD)
_NEW_SHA = external_admission.listed_schema_sha256(_NEW)
_CHANGE = {"seen": "2026-10-30T00:00:00+00:00", "fields": ["input_schema"], "before": {}}


def _entry(name: str, schema: dict[str, Any], changes: list[Any]) -> dict[str, Any]:
    entry = {
        "name": name,
        "server": _URL,
        "input_schema": schema,
        "output_schema": None,
        "description_sha256": None,
        "first_seen": "2026-10-29T00:00:00+00:00",
        "last_seen": "2026-10-30T00:00:00+00:00",
        "changes": changes,
    }
    assert set(entry) == tool_listing_record._ENTRY_FIELDS
    return entry


def _record(tmp_path: Path, tools: dict[str, tuple[dict[str, Any], list[Any]]]) -> Path:
    servers = {_URL: {name: _entry(name, s, c) for name, (s, c) in tools.items()}}
    document = {"format_version": 1, "servers": servers}
    assert tool_listing_record._well_formed(document)
    path = tmp_path / "tool-record.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _op(name: str, session: str, pins: dict[str, str]) -> dict[str, Any]:
    return {
        "name": name,
        "version": "1.0.0",
        "visibility": f"session:{session}",
        "trust_tier": "promoted_reviewed",
        "effect_class": "read_only",
        "dependencies": [
            {"tool": tool, "schema_sha256": sha, "effect_class": "read_only"}
            for tool, sha in pins.items()
        ],
    }


def _write(path: Path, value: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _stored(store: Path, op: dict[str, Any]) -> Path:
    return _write(store / f"{op['name']}@{op['version']}.json", op)


def _snapshot(paths: list[Path]) -> dict[Path, tuple[bytes, int]]:
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}


def _run(capsys: pytest.CaptureFixture[str], argv: list[str]) -> dict[str, Any]:
    cli.main(["impact-report", *argv])
    out, err = capsys.readouterr()
    assert "Traceback" not in err
    return json.loads(out)


def _changed_setup(tmp_path: Path) -> tuple[Path, Path, Path]:
    record = _record(tmp_path, {"lookup": (_NEW, [_CHANGE])})
    store = tmp_path / "store"
    _stored(store, _op("stored.lookup", "a", {_TOOL: _OLD_SHA}))
    op_file = _write(tmp_path / "ops" / "file.lookup.json", _op("file.lookup", "a", {_TOOL: _OLD_SHA}))
    return record, store, op_file


def test_changed_tool_names_every_pinning_operation_and_marks_pins_not_matching(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record, store, op_file = _changed_setup(tmp_path)
    report = _run(capsys, ["--store", str(store), "--tool-record", str(record), str(op_file)])
    [tool] = report["tools"]
    assert tool["tool"] == _TOOL and tool["server"] == _URL
    assert tool["changed"] is True and tool["observed_changes"] == 1
    assert tool["observed_sha256"] == _NEW_SHA
    assert [(p["source"], p["operation"]) for p in tool["pins"]] == [
        ("file", "file.lookup@1.0.0"),
        ("store", "stored.lookup@1.0.0"),
    ]
    assert all(p["matches"] is False for p in tool["pins"])
    assert all(p["pinned_sha256"] != tool["observed_sha256"] for p in tool["pins"])
    assert report["problems"] == []


def test_unchanged_tool_pins_match(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    record = _record(tmp_path, {"lookup": (_OLD, [])})
    store = tmp_path / "store"
    _stored(store, _op("stored.lookup", "a", {_TOOL: _OLD_SHA}))
    report = _run(capsys, ["--store", str(store), "--tool-record", str(record)])
    [tool] = report["tools"]
    assert tool["changed"] is False and tool["observed_changes"] == 0
    assert [p["matches"] for p in tool["pins"]] == [True]
    assert tool["pins"][0]["pinned_sha256"] == tool["observed_sha256"] == _OLD_SHA


def test_matches_agrees_with_admission_pin_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = _record(tmp_path, {"lookup": (_OLD, [])})
    store = tmp_path / "store"
    _stored(store, _op("good", "a", {_TOOL: _OLD_SHA}))
    _stored(store, _op("stale", "a", {_TOOL: _NEW_SHA}))
    report = _run(capsys, ["--store", str(store), "--tool-record", str(record)])
    pins = report["tools"][0]["pins"]
    assert sorted(p["matches"] for p in pins) == [False, True]
    server = ExternalServer(
        listed={"lookup": SimpleNamespace(input_schema=_OLD)},
        read_only=frozenset({"lookup"}),
        call=lambda *a: None,
        credential=Secret("x"),
    )
    for pin in pins:
        reason = external_admission.admit(
            server, {_TOOL: pin["pinned_sha256"]}, _TOOL, {"key": "k-1"}
        )
        assert (reason is AdmissionReason.PIN_MISMATCH) == (not pin["matches"])


@pytest.mark.parametrize("kind", ["missing", "empty", "no_servers"])
def test_absent_record_prints_plain_message_exit_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    record = tmp_path / "tool-record.json"
    if kind == "empty":
        record.write_bytes(b"")
    elif kind == "no_servers":
        record.write_text(json.dumps({"format_version": 1, "servers": {}}), encoding="utf-8")
    try:
        cli.main(["impact-report", "--store", str(tmp_path / "store"), "--tool-record", str(record)])
    except SystemExit as exc:
        assert exc.code in (0, None)
    out, err = capsys.readouterr()
    assert out == _NO_RECORD
    assert "Traceback" not in err


def test_unset_setting_and_no_flag_prints_no_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_KEY, raising=False)
    cli.main(["impact-report", "--store", str(tmp_path / "store")])
    out, err = capsys.readouterr()
    assert out == _NO_RECORD
    assert "Traceback" not in err


def test_operations_from_every_session_appear(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = _record(tmp_path, {"lookup": (_OLD, [])})
    store = tmp_path / "store"
    _stored(store, _op("in.a", "a", {_TOOL: _OLD_SHA}))
    _stored(store, _op("in.b", "b", {_TOOL: _OLD_SHA}))
    _stored(store, {**_op("shared", "a", {_TOOL: _OLD_SHA}), "visibility": "promoted"})
    report = _run(capsys, ["--store", str(store), "--tool-record", str(record)])
    assert sorted(p["operation"] for p in report["tools"][0]["pins"]) == [
        "in.a@1.0.0",
        "in.b@1.0.0",
        "shared@1.0.0",
    ]


def test_nothing_is_written(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    record, store, op_file = _changed_setup(tmp_path)
    (store / "broken.json").write_text("not json", encoding="utf-8")
    paths = [record, op_file, *sorted(store.iterdir())]
    before, listing = _snapshot(paths), sorted(store.iterdir())
    report = _run(capsys, ["--store", str(store), "--tool-record", str(record), str(op_file)])
    assert report["tools"][0]["changed"] is True
    assert _snapshot(paths) == before
    assert sorted(store.iterdir()) == listing


def test_malformed_record_exits_one_with_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = tmp_path / "tool-record.json"
    record.write_text("not json", encoding="utf-8")
    with pytest.raises(SystemExit) as raised:
        cli.main(["impact-report", "--store", str(tmp_path / "store"), "--tool-record", str(record)])
    assert raised.value.code == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "tool_record_malformed" in err
    assert "Traceback" not in err


def test_bad_store_file_and_refused_operation_file_are_problems(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = _record(tmp_path, {"lookup": (_OLD, [])})
    store = tmp_path / "store"
    _stored(store, _op("good", "a", {_TOOL: _OLD_SHA}))
    (store / "broken.json").write_text("not json", encoding="utf-8")
    _stored(store, {**_op("nodeps", "a", {}), "dependencies": {"tool": _TOOL}})
    written = {**_op("written", "a", {_TOOL: _OLD_SHA}), "trust_tier": "generated_unreviewed"}
    model_file = _write(tmp_path / "ops" / "written.json", written)
    report = _run(capsys, ["--store", str(store), "--tool-record", str(record), str(model_file)])
    assert report["problems"] == [
        {"source": "store", "file": "broken.json", "reason": "not_json"},
        {"source": "store", "file": "nodeps@1.0.0.json", "reason": "bad_dependencies"},
        {"source": "file", "file": str(model_file), "reason": "model_written"},
    ]
    assert [p["operation"] for p in report["tools"][0]["pins"]] == ["good@1.0.0"]


def test_absent_store_is_a_problem_and_files_still_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = _record(tmp_path, {"lookup": (_OLD, [])})
    store = tmp_path / "missing"
    op_file = _write(tmp_path / "ops" / "file.lookup.json", _op("file.lookup", "a", {_TOOL: _OLD_SHA}))
    report = _run(capsys, ["--store", str(store), "--tool-record", str(record), str(op_file)])
    assert report["problems"] == [{"source": "store", "file": str(store), "reason": "store_absent"}]
    assert [p["operation"] for p in report["tools"][0]["pins"]] == ["file.lookup@1.0.0"]
    assert not store.exists()


def test_store_that_is_a_file_is_a_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = _record(tmp_path, {"lookup": (_OLD, [])})
    store = tmp_path / "store"
    store.write_text("x", encoding="utf-8")
    report = _run(capsys, ["--store", str(store), "--tool-record", str(record)])
    assert report["problems"] == [
        {"source": "store", "file": str(store), "reason": "store_not_a_directory"}
    ]
    assert report["tools"][0]["pins"] == []
    assert store.read_text(encoding="utf-8") == "x"


def test_no_record_with_file_store_prints_no_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "store"
    store.write_text("x", encoding="utf-8")
    cli.main(["impact-report", "--store", str(store), "--tool-record", str(tmp_path / "tool-record.json")])
    out, err = capsys.readouterr()
    assert out == _NO_RECORD
    assert "Traceback" not in err


def test_changes_list_each_recorded_change_oldest_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    c1 = {"seen": "2026-10-30T00:00:00+00:00", "fields": ["input_schema"], "before": {}}
    c2 = {
        "seen": "2026-10-31T00:00:00+00:00",
        "fields": ["output_schema", "description_sha256"],
        "before": {},
    }
    record = _record(tmp_path, {"lookup": (_NEW, [c1, c2])})
    report = _run(capsys, ["--store", str(tmp_path / "store"), "--tool-record", str(record)])
    tool = report["tools"][0]
    assert tool["changes"] == [
        {"seen": c1["seen"], "fields": ["input_schema"]},
        {"seen": c2["seen"], "fields": ["output_schema", "description_sha256"]},
    ]
    assert tool["observed_changes"] == 2
    assert all("before" not in c for c in tool["changes"])


def test_same_time_changes_keep_record_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = "2026-10-30T00:00:00+00:00"
    changes = [
        {"seen": seen, "fields": ["description_sha256"], "before": {}},
        {"seen": seen, "fields": ["input_schema"], "before": {}},
    ]
    record = _record(tmp_path, {"lookup": (_NEW, changes)})
    report = _run(capsys, ["--store", str(tmp_path / "store"), "--tool-record", str(record)])
    tool = report["tools"][0]
    assert [c["fields"] for c in tool["changes"]] == [["description_sha256"], ["input_schema"]]


def test_unchanged_tool_has_empty_changes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = _record(tmp_path, {"lookup": (_OLD, [])})
    report = _run(capsys, ["--store", str(tmp_path / "store"), "--tool-record", str(record)])
    tool = report["tools"][0]
    assert tool["changes"] == []
    assert tool["changed"] is False


def test_malformed_change_entry_exits_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record = _record(
        tmp_path, {"lookup": (_NEW, [{"seen": 1, "fields": ["input_schema"], "before": {}}])}
    )
    with pytest.raises(SystemExit) as raised:
        cli.main(["impact-report", "--store", str(tmp_path / "store"), "--tool-record", str(record)])
    assert raised.value.code == 1
    out, err = capsys.readouterr()
    assert "tool_record_malformed" in err
    assert out == ""
