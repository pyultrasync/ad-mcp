"""Contract validation: CONTRACT.md's seven ordered steps.

Steps 1 to 6 are static: ``validate()`` checks the document shape, the
code hash and the catalog-relative facts (dependency existence, effect
class, promotion) with no code ever run. Step 7 is behavioural: each
declared example is run through the real executor and gateway and its
output compared to ``expected``; that needs a catalog, a capability and a
timeout the static steps do not, so it is the separate function
``validate_behaviour()`` rather than a seventh step inside ``validate()``.
A caller that wants the full seven-step order runs both, in order.
"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from pathlib import Path
from typing import Any

import jsonschema

from ad_mcp import executor, promotion_events
from ad_mcp.catalog import CatalogEntry
from ad_mcp.gateway import Capability, Gateway, capability_for

_SCHEMA_PATH = Path(__file__).parent / "schemas" / "operation.schema.json"
_OPERATION_SCHEMA = json.loads(_SCHEMA_PATH.read_text())
_VALIDATOR = jsonschema.Draft202012Validator(_OPERATION_SCHEMA)

_NAME_PATTERN = re.compile(_OPERATION_SCHEMA["properties"]["name"]["pattern"])
_VERSION_PATTERN = re.compile(_OPERATION_SCHEMA["properties"]["version"]["pattern"])
_VISIBILITY_PATTERN = re.compile(_OPERATION_SCHEMA["properties"]["visibility"]["pattern"])
_OPERATION_DEPENDENCY_PREFIX = "op:"
# The operation input naming a declared example's account.
_EXAMPLE_ACCOUNT_ARGUMENT = "customer_id"

# Lower index means a weaker effect: an operation's effect_class may never
# rank below the strongest of its dependencies'.
_EFFECT_RANK = {"read_only": 0, "idempotent_write": 1, "external_effect": 2}


class ContractError(Exception):
    """One failed contract validation step, with a machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def validate(
    operation: dict[str, Any],
    catalog: dict[str, CatalogEntry],
    *,
    events: list[dict[str, Any]] | None = None,
) -> None:
    """Run the static validation steps 1 to 6 in order; raise on the first failure.

    Step 7, behavioural, is ``validate_behaviour()``. ``events``, when given, is
    the execution record's events (as returned by ``record.read``) and enables
    step 6's promotion-event rule; None (the default) leaves step 6 checking only
    its first two rules.
    """
    _check_schema(operation)
    _check_name_and_version(operation)
    _check_code_hash(operation)
    _check_dependencies_known(operation, catalog)
    _check_effect_class_floor(operation, catalog)
    _check_promotion(operation, events)


def validate_behaviour(
    operation: dict[str, Any],
    catalog: dict[str, CatalogEntry],
    *,
    timeout_s: float = 10.0,
    account_binding: str | None = None,
) -> None:
    """Step 7: run every declared example through the executor and gateway.

    Each example's ``args`` runs through the real sandboxed executor,
    with tool calls forwarded through a real ``Gateway`` built from
    ``catalog``, exactly as a live task would run. Raises ``ContractError``
    on the first example whose execution does not finish ``ok``, or whose
    execution served any tool refusal even if it finished ``ok``
    (``EXAMPLE_EXECUTION_FAILED``: a refusal makes whatever value the
    operation's own code returned afterward untrustworthy, the same
    reasoning ``runner.py`` applies to a live task), or whose output does
    not equal its declared ``expected`` (``EXAMPLE_MISMATCH``).
    Output-schema validity is not re-checked here: the runner
    (``runner.py``) is where a live task's output is validated against
    ``outputs``; this step only pins each worked example to its own
    declared answer.

    With ``account_binding`` set, the gateway is built under that binding and
    only examples whose ``customer_id`` argument equals it are run; none
    matching runs nothing and raises nothing. None (the default) runs every
    example unbound, as before.
    """
    with tempfile.TemporaryDirectory(prefix="ad_mcp_contract_") as tmp_dir:
        record_path = Path(tmp_dir) / "events.jsonl"
        gateway = Gateway(
            catalog,
            record_path,
            "contract-check",
            "contract-check",
            "contract",
            account_binding=account_binding,
        )
        for index, example in enumerate(operation["examples"]):
            if (
                account_binding is not None
                and example["args"].get(_EXAMPLE_ACCOUNT_ARGUMENT) != account_binding
            ):
                continue
            # A fresh Capability (and so a fresh execution_id) per example: each
            # example is its own independent run, not a share of one execution's
            # tool-call-count budget on the Gateway.
            capability = capability_for(operation, timeout_s)
            _check_one_example(operation, gateway, capability, timeout_s, index, example)


