"""Report which operations pin each observed external tool, and whether each pin matches.

For ``ad-mcp impact-report``: it reads the tool-listing record, every ``*.json`` file directly
under a store root (in all sessions) and the named operation files. It writes nothing; there
is no network and no MCP SDK.
"""

from __future__ import annotations

import json
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import external_admission, operation_file, store, tool_listing_record

_STORED_FIELDS = ("name", "version", "dependencies")


class ProblemReason(str, Enum):
    NO_RECORD = "no_observed_tool_record"
    RECORD_UNREADABLE = "tool_record_unreadable"
    RECORD_MALFORMED = "tool_record_malformed"
    BAD_DEPENDENCIES = "bad_dependencies"
    STORE_ABSENT = "store_absent"
    STORE_NOT_A_DIRECTORY = "store_not_a_directory"


class NoToolRecord(Exception):
    """There is no record, or it holds no observed tool."""


class RecordProblem(Exception):
    def __init__(self, reason: ProblemReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


def _changes_well_formed(document: dict[str, Any]) -> bool:
    # Each change the writer appends carries its time and the names of the changed fields.
    return all(
        type(c) is dict and type(c.get("seen")) is str and type(c.get("fields")) is list
        and all(type(f) is str for f in c["fields"])
        for tools in document["servers"].values() for entry in tools.values()
        for c in entry["changes"]
    )  # fmt: skip


def load_record(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise NoToolRecord from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise RecordProblem(ProblemReason.RECORD_UNREADABLE) from exc
    if text.strip() == "":
        raise NoToolRecord
    try:
        document = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise RecordProblem(ProblemReason.RECORD_MALFORMED) from exc
    if not tool_listing_record._well_formed(document) or not _changes_well_formed(document):
        raise RecordProblem(ProblemReason.RECORD_MALFORMED)
    if not any(tools for tools in document["servers"].values()):
        raise NoToolRecord
    return document


def _pins(operation: dict[str, Any]) -> dict[str, str] | None:
    deps = operation.get("dependencies")
    if type(deps) is not list or not all(
        type(d) is dict and type(d.get("tool")) is str and type(d.get("schema_sha256")) is str
        for d in deps
    ):
        return None
    return {d["tool"]: d["schema_sha256"] for d in deps}


_Operations = list[tuple[str, str, dict[str, Any]]]
_Problems = list[dict[str, str]]


def _split(loaded: list[tuple[str, str, dict[str, Any] | str]]) -> tuple[_Operations, _Problems]:
    operations: _Operations = []
    problems: _Problems = []
    for source, file, op in loaded:
        if type(op) is str or _pins(op) is None:
            reason = op if type(op) is str else ProblemReason.BAD_DEPENDENCIES.value
            problems.append({"source": source, "file": file, "reason": reason})
        else:
            operations.append((source, file, op))
    return operations, problems


def _stored(root: Path) -> tuple[_Operations, _Problems]:
    if not root.is_dir():
        absent = not root.exists()
        reason = ProblemReason.STORE_ABSENT if absent else ProblemReason.STORE_NOT_A_DIRECTORY
        return [], [{"source": "store", "file": str(root), "reason": reason.value}]
    # Every file in every session: visibility is never read.
    loaded: list[tuple[str, str, dict[str, Any] | str]] = []
    for path in sorted(root.glob("*.json")):
        try:
            loaded.append(("store", path.name, store._load_one(path, _STORED_FIELDS)))
        except store.BadStoreFiles as exc:
            loaded.append(("store", path.name, exc.problems[0].reason.value))
    return _split(loaded)


def _files(paths: list[Path]) -> tuple[_Operations, _Problems]:
    loaded: list[tuple[str, str, dict[str, Any] | str]] = []
    for path in paths:
        try:
            loaded.append(("file", str(path), operation_file.load_operation(path)))
        except operation_file.OperationFileError as exc:
            loaded.append(("file", str(path), exc.reason.value))
    return _split(loaded)


def _pin(source: str, file: str, op: dict[str, Any], pinned: str, observed: str) -> dict:
    # The same != that admit() refuses with PIN_MISMATCH.
    return {"source": source, "file": file, "operation": f"{op['name']}@{op['version']}",
            "pinned_sha256": pinned, "matches": pinned == observed}  # fmt: skip


def build_report(
    record_path: Path, store_root: Path, operation_paths: list[Path]
) -> dict[str, Any]:
    document = load_record(record_path)
    stored, stored_problems = _stored(store_root)
    files, file_problems = _files(operation_paths)
    operations = [(source, file, op, _pins(op) or {}) for source, file, op in stored + files]
    tools: list[dict[str, Any]] = []
    for server, listed in sorted(document["servers"].items()):
        for name in sorted(listed):
            entry, tool_id = listed[name], external_admission.TOOL_PREFIX + name
            observed = external_admission.listed_schema_sha256(entry["input_schema"])
            pins = [
                _pin(s, f, op, p[tool_id], observed) for s, f, op, p in operations if tool_id in p
            ]
            pins.sort(key=lambda pin: (pin["source"], pin["file"]))
            changes = len(entry["changes"])
            history = [{"seen": c["seen"], "fields": list(c["fields"])} for c in entry["changes"]]
            tools.append({"server": server, "tool": tool_id, "changed": changes > 0,
                          "observed_changes": changes, "observed_sha256": observed,
                          "pins": pins, "changes": history})  # fmt: skip
    return {"tools": tools, "problems": stored_problems + file_problems}
