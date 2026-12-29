"""The one place a promotion event is looked up.

The location is the promotion ledger ``$HOME/ad-mcp-records/promotions/record.jsonl`` (home
read at call time). ``promotion.promote`` writes it and it is the only place this check reads.
The record a run names with --record is never read for this check. A missing ledger file means
no events. The seam also rolls back a promotion interrupted after its store write, recording one
``promotion_repaired`` event, on every lookup and at the start of every promotion.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ad_mcp import record

_LEDGER_PARTS = ("ad-mcp-records", "promotions", "record.jsonl")
REFUSAL_REASON = "PROMOTED_REVIEWED_REQUIRES_PROMOTION_EVENT"
_REVIEWED_TIER = "promoted_reviewed"
# The seam tests/conftest.py replaces, so no test touches the real home folder.
_home = Path.home


def ledger_path() -> Path:
    """The promotion ledger's path, with the home folder read at call time."""
    return _home().joinpath(*_LEDGER_PARTS)


def has_matching_event(operation: dict[str, Any], events: Iterable[dict[str, Any]]) -> bool:
    """Whether a ``promotion`` event names exactly this name, version and code hash."""
    identity = {k: operation[k] for k in ("name", "version", "code_sha256")}
    return any(
        event.get("kind") == "promotion" and event.get("operation") == identity
        for event in events
    )


def _to_reviewed(event: dict[str, Any]) -> bool:
    """Whether a ledger event records a promotion to the promoted_reviewed tier."""
    detail = event.get("detail")
    return isinstance(detail, dict) and detail.get("to_trust_tier") == _REVIEWED_TIER


def lookup(
    operation: dict[str, Any], *, pending: Iterable[dict[str, Any]] = ()
) -> tuple[str | None, int]:
    """Return the refusal reason (or None) and the count of damaged ledger lines.

    ``pending`` is the event a caller (promotion) is about to write, counted as present so a
    promotion candidate is never refused for the event its own promotion writes.
    A ledger event counts only when its detail's to_trust_tier is promoted_reviewed; a missing
    key and any other value both refuse with REFUSAL_REASON.
    """
    name, version = operation.get("name"), operation.get("version")
    if isinstance(name, str) and isinstance(version, str):
        repair(name, version)
    events, damaged = record.read_skipping_damaged(ledger_path())
    if operation["trust_tier"] != _REVIEWED_TIER:
        return None, damaged
    reviewed = [event for event in events if _to_reviewed(event)]
    if has_matching_event(operation, [*reviewed, *pending]):
        return None, damaged
    return REFUSAL_REASON, damaged


def append(event: dict[str, Any]) -> None:
    """Append ``event`` to the promotion ledger."""
    record.append(ledger_path(), event)


REPAIR_KIND = "promotion_repaired"


def _intent_path(name: str, version: str) -> Path:
    """The write-ahead intent file for ``name@version``; the hashed name cannot leave its folder."""
    digest = hashlib.sha256(f"{name}@{version}".encode()).hexdigest()
    return ledger_path().parent / "pending" / (digest + ".json")


def write_intent(store_root: Path, event: dict[str, Any], before: bytes) -> None:
    """Write the prepared promotion ``event`` and the stored file's prior bytes, atomically."""
    intent = {
        "event": event,
        "store_root": str(Path(store_root).resolve()),
        "before_b64": base64.b64encode(before).decode("ascii"),
    }
    path = _intent_path(event["operation"]["name"], event["operation"]["version"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(intent, handle)
    os.replace(tmp, path)


def clear_intent(name: str, version: str) -> None:
    """Remove the intent file for ``name@version``, if any."""
    _intent_path(name, version).unlink(missing_ok=True)


def repair(name: str, version: str) -> dict[str, Any] | None:
    """Roll back a promotion of ``name@version`` interrupted after its store write.

    Returns the ``promotion_repaired`` event written, or None when there was nothing to repair
    or the repair event was already recorded. The order (repair event, restore, clear) is fixed,
    so a crash inside a repair never records a second repair event.
    """
    path = _intent_path(name, version)
    if not path.exists():
        return None
    try:
        intent = json.loads(path.read_text(encoding="utf-8"))
        interrupted = intent["event"]
        interrupted_id = interrupted["event_id"]
        store_root = Path(intent["store_root"])
        before_b64 = intent["before_b64"]
    except (ValueError, KeyError, TypeError):
        return None
    events, _ = record.read_skipping_damaged(ledger_path())
    if any(e.get("kind") == "promotion" and e.get("event_id") == interrupted_id for e in events):
        clear_intent(name, version)
        return None
    # Function-level: store imports contract, which imports this module.
    from ad_mcp import store

    before = base64.b64decode(before_b64)
    if store.read_stored_bytes(store_root, name, version) == before:
        clear_intent(name, version)
        return None
    repaired = None
    already = any(
        e.get("kind") == REPAIR_KIND
        and isinstance(e.get("detail"), dict)
        and e["detail"].get("interrupted_event_id") == interrupted_id
        for e in events
    )
    if not already:
        repaired = record.make_event(
            kind=REPAIR_KIND,
            session_id=interrupted["session_id"],
            task_id=interrupted["task_id"],
            caller=interrupted["caller"],
            provenance_ref=interrupted["provenance_ref"],
            operation=interrupted["operation"],
            outcome="ok",
            detail={"interrupted_event_id": interrupted_id, "direction": "rolled_back"},
        )
        append(repaired)
    store.restore_stored_bytes(store_root, name, version, before)
    clear_intent(name, version)
    return repaired
