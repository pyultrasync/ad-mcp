"""Hermetic tests of the in-session reuse cache (`ad_mcp.session_reuse`)."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from ad_mcp import record
from ad_mcp.session_reuse import ReuseEntry, SessionReuseCache

_PINS = {"ledger/x": "a" * 64, "ledger/y": "b" * 64}


def _operation(code: str = "result = 1", tools: tuple[str, ...] = ("ledger/x",)) -> dict[str, Any]:
    return {"code": code, "dependencies": [{"tool": tool} for tool in tools]}


def test_store_then_lookup_returns_stored_code() -> None:
    """Fails if an identical need with unchanged pins is not offered its stored code."""
    cache = SessionReuseCache()
    assert cache.store("need A", _operation("result = 7"), _PINS) is True
    entry = cache.lookup("need A", _PINS)
    assert isinstance(entry, ReuseEntry)
    assert entry.operation["code"] == "result = 7"


def test_changed_or_missing_pin_is_not_offered() -> None:
    """Fails if an entry is offered after a recorded tool's pin changed or vanished."""
    cache = SessionReuseCache()
    assert cache.store("need A", _operation(tools=("ledger/x", "ledger/y")), _PINS) is True
    assert cache.lookup("need A", {**_PINS, "ledger/y": "c" * 64}) is None
    assert cache.lookup("need A", {"ledger/x": "a" * 64}) is None


def test_need_text_is_matched_exactly() -> None:
    """Fails if need text is normalised (stripped, case-folded) before matching."""
    cache = SessionReuseCache()
    assert cache.store("need A", _operation(), _PINS) is True
    for other in ("need A ", "Need A", "need a"):
        assert cache.lookup(other, _PINS) is None


def test_new_instance_is_empty() -> None:
    """Fails if entries are shared between cache instances (sessions)."""
    first = SessionReuseCache()
    assert first.store("need A", _operation(), _PINS) is True
    assert SessionReuseCache().lookup("need A", _PINS) is None


def test_second_store_replaces_first() -> None:
    """Fails if the same need keeps more than one entry or the first one wins."""
    cache = SessionReuseCache()
    assert cache.store("need A", _operation("result = 1"), _PINS) is True
    assert cache.store("need A", _operation("result = 2"), _PINS) is True
    entry = cache.lookup("need A", _PINS)
    assert isinstance(entry, ReuseEntry)
    assert entry.operation["code"] == "result = 2"


def test_unstorable_operations_are_refused() -> None:
    """Fails if an entry is stored for an unpinned tool, bad dependencies or a non-str need."""
    cache = SessionReuseCache()
    for tool in ("external/lookup", "stub__echo"):
        assert cache.store("need A", _operation(tools=("ledger/x", tool)), _PINS) is False
        assert cache.lookup("need A", _PINS) is None
    assert cache.store("need B", {"code": "x", "dependencies": "ledger/x"}, _PINS) is False
    assert cache.lookup("need B", _PINS) is None
    assert cache.store(1, _operation(), _PINS) is False  # type: ignore[arg-type]
    assert cache.lookup(1, _PINS) is None  # type: ignore[arg-type]
    assert cache._entries == {}


def test_returned_entry_is_a_copy() -> None:
    """Fails if mutating a returned operation changes what a later lookup offers."""
    cache = SessionReuseCache()
    assert cache.store("need A", _operation("result = 1"), _PINS) is True
    entry = cache.lookup("need A", _PINS)
    assert entry is not None
    entry.operation["code"] = "result = 99"
    entry.operation["dependencies"].append({"tool": "ledger/y"})
    again = cache.lookup("need A", _PINS)
    assert again is not None
    assert again.operation == _operation("result = 1")


def test_module_imports_only_the_allowed_modules() -> None:
    """Fails if session_reuse imports beyond its pure allowlist or touches os or files."""
    path = Path(__file__).resolve().parents[1] / "src" / "ad_mcp" / "session_reuse.py"
    source = path.read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported <= {"__future__", "copy", "collections.abc", "dataclasses", "typing"}
    assert "import os" not in source
    assert "open(" not in source


def test_reuse_hit_and_generation_events_are_typed() -> None:
    """Fails if reuse_hit or generation events do not validate or read back as given."""
    hit = record.make_event(
        kind="reuse_hit",
        session_id="s",
        task_id="need-2",
        caller="local",
        provenance_ref="r",
        detail={"need": "n"},
    )
    record.validate_event(hit)
    assert (hit["kind"], hit["task_id"], hit["detail"]) == ("reuse_hit", "need-2", {"need": "n"})
    generation = record.make_event(
        kind="generation",
        session_id="s",
        task_id="need-1",
        caller="local",
        provenance_ref="r",
        outcome="ok",
        detail={"need": "n"},
    )
    record.validate_event(generation)
    assert (generation["kind"], generation["task_id"], generation["detail"]) == (
        "generation",
        "need-1",
        {"need": "n"},
    )
    assert generation["outcome"] == "ok"
