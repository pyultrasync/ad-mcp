"""Kept model-written programs of ``ad-mcp run-attended-code``.

The store is ``$HOME/ad-mcp-kept``, the home directory read at call time through the
``_home`` seam that ``tests/conftest.py`` replaces. It sits apart from every operator
operation store and outside ``$HOME/ad-mcp-records``, so erase-records never walks it.
Each kept program is one file, written through ``store.put``. A kept entry never holds an
argument or result value, though its code may hold literal values the model wrote.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import (
    code_wrap,
    contract,
    cs_catalog_search,
    kept_approval,
    record,
    result_masking,
    reviewed_approval,
    store,
)

_home = Path.home

STORE_DIR = "ad-mcp-kept"
NAME_PREFIX = "kept.get_"
VERSION = "1.0.0"
CODE_ORIGIN = "model_written"
FORMAT_NUMBER = 1
LISTED_FIELDS = (
    "name",
    "version",
    "trust_tier",
    "code_origin",
    "code_sha256",
    "called_tools",
    "need",
)
_STR_FIELDS = ("name", "version", "trust_tier", "code_origin", "code_sha256")


def store_root() -> Path:
    """Return the kept store's directory, ``$HOME/ad-mcp-kept``, read at call time."""
    return _home() / STORE_DIR


def kept_name(code_sha256: str) -> str:
    """Return the kept name for a program: the prefix plus the full 64-hex code hash."""
    return NAME_PREFIX + code_sha256


def called_tools(events: list[dict[str, Any]], session_id: str, task_id: str) -> list[str]:
    """Return the sorted unique tools of this session and task's ``tool_call`` events."""
    return sorted(
        {
            e["tool"]
            for e in events
            if e.get("kind") == "tool_call"
            and e.get("session_id") == session_id
            and e.get("task_id") == task_id
            and type(e.get("tool")) is str
        }
    )


def keep(root: Path, operation: dict[str, Any], called: list[str], need: str | None) -> bool:
    """Keep one program under ``root``; the first keep of a code hash wins, never rewritten.

    Returns True when this call wrote the file, False when the code was already kept.
    """
    name = kept_name(operation["code_sha256"])
    path = root / f"{name}@{VERSION}.json"
    if path.exists():
        return False
    entry = {
        "format_number": FORMAT_NUMBER,
        "name": name,
        "version": VERSION,
        "trust_tier": operation["trust_tier"],
        "code_origin": CODE_ORIGIN,
        "code_sha256": operation["code_sha256"],
        "called_tools": sorted(set(called)),
        "need": need,
        "operation": {**operation, "name": name, "version": VERSION},
    }
    store.put(root, entry)
    return True


def _known_format(doc: dict[str, Any]) -> bool:
    """True for a file with no format number (the first format) or exactly the known integer."""
    number = doc.get("format_number", FORMAT_NUMBER)
    return type(number) is int and number == FORMAT_NUMBER


def _well_formed(doc: dict[str, Any]) -> bool:
    if any(field not in doc for field in LISTED_FIELDS):
        return False
    if any(type(doc[field]) is not str for field in _STR_FIELDS):
        return False
    tools = doc["called_tools"]
    if type(tools) is not list or any(type(t) is not str for t in tools):
        return False
    return doc["need"] is None or type(doc["need"]) is str


