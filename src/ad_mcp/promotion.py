"""Promote one session-private operation to ``promoted`` for a named owner.

The order is fixed: the checks run first (owner, operation key, session
visibility, already promoted), then ``contract.validate`` runs on the promoted
candidate, then the ``promotion`` event is built and validated, then the
candidate is written with ``store.put``, and the event is appended to the promotion ledger
(``promotion_events.append``, skipped when ``record_path`` is the ledger) and then to
``record_path`` with ``record.append``. Every refusal, and a damaged stored file, is raised before
``store.put``, so a refused promotion writes neither the store nor the record.

Only ``visibility`` and ``owner`` change; ``trust_tier`` and every other field
are copied unchanged, so a ``generated_unreviewed`` operation fails the
contract and is refused.

The stored file's exact bytes are captured before ``store.put``. If either append
then raises ``OSError``, those bytes are written back and ``PromotionRefused`` is raised
with code ``RECORD_WRITE_FAILED``, so the store shows the operation unpromoted and the
same promotion can be run again.

A write-ahead intent (the prepared event and the stored file's prior bytes) is written by
``promotion_events.write_intent`` before ``store.put`` and cleared after the appends. A promotion
interrupted at any step reads back, on the next ``promotion_events.lookup`` or ``promote`` of the
same key, either unchanged with no promotion event or promoted with its one event; an
interruption after ``store.put`` and before the ledger append is rolled back and recorded as one
``promotion_repaired`` event. Still not handled: a failure while writing the captured bytes back
propagates unhandled, and concurrent writers are not locked.

With ``upstreams`` given, after the visibility checks and before ``contract.validate``, each
dependency on a configured upstream is judged by
``discovered_admission.admit_operation_dependencies``, the rule ``ad-mcp run-operation``
applies; its refusal (or an upstream the config does not name, ``missing_external_server``) is
raised with that typed reason as the code, before any write. A ``generated_unreviewed``
operation is never listed.

With an approval given, ``reviewed_approval.verify`` decides, with no setting, whether
``trust_tier`` becomes ``promoted_reviewed``; a refused approval records one ``refusal`` event
carrying the verifier's reason and leaves the store unchanged.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ad_mcp import contract, promotion_events, record, reviewed_approval, store
from ad_mcp.catalog import CatalogEntry


class PromotionRefused(Exception):
    """A promotion refused with the store left as it was, with a machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class UpstreamListing:
    """The configured upstreams an operation names, as the run path judges them: each one's
    current listing by tool name, its recorded pins and the operator's read-only values."""

    listed: Mapping[str, Mapping[str, Any]]
    recorded_pins: Mapping[str, Mapping[str, Mapping[str, str]]]
    read_only_overrides: Mapping[str, Mapping[str, bool]]


