"""The document behind ``ad-mcp write-kept-program-summary``: which programs are kept, whether
each is reviewed, how each was used and why calls were refused.

Reads the kept store, the trusted keys, the upstream config and one named record; writes nothing,
runs nothing and opens no upstream. Every output field is named here and set one by one: no kept
entry or event is ever copied into the document.
"""

from __future__ import annotations

import json
from collections import Counter
from enum import Enum
from itertools import chain
from pathlib import Path
from typing import Any

from ad_mcp import (
    account_scope,
    consent_grant,
    cs_catalog_search,
    data_flow_exit,
    discovered_admission,
    erase_records,
    external_admission,
    external_config,
    face_access,
    gateway,
    kept_approval,
    kept_program_view,
    kept_programs,
    record,
    rerun_operation,
    reviewed_approval,
    spend_ledger,
    upstream_code_run_gate,
)

# The format of the summary file, fixed by schemas/kept_program_summary.schema.json. Separate from
# kept_programs.FORMAT_NUMBER, the format of one kept program file.
FORMAT_NUMBER = 1
OUTPUT_IS_INPUT = "output_is_an_input"
UNRECOGNISED = "unrecognised_reason"
_OUTCOMES = ("ok", "error", "timeout", "cancelled", "refused")
_NO_OUTCOME = "not_recorded"
# Every reason a refusal event is written with: the refusal enums, then the plain strings.
_REASONS = frozenset(
    member.value
    for member in chain(
        account_scope.BindingRefusal,
        account_scope.ResponseRefusal,
        account_scope.DataFlowRefusal,
        consent_grant.ConsentRefusal,
        cs_catalog_search.SearchRefusal,
        data_flow_exit.ExitRefusalReason,
        discovered_admission.DiscoveredRefusal,
        discovered_admission.ArgsRefusal,
        external_admission.AdmissionReason,
        face_access.HostClaimRefusal,
        gateway.WriteRefusal,
        gateway.SettingsRefusal,
        gateway.ModelCodeRefusal,
        gateway.ExposureRefusal,
        kept_approval.ApprovalRefusal,
        kept_programs.LoadRefusal,
        kept_programs.RunRefusal,
        kept_programs.PromoteRefusal,
        rerun_operation.RerunRefusal,
        reviewed_approval.RefusalReason,
        upstream_code_run_gate.GateRefusal,
    )
) | {
    gateway.MASKING_FAILED,
    external_admission.RESULT_CONTAINS_CREDENTIAL,
    spend_ledger.REFUSAL_REASON,
    "code_hash_mismatch",
    "deadline_passed",
    "effect_class_not_allowed",
    "executor_conflict",
    "invalid_args",
    "model_written_code",
    "result_too_large",
    "return_size_limit",
    "schema_hash_mismatch",
    "tool_call_count_exceeded",
    "tool_not_in_capability",
    "tool_unknown_in_catalog",
}


class ReviewState(str, Enum):
    NOT_REVIEWED = "not reviewed"
    REVIEWED = "reviewed"
    NOT_ACCEPTED = "reviewed but approval not accepted"


def is_input(out: Path, record_path: Path) -> bool:
    """True when the resolved ``out`` is the record, or is inside the kept store, the trusted
    keys' folder or the records folder. Raises OSError when a folder above it is missing."""
    key = kept_approval.trusted_key_path()
    folders = [kept_programs.store_root(), erase_records.records_folder()]
    if key is not None:
        folders.append(key.parent)
    if any(f.exists() and any(p.samefile(f) for p in out.parents) for f in folders):
        return True
    return out == record_path.resolve() or (
        out.exists() and record_path.exists() and out.samefile(record_path)
    )