def list_kept(root: Path) -> tuple[list[dict[str, Any]], list[store.BadStoreFile]]:
    """List the kept programs under ``root`` and the files that could not be read or checked.

    Reads only: a missing ``root`` gives two empty lists and is never created.
    """
    if not root.is_dir():
        return [], []
    entries: list[dict[str, Any]] = []
    problems: list[store.BadStoreFile] = []
    for path in sorted(root.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except UnicodeDecodeError:
            problems.append(store.BadStoreFile(path.name, store.BadFileReason.NOT_UTF8))
            continue
        except (ValueError, RecursionError):
            problems.append(store.BadStoreFile(path.name, store.BadFileReason.NOT_JSON))
            continue
        except OSError:
            problems.append(store.BadStoreFile(path.name, store.BadFileReason.UNREADABLE))
            continue
        if not isinstance(doc, dict):
            problems.append(store.BadStoreFile(path.name, store.BadFileReason.NOT_OBJECT))
            continue
        if not _known_format(doc):
            problems.append(store.BadStoreFile(path.name, store.BadFileReason.UNKNOWN_FORMAT))
            continue
        if not _well_formed(doc):
            problems.append(store.BadStoreFile(path.name, store.BadFileReason.BAD_FIELD))
            continue
        entries.append({k: doc[k] for k in LISTED_FIELDS})
    entries.sort(key=lambda e: (e["name"], e["version"]))
    problems.sort(key=lambda p: p.file)
    return entries, problems


class LoadRefusal(str, Enum):
    NOT_FOUND = "kept_not_found"
    UNREADABLE = "kept_unreadable"
    BAD_ENTRY = "kept_bad_entry"
    UNKNOWN_FORMAT = store.BadFileReason.UNKNOWN_FORMAT.value
    CODE_HASH_MISMATCH = reviewed_approval.RefusalReason.CODE_HASH_MISMATCH.value
    AMBIGUOUS = "kept_name_ambiguous"


class KeptLoadError(Exception):
    """A kept program that cannot be loaded; ``reason`` is a LoadRefusal, value-free."""

    def __init__(self, reason: LoadRefusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


def load(root: Path, name: str, version: str) -> dict[str, Any]:
    """Return the kept entry ``name@version`` under ``root``; reads only, never creates root.
    Raises KeptLoadError: NOT_FOUND for a name without NAME_PREFIX, a file name that is not a
    single path part or starts with '.', or no such file; UNREADABLE for OSError/not UTF-8/not
    JSON/RecursionError; UNKNOWN_FORMAT when format_number is present but is not the known
    integer, checked before the other fields; BAD_ENTRY when the document is not a dict, fails
    _well_formed, its
    name/version differ from the asked ones, code_origin != CODE_ORIGIN, operation is not a
    dict with a str code, or, for an entry not marked reviewed,
    contract.code_sha256(operation['code']) != code_sha256; CODE_HASH_MISMATCH for that same
    difference in an entry marked reviewed."""
    file_name = f"{name}@{version}.json"
    if (
        not name.startswith(NAME_PREFIX)
        or Path(file_name).name != file_name
        or file_name.startswith(".")
    ):
        raise KeptLoadError(LoadRefusal.NOT_FOUND)
    path = root / file_name
    if not path.is_file():
        raise KeptLoadError(LoadRefusal.NOT_FOUND)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise KeptLoadError(LoadRefusal.UNREADABLE) from None
    if isinstance(doc, dict) and not _known_format(doc):
        raise KeptLoadError(LoadRefusal.UNKNOWN_FORMAT)
    if not isinstance(doc, dict) or not _well_formed(doc):
        raise KeptLoadError(LoadRefusal.BAD_ENTRY)
    operation = doc.get("operation")
    if (
        doc["name"] != name
        or doc["version"] != version
        or doc["code_origin"] != CODE_ORIGIN
        or type(operation) is not dict
        or type(operation.get("code")) is not str
    ):
        raise KeptLoadError(LoadRefusal.BAD_ENTRY)
    if contract.code_sha256(operation["code"]) != doc["code_sha256"]:
        reviewed = doc["trust_tier"] == reviewed_approval.REVIEWED_TIER
        raise KeptLoadError(LoadRefusal.CODE_HASH_MISMATCH if reviewed else LoadRefusal.BAD_ENTRY)
    return doc


def find(root: Path, part: str) -> dict[str, Any]:
    """Return the one kept entry whose name holds ``part`` (plain, case-sensitive substring);
    reads only. A name that is also part of another name is ambiguous. Raises KeptLoadError:
    NOT_FOUND for no match, AMBIGUOUS for more than one, else whatever ``load`` raises."""
    matches = [e for e in list_kept(root)[0] if part in e["name"]]
    if not matches:
        raise KeptLoadError(LoadRefusal.NOT_FOUND)
    if len(matches) > 1:
        raise KeptLoadError(LoadRefusal.AMBIGUOUS)
    return load(root, matches[0]["name"], matches[0]["version"])


CHECK_FAILED = "kept_check_failed"

NOT_RUNNABLE_TEXT: dict[str, str] = {
    "kept_not_reviewed": "the program is not reviewed",
    "code_hash_mismatch": (
        "its code does not match its recorded hash, so its approval does not verify"
    ),
    "code_run_pin_mismatch": (
        "a tool it calls has changed since it was pinned, is no longer listed or has no recorded "
        "pin"
    ),
    "code_run_upstream_not_configured": "an upstream it calls is not configured",
    "code_run_upstream_not_declared": (
        "no upstream it could use is declared allowed for code runs"
    ),
    "code_run_tool_not_read_only": "a tool it calls is not declared read-only in the config",
    "code_run_write_attempted": "a tool it calls can write, and a kept program may not write",
    "discovered_identity_changed": (
        "the address or command of an upstream it calls has changed since it was pinned"
    ),
    "transport_failed": (
        "an upstream it calls could not be reached, so its tools could not be checked"
    ),
    "code_call_bound_reached": "the call total of an upstream it calls is spent",
    "kept_check_failed": "its approval or tool pins could not be checked",
}


def search(
    root: Path, query: str, specs: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Return the kept entries under ``root`` whose name or need shares a word
    (cs_catalog_search.words) with ``query``: first those run_kept_program would start now with
    ``specs``, then every other match, each group sorted by ``shared_word_count`` (most first),
    then (name, version). Each result holds LISTED_FIELDS plus ``shared_word_count`` (int, the
    distinct words shared), ``runnable`` (bool), ``not_runnable_code`` and ``not_runnable_reason``
    (str, or None when runnable); never code or the approval. A query with no words gives [];
    a file list_kept cannot read or check is skipped. An upstream an approved match names may be
    listed (tools/list only, at most once per search). Runs no program, calls no tool and no
    model, writes nothing. A check that raises gives CHECK_FAILED, never runnable."""
    wanted = cs_catalog_search.words(query)
    if not wanted:
        return []
    entries, _problems = list_kept(root)
    matches = []
    for e in entries:
        held = cs_catalog_search.words(e["name"]) | cs_catalog_search.words(e["need"] or "")
        if shared := len(wanted & held):
            matches.append({**e, "shared_word_count": shared})
    declared = dict(specs or {})
    results: list[dict[str, Any]] = []
    approved: list[dict[str, Any]] = []
    approved_results: list[dict[str, Any]] = []
    for e in matches:
        result = {**e, "runnable": True, "not_runnable_code": None, "not_runnable_reason": None}
        results.append(result)
        try:
            entry = load(root, e["name"], e["version"])
            if entry["trust_tier"] != reviewed_approval.REVIEWED_TIER:
                _mark_not_runnable(result, RunRefusal.NOT_REVIEWED.value, {})
                continue
            verdict = kept_approval.decide(entry, entry.get("approval"), root, declared)
            if not isinstance(verdict, kept_approval.Approved):
                code = verdict.value
                result["runnable"] = False
                result["not_runnable_code"] = code
                result["not_runnable_reason"] = (
                    f"the program is marked reviewed but its approval does not verify ({code})"
                )
                continue
        except KeptLoadError as exc:
            _mark_not_runnable(result, exc.reason.value, {})
            continue
        except Exception:  # noqa: BLE001
            _mark_not_runnable(result, CHECK_FAILED, {})
            continue
        approved.append(entry)
        approved_results.append(result)
    if approved:
        # Function-level: cli imports this module.
        from ad_mcp import cli

        refusals = cli.kept_run_refusals(approved, declared)
        for result, refused in zip(approved_results, refusals, strict=True):
            if refused is not None:
                _mark_not_runnable(result, *refused)
    results.sort(
        key=lambda r: (not r["runnable"], -r["shared_word_count"], r["name"], r["version"])
    )
    return results


def _mark_not_runnable(result: dict[str, Any], code: str, detail: Mapping[str, str]) -> None:
    """Set one search result's refusal code and its fixed text, naming the tool, else the
    upstream, that ``detail`` holds."""
    reason = NOT_RUNNABLE_TEXT.get(code, f"run_kept_program would refuse it: {code}")
    subject = detail.get("tool") or detail.get("upstream")
    if subject:
        reason = f"{reason}: {subject}"
    result["runnable"] = False
    result["not_runnable_code"] = code
    result["not_runnable_reason"] = reason


def describe(root: Path, name: str, version: str) -> dict[str, Any]:
    """Return the LISTED_FIELDS of kept entry ``name@version``, never its code; reads only.
    Adds ``input_names``, the input names its code reads (code_wrap.derive_input_names, static):
    a sorted list, [] when it reads none, or None with ``input_names_determined`` False when the
    code does not settle them.
    Raises KeptLoadError exactly as ``load`` does (NOT_FOUND for an unknown name or version)."""
    doc = load(root, name, version)
    names = code_wrap.derive_input_names(doc["operation"]["code"])
    return {
        **{k: doc[k] for k in LISTED_FIELDS},
        "input_names": None if names is None else list(names),
        "input_names_determined": names is not None,
    }


RUN_SESSION = "kept-run"


class RunRefusal(str, Enum):
    NOT_REVIEWED = "kept_not_reviewed"
    INPUT_UNKNOWN = "kept_input_unknown"
    INPUTS_UNDETERMINED = "kept_inputs_undetermined"


class KeptRunRefused(Exception):
    """A refused or stopped reviewed-program run; ``reason`` is a value-free str: a LoadRefusal,
    RunRefusal, kept_approval.ApprovalRefusal, reviewed_approval.RefusalReason or
    code_wrap.WrapRefusal value, gateway.MASKING_FAILED, or cli.AttendedRunStopped reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _run_refused(
    record_path: Path, name: str, version: str, reason: str, *, caller: str
) -> KeptRunRefused:
    """Append one value-free ``refusal`` event and return the exception for the caller to raise."""
    event = record.make_event(
        kind="refusal",
        session_id=RUN_SESSION,
        task_id=f"run-kept:{name}@{version}",
        caller=caller,
        provenance_ref=code_wrap.DEFAULT_AUTHOR_REF,
        outcome="refused",
        error_type=reason,
        detail={"reason": reason},
    )
    record.validate_event(event)
    record.append(record_path, event)
    return KeptRunRefused(reason)


def require_approved(
    record_path: Path, entry: dict[str, Any], specs: Mapping[str, Any], *, caller: str
) -> None:
    """Pass a loaded entry not marked reviewed; for a reviewed one, apply kept_approval.decide to
    its kept approval: an agent's counts only while ``specs`` declares every tool the code names
    read-only. A refusal appends one refusal event and raises KeptRunRefused."""
    if entry["trust_tier"] != reviewed_approval.REVIEWED_TIER:
        return
    verdict = kept_approval.decide(entry, entry.get("approval"), store_root(), specs)
    if not isinstance(verdict, kept_approval.Approved):
        raise _run_refused(
            record_path, entry["name"], entry["version"], verdict.value, caller=caller
        )


def run_reviewed(
    record_path: Path,
    name: str,
    version: str,
    specs: dict[str, Any],
    *,
    inputs: dict[str, Any] | None = None,
    caller: str = "local",
) -> Any:
    """Run one reviewed kept program, selected only by ``name`` and ``version``, once through the
    attended Code Mode path (cli.rerun_kept_program): Monty, the code-run gate's decision on
    every call with writes judged off whatever AD_MCP_WRITES_ENABLED says, the pre-check and each
    upstream's spend_ledger total, a value-free record, print output discarded, exactly one
    reuse_hit. Takes no code. Optional ``inputs`` reach the program as the command line's --arg
    values do. With inputs given, after the approval check and before any upstream is opened,
    INPUTS_UNDETERMINED is refused when code_wrap.derive_input_names gives None, and INPUT_UNKNOWN
    when an input name is not in its result; each refusal is one event holding neither names nor
    values. A load failure or a tier other than reviewed_approval.REVIEWED_TIER writes one refusal
    event and raises KeptRunRefused before any upstream is opened or executor started, and so does
    a kept approval that the shared rerun path refuses (require_approved); a pre-call stop or wrap
    refusal raises KeptRunRefused with its typed reason. Else returns the runner result."""
    try:
        entry = load(store_root(), name, version)
    except KeptLoadError as exc:
        raise _run_refused(
            record_path, name, version, exc.reason.value, caller=caller
        ) from None
    if entry["trust_tier"] != reviewed_approval.REVIEWED_TIER:
        raise _run_refused(
            record_path, name, version, RunRefusal.NOT_REVIEWED.value, caller=caller
        )
    if inputs:
        # Approval comes first, so an unapproved program's input names are not disclosed.
        require_approved(record_path, entry, specs, caller=caller)
        readable = code_wrap.derive_input_names(entry["operation"]["code"])
        if readable is None:
            raise _run_refused(
                record_path, name, version, RunRefusal.INPUTS_UNDETERMINED.value, caller=caller
            )
        if not set(inputs) <= set(readable):
            raise _run_refused(
                record_path, name, version, RunRefusal.INPUT_UNKNOWN.value, caller=caller
            )
    # Function-level: cli imports this module.
    from ad_mcp import cli

    try:
        return cli.rerun_kept_program(
            name, version, inputs or {}, specs, record_path, entry=entry, caller=caller
        )
    except cli.AttendedRunStopped as exc:
        raise KeptRunRefused(exc.reason) from None
    except code_wrap.WrapRefused as exc:
        raise KeptRunRefused(exc.reason.value) from None


def require_detector(record_path: Path, name: str, version: str, *, caller: str) -> None:
    """Wait for the personal data detector; a failed load appends one refusal event and raises
    KeptRunRefused with gateway.MASKING_FAILED. Called only by the served run tool, before the
    program can reach an upstream."""
    # Function-level: gateway is imported through contract in a cycle.
    from ad_mcp.gateway import MASKING_FAILED

    try:
        result_masking.require_loaded()
    except result_masking.DetectionIncomplete:
        raise _run_refused(record_path, name, version, MASKING_FAILED, caller=caller) from None


def mask_served_value(
    record_path: Path, name: str, version: str, tool: str, value: Any, *, caller: str
) -> Any:
    """Return the value of one served run with personal data masked (result_masking.mask_value).
    Records one result_masked event per kind, naming ``tool`` and the kind only. Any masking
    failure appends one refusal event and raises KeptRunRefused with gateway.MASKING_FAILED, so
    nothing of the value is returned. Only the served tool calls this: a command-line run and the
    comparison commands keep the unmasked value."""
    # Function-level: gateway is imported through contract in a cycle.
    from ad_mcp.gateway import MASKING_FAILED

    try:
        masked, kinds = result_masking.mask_value(value)
    except Exception:  # noqa: BLE001 - fail closed whatever detection raised
        raise _run_refused(record_path, name, version, MASKING_FAILED, caller=caller) from None
    for kind in kinds:
        record.append(
            record_path,
            record.make_event(
                kind="result_masked",
                session_id=RUN_SESSION,
                task_id=f"run-kept:{name}@{version}",
                caller=caller,
                provenance_ref=code_wrap.DEFAULT_AUTHOR_REF,
                tool=tool,
                detail={"masked_kind": kind},
            ),
        )
    return masked


PROMOTION_SESSION = "kept-promotion"


class PromoteRefusal(str, Enum):
    ALREADY_REVIEWED = "kept_already_reviewed"
    RECORD_WRITE_FAILED = "kept_record_write_failed"


class KeptPromotionRefused(Exception):
    """A refused kept promotion; ``reason`` is a value-free str: a LoadRefusal, PromoteRefusal,
    kept_approval.ApprovalRefusal or reviewed_approval.RefusalReason value."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _promotion_event(
    kind: str,
    name: str,
    version: str,
    identity: dict[str, str] | None,
    outcome: str,
    reason: str | None,
    detail: dict[str, str],
) -> dict[str, Any]:
    event = record.make_event(
        kind=kind,
        session_id=PROMOTION_SESSION,
        task_id=f"promote-kept:{name}@{version}",
        caller="local",
        provenance_ref=code_wrap.DEFAULT_AUTHOR_REF,
        operation=identity,
        outcome=outcome,
        error_type=reason,
        detail=detail,
    )
    record.validate_event(event)
    return event


def _refuse(
    record_path: Path, name: str, version: str, identity: dict[str, str] | None, reason: str
) -> KeptPromotionRefused:
    """Append one value-free ``refusal`` event and return the exception for the caller to raise."""
    detail = {"reason": reason, "to_trust_tier": reviewed_approval.REVIEWED_TIER}
    event = _promotion_event("refusal", name, version, identity, "refused", reason, detail)
    record.append(record_path, event)
    return KeptPromotionRefused(reason)


def promote(
    root: Path,
    record_path: Path,
    name: str,
    version: str,
    *,
    approval: object,
    specs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Raise one kept model-written program to reviewed_approval.REVIEWED_TIER with an operator
    or agent approval naming its exact code hash.

    kept_approval.decide decides, against the trusted keys it reads itself. An agent approval
    counts only when ``specs``, the operator's configured upstreams, declares every tool the code
    names read-only; without ``specs`` none is declared. The event's ``approver_kind`` is taken
    from the key that verified. The signed approval is kept in the entry under ``approval`` and
    checked again before every run. An entry already marked reviewed is refused ALREADY_REVIEWED
    only while its kept approval still passes that check; otherwise it can be promoted again.
    ``code_origin`` and the embedded operation are never changed. Writes only the kept file and
    ``record_path``, never the promotion ledger. Every outcome but RECORD_WRITE_FAILED appends
    exactly one event; a refusal raises KeptPromotionRefused and leaves the kept file as it was.
    """
    declared = {} if specs is None else specs
    try:
        entry = load(root, name, version)
    except KeptLoadError as exc:
        raise _refuse(record_path, name, version, None, exc.reason.value) from None
    identity = {
        "name": entry["name"],
        "version": entry["version"],
        "code_sha256": entry["code_sha256"],
    }
    if entry["trust_tier"] == reviewed_approval.REVIEWED_TIER and isinstance(
        kept_approval.decide(entry, entry.get("approval"), root, declared),
        kept_approval.Approved,
    ):
        reason = PromoteRefusal.ALREADY_REVIEWED.value
        raise _refuse(record_path, name, version, identity, reason)
    verdict = kept_approval.decide(entry, approval, root, declared)
    if not isinstance(verdict, kept_approval.Approved):
        raise _refuse(record_path, name, version, identity, verdict.value)
    promoted = {
        **entry,
        "trust_tier": reviewed_approval.REVIEWED_TIER,
        "approval": dict(approval),
    }
    detail = {
        "from_trust_tier": entry["trust_tier"],
        "to_trust_tier": reviewed_approval.REVIEWED_TIER,
        "code_origin": CODE_ORIGIN,
        "approver_kind": verdict.kind.value,
    }
    event = _promotion_event("promotion", name, version, identity, "ok", None, detail)
    before = (root / f"{name}@{version}.json").read_bytes()
    store.put(root, promoted)
    try:
        record.append(record_path, event)
    except OSError:
        store.restore_stored_bytes(root, name, version, before)
        raise KeptPromotionRefused(PromoteRefusal.RECORD_WRITE_FAILED.value) from None
    return event