def _check_one_example(
    operation: dict[str, Any],
    gateway: Gateway,
    capability: Capability,
    timeout_s: float,
    index: int,
    example: dict[str, Any],
) -> None:
    exec_result = executor.run(
        code=operation["code"],
        entrypoint=operation["entrypoint"],
        args=example["args"],
        tool_caller=lambda name, args: gateway.call(capability, name, args),
        timeout_s=timeout_s,
    )
    if exec_result.outcome != "ok":
        raise ContractError(
            "EXAMPLE_EXECUTION_FAILED",
            f"example {index} did not run: {exec_result.outcome} ({exec_result.error_type})",
        )
    if exec_result.tool_refusal_reason is not None:
        raise ContractError(
            "EXAMPLE_EXECUTION_FAILED",
            f"example {index} served a tool refusal ({exec_result.tool_refusal_reason}); a "
            "refused call makes the example untrustworthy even when the value returned "
            "afterward happens to equal 'expected'",
        )
    if exec_result.value != example["expected"]:
        raise ContractError(
            "EXAMPLE_MISMATCH",
            f"example {index}: expected {example['expected']!r}, got {exec_result.value!r}",
        )


def _check_schema(operation: dict[str, Any]) -> None:
    errors = sorted(_VALIDATOR.iter_errors(operation), key=str)
    if errors:
        raise ContractError("SCHEMA_INVALID", "; ".join(str(error.message) for error in errors))


def _check_name_and_version(operation: dict[str, Any]) -> None:
    if not _NAME_PATTERN.fullmatch(operation["name"]):
        raise ContractError(
            "NAME_INVALID", f"name does not match the naming rule: {operation['name']!r}"
        )
    if not _VERSION_PATTERN.fullmatch(operation["version"]):
        raise ContractError("VERSION_INVALID", f"version is not semantic: {operation['version']!r}")


def visibility_is_valid(value: Any) -> bool:
    """True when ``value`` is a visibility the schema allows: ``promoted`` or ``session:<id>``."""
    return isinstance(value, str) and _VISIBILITY_PATTERN.fullmatch(value) is not None


def code_sha256(code: str) -> str:
    """SHA-256 of ``code`` as UTF-8 bytes, no normalisation (CONTRACT.md ``code_sha256``)."""
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _check_code_hash(operation: dict[str, Any]) -> None:
    actual = code_sha256(operation["code"])
    if actual != operation["code_sha256"]:
        raise ContractError(
            "CODE_HASH_MISMATCH", f"code_sha256 does not match code: expected {actual}"
        )


def _check_dependencies_known(operation: dict[str, Any], catalog: dict[str, CatalogEntry]) -> None:
    """Step 4: every dependency exists in the catalog with the same hash.

    An ``op:<name>@<version>`` dependency (composition, reserved for a
    later version) is refused here rather than looked up, since the
    catalog only ever holds raw tools.
    """
    for dependency in operation["dependencies"]:
        if dependency["tool"].startswith(_OPERATION_DEPENDENCY_PREFIX):
            raise ContractError(
                "composition_unsupported_v0",
                f"operation dependencies are refused in v0: {dependency['tool']}",
            )
        entry = catalog.get(dependency["tool"])
        if entry is None:
            raise ContractError(
                "DEPENDENCY_UNKNOWN", f"dependency not in catalog: {dependency['tool']}"
            )
        if entry.schema_sha256 != dependency["schema_sha256"]:
            raise ContractError(
                "DEPENDENCY_HASH_MISMATCH",
                f"schema_sha256 mismatch for {dependency['tool']}: operation has "
                f"{dependency['schema_sha256']}, catalog has {entry.schema_sha256}",
            )


