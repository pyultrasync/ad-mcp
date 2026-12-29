"""Integrity of tests/fixtures/a2a/v1.0.1 against its manifest.json.

It reads only committed files and tmp copies, with no network.
"""

import copy
import hashlib
import json
import shutil
from pathlib import Path

import pytest

FOLDER = Path(__file__).parent / "fixtures" / "a2a" / "v1.0.1"
MANIFEST = "manifest.json"
README = "README.md"
ENTRY_LISTS = ("samples", "normative_sources")
ERROR_TABLE_FILE = "specification-excerpt-methods-and-errors.md"
ERROR_TABLE_HEADER = "A2A Error Type"


def _entries(manifest) -> list[dict]:
    entries: list[dict] = []
    for key in ENTRY_LISTS:
        entries.extend(manifest[key])
    return entries


def _error_table_codes(text: str) -> dict[str, int]:
    codes: dict[str, int] = {}
    lines = iter(text.splitlines())
    for line in lines:
        if not line.startswith("|"):
            continue
        if line.split("|")[1].strip() != ERROR_TABLE_HEADER:
            continue
        next(lines, None)
        for row in lines:
            if not row.startswith("|"):
                break
            cells = [cell.strip().strip("`") for cell in row.split("|")]
            codes[cells[1]] = int(cells[2])
        break
    return codes


def _problems(folder: Path, manifest: dict) -> list[str]:
    problems: list[str] = []
    entries = _entries(manifest)
    for entry in entries:
        name = entry["name"]
        if not entry.get("source_url"):
            problems.append(f"no_source:{name}")
        if not entry.get("spec_version"):
            problems.append(f"no_version:{name}")
        path = folder / name
        if not path.is_file():
            problems.append(f"missing:{name}")
            continue
        if hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            problems.append(f"checksum:{name}")
        if entry.get("parses_as_json") is True:
            try:
                json.loads(path.read_bytes())
            except ValueError:
                problems.append(f"not_json:{name}")
    listed = {entry["name"] for entry in entries} | {MANIFEST, README}
    for p in sorted(folder.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(folder).as_posix()
        if rel not in listed:
            problems.append(f"unlisted:{rel}")
    codes = _error_table_codes((folder / ERROR_TABLE_FILE).read_text(encoding="utf-8"))
    for e in manifest["error_table_entries"]:
        if codes.get(e["error_type"]) != e["jsonrpc_code"]:
            problems.append(f"error_code:{e['error_type']}")
    return problems


def _load(folder) -> dict:
    return json.loads((folder / MANIFEST).read_bytes())


@pytest.fixture
def fixture_copy(tmp_path):
    shutil.copytree(FOLDER, tmp_path / "v1.0.1")
    return tmp_path / "v1.0.1"


def test_committed_material_matches_manifest():
    assert _problems(FOLDER, _load(FOLDER)) == []


def test_manifest_lists_every_spec_file():
    entries = _entries(_load(FOLDER))
    assert len(entries) == 11
    assert all("sha256" in e for e in entries)


def test_error_table_parses():
    codes = _error_table_codes((FOLDER / ERROR_TABLE_FILE).read_text(encoding="utf-8"))
    assert codes["TaskNotFoundError"] == -32001
    assert len(codes) == 9


def test_missing_listed_file_rejected(fixture_copy):
    (fixture_copy / "agent-card.json").unlink()
    problems = _problems(fixture_copy, _load(FOLDER))
    assert "missing:agent-card.json" in problems


def test_changed_bytes_rejected(fixture_copy):
    with open(fixture_copy / "a2a.proto", "ab") as handle:
        handle.write(b" ")
    problems = _problems(fixture_copy, _load(FOLDER))
    assert any(p.startswith("checksum:a2a.proto") for p in problems)


def test_unparseable_json_rejected(fixture_copy):
    (fixture_copy / "jsonrpc-get-task-request.json").write_bytes(b"{")
    manifest = _load(FOLDER)
    for entry in _entries(manifest):
        if entry["name"] == "jsonrpc-get-task-request.json":
            entry["sha256"] = hashlib.sha256(b"{").hexdigest()
    problems = _problems(fixture_copy, manifest)
    assert problems == ["not_json:jsonrpc-get-task-request.json"]


def test_entry_without_source_rejected():
    manifest = copy.deepcopy(_load(FOLDER))
    name = _entries(manifest)[0]["name"]
    del _entries(manifest)[0]["source_url"]
    assert f"no_source:{name}" in _problems(FOLDER, manifest)


def test_entry_without_version_rejected():
    manifest = copy.deepcopy(_load(FOLDER))
    name = _entries(manifest)[0]["name"]
    del _entries(manifest)[0]["spec_version"]
    assert f"no_version:{name}" in _problems(FOLDER, manifest)


def test_unlisted_file_rejected(fixture_copy):
    (fixture_copy / "extra.json").write_text("{}")
    (fixture_copy / "sub").mkdir()
    (fixture_copy / "sub" / "x.txt").write_text("x")
    problems = _problems(fixture_copy, _load(FOLDER))
    assert "unlisted:extra.json" in problems
    assert "unlisted:sub/x.txt" in problems


def test_error_code_mismatch_rejected():
    manifest = copy.deepcopy(_load(FOLDER))
    error_type = manifest["error_table_entries"][0]["error_type"]
    manifest["error_table_entries"][0]["jsonrpc_code"] = -32099
    assert f"error_code:{error_type}" in _problems(FOLDER, manifest)


def test_error_code_mismatch_in_table_rejected(fixture_copy):
    path = fixture_copy / ERROR_TABLE_FILE
    text = path.read_text(encoding="utf-8")
    old = "`-32001`      | `NOT_FOUND`"
    assert old in text
    path.write_text(text.replace(old, "`-32099`      | `NOT_FOUND`"), encoding="utf-8")
    problems = _problems(fixture_copy, _load(FOLDER))
    assert any(p.startswith("error_code:") for p in problems)