def _read(path: Path) -> tuple[str, list[dict[str, Any]], int]:
    """The record's status, its valid events and the number of non-blank lines that are not one."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return "missing", [], 0
    except OSError:
        return "unreadable", [], 0
    events: list[dict[str, Any]] = []
    unreadable = 0
    for line in data.split(b"\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line.decode("utf-8"))
            record.validate_event(event)
        except (ValueError, RecursionError):
            unreadable += 1
            continue
        events.append(event)
    return "read" if events else "no_events", events, unreadable


def _review(
    listed: dict[str, Any], root: Path, specs: dict[str, Any]
) -> tuple[ReviewState, str | None, str | None]:
    """The review state, the refusal reason and the kind of key that verified the approval."""
    if listed["trust_tier"] != reviewed_approval.REVIEWED_TIER:
        return ReviewState.NOT_REVIEWED, None, None
    try:
        entry = kept_programs.load(root, listed["name"], listed["version"])
    except kept_programs.KeptLoadError as exc:
        return ReviewState.NOT_ACCEPTED, exc.reason.value, None
    verdict = kept_approval.decide(entry, entry.get("approval"), root, specs)
    if isinstance(verdict, kept_approval.Approved):
        return ReviewState.REVIEWED, None, verdict.kind.value
    return ReviewState.NOT_ACCEPTED, verdict.value, None


def build(record_path: Path) -> dict[str, Any]:
    """The whole summary document. Counts are null, never 0, when no event was read."""
    root = kept_programs.store_root()
    entries, problems = kept_programs.list_kept(root)
    config = "loaded"
    try:
        specs = external_config.load_upstreams()
    except external_config.ConfigError as exc:
        specs, config = {}, exc.reason.value
    if isinstance(specs, external_config.NotConfigured):
        specs, config = {}, "not_configured"
    status, events, unreadable = _read(record_path)
    by_hash = {e["code_sha256"]: e["name"] for e in entries}
    # The session and task ids kept_programs writes on a refusal that carries no operation.
    by_task: dict[tuple[str, str], str] = {}
    for e in entries:
        ref = f"{e['name']}@{e['version']}"
        by_task[kept_programs.RUN_SESSION, f"run-kept:{ref}"] = e["name"]
        by_task[kept_programs.PROMOTION_SESSION, f"promote-kept:{ref}"] = e["name"]
    attempts = {sha: Counter(dict.fromkeys(_OUTCOMES, 0)) for sha in by_hash}
    callers: dict[str, set[str]] = {sha: set() for sha in by_hash}
    refusals: Counter[tuple[str, str | None]] = Counter()
    for event in events:
        sha = (event["operation"] or {}).get("code_sha256")
        if event["kind"] == "attempt" and sha in by_hash:
            attempts[sha][event["outcome"] or _NO_OUTCOME] += 1
            callers[sha].add(event["caller"])
        elif event["kind"] == "refusal":
            reason = event["error_type"]
            name = by_hash.get(sha) or by_task.get((event["session_id"], event["task_id"]))
            refusals[reason if reason in _REASONS else UNRECOGNISED, name] += 1
    programs = []
    for e in entries:
        state, reason, key_kind = _review(e, root, specs)
        sha = e["code_sha256"]
        programs.append(
            {
                "name": e["name"],
                "version": e["version"],
                "code_hash_last6": sha[-6:],
                "need": e["need"],
                "trust_tier": e["trust_tier"],
                "tools": e["called_tools"],
                "review_state": state.value,
                "approval_refusal": reason,
                "approval_key_kind": key_kind,
                "attempts": dict(attempts[sha]) if events else None,
                "distinct_callers": len(callers[sha]) if events else None,
            }
        )
    ordered = sorted(refusals.items(), key=lambda item: (item[0][0], item[0][1] or ""))
    counted = [{"reason": r, "program": p, "count": n} for (r, p), n in ordered]
    return {
        "format_number": FORMAT_NUMBER,
        "record": {
            "path": str(record_path.absolute()),
            "status": status,
            "events_read": len(events),
            "lines_unreadable": unreadable,
            "coverage": kept_program_view.COVERAGE,
        },
        "kept_files_unreadable": len(problems),
        "upstream_config": config,
        "programs": programs,
        "refusals": counted if events else None,
    }
