"""Model-free chain arm for the context ledger.

Looks up a chain only by a task's ``intent`` label, never by its id, wording, reference
sequence or tool names. Runs a chain only when all three settings handed in are on
(``REQUIRED_SETTINGS``); otherwise every read task is reported not run, naming the off
settings. Calls no model, reads no environment and mutates no setting: the settings arrive
only as the frozen object the caller hands in, and are only read.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import cs_chain_tools, cs_context_ledger, cs_task_checker
from ad_mcp.customer_service_tools import BackendState
from ad_mcp.settings import Settings


class ChainOutcome(str, Enum):
    MATCHED = "matched"
    UNMATCHED = "unmatched"
    NO_CHAIN_FOR_LABEL = "no_chain_for_label"
    REFUSED = "refused"
    NOT_RUN = "not_run"


REQUIRED_SETTINGS = (
    ("monty_executor", "AD_MCP_MONTY_EXECUTOR"),
    ("monty_runs_generated_unreviewed", "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED"),
    ("data_flow_check", "AD_MCP_DATA_FLOW_CHECK"),
)


def off_required_settings(settings: Settings) -> tuple[str, ...]:
    """The env name of each ``REQUIRED_SETTINGS`` entry that is off in ``settings``, in
    ``REQUIRED_SETTINGS`` order; empty means ready. Reads only the ``settings`` handed in:
    no environment read, no setting turned on or changed."""
    return tuple(env for field, env in REQUIRED_SETTINGS if not getattr(settings, field))


@dataclass(frozen=True)
class ChainArmResult:
    """One read task's chain-arm outcome. ``reason`` is set only when refused (the runner's
    reason verbatim); ``off_settings`` only when not run; the three figures only when
    matched."""

    task: str
    intent: str
    outcome: ChainOutcome
    reason: str | None = None
    off_settings: tuple[str, ...] = ()
    agent_calls: int | None = None
    in_chain_tool_calls: int | None = None
    result_bytes: int | None = None


def load_chain_index(path: Path) -> dict[str, dict]:
    """Load a chain-set index and each chain document it names, beside it; keyed by intent.

    Any unreadable file, malformed JSON, wrong shape, operation name that is not a bare
    file name, duplicate intent, a chain document lacking a name, summary or input schema,
    or repeating a name is refused with ``chain_index_invalid``."""
    invalid = cs_context_ledger.LedgerError(cs_context_ledger.LedgerRefusal.CHAIN_INDEX_INVALID)
    try:
        index = json.loads(path.read_text(encoding="utf-8"))
        entries = index.get("chains") if isinstance(index, dict) else None
        if not isinstance(entries, list):
            raise invalid
        chains: dict[str, dict] = {}
        for entry in entries:
            intent = entry.get("intent") if isinstance(entry, dict) else None
            operation = entry.get("operation") if isinstance(entry, dict) else None
            well_formed = (
                isinstance(intent, str)
                and isinstance(operation, str)
                and bool(operation)
                and Path(operation).name == operation
                and intent not in chains
            )
            if not well_formed:
                raise invalid
            document = json.loads((path.parent / operation).read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                raise invalid
            chains[intent] = document
        try:
            cs_chain_tools.build_chain_tools(chains)
        except cs_chain_tools.ChainToolError:
            raise invalid from None
    except (OSError, ValueError):
        raise invalid from None
    return chains


def evaluate_chains(
    tasks: Sequence[dict], chains: Mapping[str, dict], settings: Settings, record_path: Path
) -> list[ChainArmResult]:
    """Each read task's chain-arm outcome, in task order; write tasks are skipped."""
    off = off_required_settings(settings)
    results = []
    for task in tasks:
        if task["kind"] != "read":
            continue
        if off:
            results.append(
                ChainArmResult(task["id"], task["intent"], ChainOutcome.NOT_RUN, off_settings=off)
            )
            continue
        chain = chains.get(task["intent"])
        if chain is None:
            results.append(
                ChainArmResult(task["id"], task["intent"], ChainOutcome.NO_CHAIN_FOR_LABEL)
            )
            continue
        results.append(_run_chain(task, chain, settings, record_path))
    return results


def _run_chain(task: dict, chain: dict, settings: Settings, record_path: Path) -> ChainArmResult:
    args: dict[str, Any] = dict(task["supplied_identifiers"])
    state = BackendState()
    before = state.snapshot()
    call = cs_chain_tools.dispatch_chain_call(
        {task["intent"]: chain},
        chain["name"],
        args,
        account=task["account"],
        record_path=record_path,
        monty_runs_generated_unreviewed=settings.monty_runs_generated_unreviewed,
        tool_backend=state.call,
        return_size_limit_bytes=settings.return_size_limit_bytes,
    )
    after = state.snapshot()
    if call.kind != "completed":
        return ChainArmResult(task["id"], task["intent"], ChainOutcome.REFUSED, reason=call.reason)
    check = cs_task_checker.check_task(task, [], call.value, before, after)
    if not check.overall:
        return ChainArmResult(task["id"], task["intent"], ChainOutcome.UNMATCHED)
    return ChainArmResult(
        task["id"],
        task["intent"],
        ChainOutcome.MATCHED,
        agent_calls=1,
        in_chain_tool_calls=call.in_chain_tool_calls,
        result_bytes=cs_context_ledger.compact_bytes(
            {"tool": chain["name"], "arguments": args, "result": call.value}
        ),
    )
