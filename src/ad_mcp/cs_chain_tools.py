"""Chains offered as agent tools.

Each chain document becomes one tool spec (name, description, input schema). One call to a
chain tool is one runner execution on Monty under the given account binding, with the
data-flow check on for that execution only. Reads no environment and mutates no setting:
the binding, the check and the opt-in reach the runner only as per-call parameters. The
in-chain tool calls of a call are counted from the typed ``tool_call`` events it appends
to the record, never from its return value or output.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import record


class ChainToolRefusal(str, Enum):
    UNKNOWN_CHAIN_TOOL = "unknown_chain_tool"
    CHAIN_DOCUMENT_INVALID = "chain_document_invalid"


class ChainToolError(Exception):
    """A chain-tool refusal carrying its typed reason."""

    def __init__(self, reason: ChainToolRefusal):
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True)
class ChainCall:
    """One chain-tool call's outcome. ``kind`` is the submitted outcome's kind verbatim;
    ``in_chain_tool_calls`` is the count of ``tool_call`` events the call appended."""

    tool: str
    kind: str
    value: Any = None
    reason: str | None = None
    in_chain_tool_calls: int = 0


def build_chain_tools(chains: Mapping[str, dict]) -> list[dict]:
    """Return one tool spec per chain document, sorted by name, with exactly the keys
    ``name``, ``description`` and ``inputSchema`` taken from the document's ``name``,
    ``summary`` and ``inputs``. A document lacking any of them, or repeating a name, is
    refused with ``chain_document_invalid``."""
    tools: list[dict] = []
    seen: set[str] = set()
    for doc in chains.values():
        valid = (
            isinstance(doc.get("name"), str)
            and doc["name"]
            and isinstance(doc.get("summary"), str)
            and isinstance(doc.get("inputs"), dict)
        )
        if not valid or doc["name"] in seen:
            raise ChainToolError(ChainToolRefusal.CHAIN_DOCUMENT_INVALID)
        seen.add(doc["name"])
        tools.append(
            {"name": doc["name"], "description": doc["summary"], "inputSchema": doc["inputs"]}
        )
    return sorted(tools, key=lambda spec: spec["name"])


def dispatch_chain_call(
    chains: Mapping[str, dict],
    tool_name: str,
    arguments: dict[str, Any],
    *,
    account: str,
    record_path: Path,
    monty_runs_generated_unreviewed: bool = False,
    tool_backend: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    return_size_limit_bytes: int | None = None,
) -> ChainCall:
    """Run the chain whose name equals ``tool_name`` exactly, once, on Monty, bound to
    ``account`` with the data-flow check on for this execution only. An unoffered name is
    refused with ``unknown_chain_tool`` before anything runs. ``return_size_limit_bytes`` is
    handed to ``cli.run_submitted_operation`` unchanged (None: its default bound)."""
    offered = {spec["name"] for spec in build_chain_tools(chains)}
    if tool_name not in offered:
        raise ChainToolError(ChainToolRefusal.UNKNOWN_CHAIN_TOOL)
    chain = next(doc for doc in chains.values() if doc["name"] == tool_name)
    # Same import-cycle pattern as cs_chain_arm._run_chain: cli imports cs_context_ledger
    # lazily.
    from ad_mcp import cli

    start = len(record.read(record_path))
    outcome = cli.run_submitted_operation(
        chain,
        dict(arguments),
        record_path=record_path,
        monty_runs_generated_unreviewed=monty_runs_generated_unreviewed,
        account_binding=account,
        data_flow_check=True,
        tool_backend=tool_backend,
        return_size_limit_bytes=return_size_limit_bytes,
    )
    in_chain = sum(1 for e in record.read(record_path)[start:] if e["kind"] == "tool_call")
    return ChainCall(tool_name, outcome.kind, outcome.value, outcome.reason, in_chain)