def _check_effect_class_floor(operation: dict[str, Any], catalog: dict[str, CatalogEntry]) -> None:
    """Step 5: each dependency's declared effect_class matches the catalog's,
    and the operation's own effect_class is at least the strongest of them."""
    for dependency in operation["dependencies"]:
        entry = catalog[dependency["tool"]]
        if entry.effect_class != dependency["effect_class"]:
            raise ContractError(
                "DEPENDENCY_EFFECT_CLASS_MISMATCH",
                f"declared effect_class for {dependency['tool']} is "
                f"{dependency['effect_class']!r}, catalog has {entry.effect_class!r}",
            )
    floor = max(
        (_EFFECT_RANK[catalog[d["tool"]].effect_class] for d in operation["dependencies"]),
        default=_EFFECT_RANK["read_only"],
    )
    if _EFFECT_RANK[operation["effect_class"]] < floor:
        raise ContractError(
            "EFFECT_CLASS_TOO_LOW",
            f"effect_class {operation['effect_class']!r} is lower than a dependency's effect class",
        )


def _check_promotion(
    operation: dict[str, Any], events: list[dict[str, Any]] | None = None
) -> None:
    """Step 6: visibility follows promotion.

    CONTRACT.md step 6 has three rules: ``promoted`` requires trust_tier
    ``primitive`` or ``promoted_reviewed``; ``generated_unreviewed``
    requires ``session:`` visibility; ``promoted_reviewed`` requires an
    owner (already required by the schema) and a recorded promotion
    event. The third rule's event lives in the execution record, which
    this validator never reads itself; it is checked only when the caller
    passes that record's events (as returned by ``record.read``), and with
    ``events=None`` only the first two rules are checked.
    """
    _check_promoted_visibility_requires_trust_tier(operation)
    _check_generated_unreviewed_requires_session_visibility(operation)
    if events is not None:
        _check_promoted_reviewed_requires_promotion_event(operation, events)


def _check_promoted_visibility_requires_trust_tier(operation: dict[str, Any]) -> None:
    if operation["visibility"] == "promoted" and operation["trust_tier"] not in (
        "primitive",
        "promoted_reviewed",
    ):
        raise ContractError(
            "PROMOTED_VISIBILITY_REQUIRES_TRUST_TIER",
            f"visibility 'promoted' requires trust_tier primitive or promoted_reviewed, "
            f"got {operation['trust_tier']!r}",
        )


def _check_generated_unreviewed_requires_session_visibility(operation: dict[str, Any]) -> None:
    if operation["trust_tier"] == "generated_unreviewed" and not operation["visibility"].startswith(
        "session:"
    ):
        raise ContractError(
            "GENERATED_UNREVIEWED_REQUIRES_SESSION_VISIBILITY",
            f"trust_tier generated_unreviewed requires session: visibility, "
            f"got {operation['visibility']!r}",
        )


def _check_promoted_reviewed_requires_promotion_event(
    operation: dict[str, Any], events: list[dict[str, Any]]
) -> None:
    if operation["trust_tier"] != "promoted_reviewed":
        return
    if not promotion_events.has_matching_event(operation, events):
        raise ContractError(
            promotion_events.REFUSAL_REASON,
            f"trust_tier promoted_reviewed requires a recorded promotion event for "
            f"{operation['name']}@{operation['version']}",
        )