def promote(
    store_root: Path,
    record_path: Path,
    name: str,
    version: str,
    *,
    session_id: str,
    owner: str,
    catalog: dict[str, CatalogEntry],
    upstreams: Callable[[dict[str, Any]], UpstreamListing] | None = None,
    approval: object = None,
    public_key: bytes = b"",
    caller: str = "local",
    _step_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Promote ``name@version`` from ``session_id``'s store and return the recorded event.

    Raises ``PromotionRefused`` on any refusal, and ``record.EventValidationError``
    if the event does not match the schema; neither writes anything.
    Raises ``store.BadStoreFiles`` naming the stored file when it cannot be read or
    checked, including a missing stored ``owner``; that too writes nothing.
    Raises ``PromotionRefused`` with code ``RECORD_WRITE_FAILED`` when the event cannot be
    written, after putting the stored file's original bytes back.

    With approval given, reviewed_approval.verify is called on it with the stored name, version
    and code_sha256 and public_key; a Refusal appends one refusal event to record_path and
    raises PromotionRefused with the verifier's reason value as code, writing nothing to the
    store; an Accepted sets trust_tier to promoted_reviewed. With approval None trust_tier is
    copied unchanged. No setting changes this.
    """
    if not owner.strip():
        raise PromotionRefused("OWNER_INVALID", "owner must be a non-blank string")

    def _step(step: str) -> None:
        if _step_hook is not None:
            _step_hook(step)

    try:
        promotion_events.repair(name, version)
        operation = store.get(store_root, name, version, session_id, require=("owner",))
    except store.InvalidOperationKey as exc:
        raise PromotionRefused("INVALID_OPERATION_KEY", str(exc)) from exc
    except store.OperationNotFound as exc:
        raise PromotionRefused("OPERATION_NOT_FOUND", str(exc)) from exc

    if operation["visibility"] == "promoted":
        raise PromotionRefused("ALREADY_PROMOTED", f"{name}@{version}")

    from_visibility = operation["visibility"]
    candidate = {**operation, "visibility": "promoted", "owner": owner}
    if approval is not None:
        verdict = reviewed_approval.verify(
            approval,
            name=name,
            version=version,
            current_code_sha256=operation["code_sha256"],
            public_key=public_key,
        )
        if isinstance(verdict, reviewed_approval.Refusal):
            _record_approval_refusal(record_path, operation, session_id, caller, verdict.reason)
            raise PromotionRefused(verdict.reason.value, f"{name}@{version}")
        candidate["trust_tier"] = reviewed_approval.REVIEWED_TIER
    tool_catalog = catalog
    # A model-written operation is never listed against an upstream: it goes straight to the
    # contract, which refuses it as before.
    if upstreams is not None and operation.get("trust_tier") != "generated_unreviewed":
        tool_catalog = _with_upstream_dependencies(operation, catalog, upstreams)
    try:
        contract.validate(candidate, tool_catalog)
        # The event this promotion writes counts as present, so promotion never refuses itself.
        identity = {k: candidate[k] for k in ("name", "version", "code_sha256")}
        reason, _ = promotion_events.lookup(
            candidate, pending=[{"kind": "promotion", "operation": identity}]
        )
        if reason is not None:
            raise contract.ContractError(reason, "no recorded promotion event")
    except contract.ContractError as exc:
        raise PromotionRefused("CONTRACT_FAILED", str(exc)) from exc

    event = record.make_event(
        kind="promotion",
        session_id=session_id,
        task_id=f"promote:{name}@{version}",
        caller=caller,
        provenance_ref=operation["provenance"]["author_ref"],
        operation={k: candidate[k] for k in ("name", "version", "code_sha256")},
        outcome="ok",
        detail={
            "from_visibility": from_visibility,
            "to_visibility": "promoted",
            "owner": owner,
            "previous_owner": operation["owner"],
        },
    )
    if approval is not None:
        event["detail"]["from_trust_tier"] = operation["trust_tier"]
        event["detail"]["to_trust_tier"] = candidate["trust_tier"]
    record.validate_event(event)

    before = store.read_stored_bytes(store_root, name, version)
    _step("before_intent_write")
    promotion_events.write_intent(store_root, event, before)
    _step("after_intent_write")
    store.put(store_root, candidate)
    _step("after_store_write")
    try:
        if Path(record_path).resolve() != promotion_events.ledger_path().resolve():
            promotion_events.append(event)
        _step("after_ledger_append")
        record.append(record_path, event)
        _step("after_record_append")
    except OSError as exc:
        store.restore_stored_bytes(store_root, name, version, before)
        promotion_events.clear_intent(name, version)
        raise PromotionRefused(
            "RECORD_WRITE_FAILED", f"promotion event not recorded: {exc}"
        ) from exc
    promotion_events.clear_intent(name, version)
    return event


def _record_approval_refusal(
    record_path: Path,
    operation: dict[str, Any],
    session_id: str,
    caller: str,
    reason: reviewed_approval.RefusalReason,
) -> None:
    """Append the one refusal event of a refused reviewed approval to ``record_path``."""
    event = record.make_event(
        kind="refusal",
        session_id=session_id,
        task_id=f"promote:{operation['name']}@{operation['version']}",
        caller=caller,
        provenance_ref=operation["provenance"]["author_ref"],
        operation={k: operation[k] for k in ("name", "version", "code_sha256")},
        outcome="refused",
        error_type=reason.value,
        detail={"reason": reason.value, "to_trust_tier": reviewed_approval.REVIEWED_TIER},
    )
    record.validate_event(event)
    record.append(record_path, event)


def _with_upstream_dependencies(
    operation: dict[str, Any],
    catalog: dict[str, CatalogEntry],
    upstreams: Callable[[dict[str, Any]], UpstreamListing],
) -> dict[str, CatalogEntry]:
    """The catalog plus each upstream dependency the run-path rule admits; raises
    PromotionRefused with that rule's typed reason as its code."""
    # Function-level: an unconfigured promotion loads neither module.
    from ad_mcp import discovered_admission
    from ad_mcp.external_config import ConfigError

    try:
        listing = upstreams(operation)
    except ConfigError as exc:
        raise PromotionRefused(exc.reason.value, exc.field) from exc
    judged = discovered_admission.admit_operation_dependencies(
        operation, listing.listed, listing.recorded_pins, listing.read_only_overrides
    )
    if isinstance(judged, discovered_admission.DependencyRefusal):
        raise PromotionRefused(judged.reason.value, judged.tool)
    admitted = {
        tool: CatalogEntry(tool=tool, schema_sha256=digest, effect_class="read_only")
        for tool, digest in judged.items()
    }
    return {**catalog, **admitted}
