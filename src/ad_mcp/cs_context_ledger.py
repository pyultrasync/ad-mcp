"""Model-free context ledger for a customer-service task file.

Calls no model, reads no environment, and writes only under the operator's output
directory: the replay's ``record.jsonl``, the ``ledger.json`` built from it and, only when
a chain index is given, ``chain_record.jsonl``. Settings reach the chain arm only as the
object the caller hands in.
Every tool-call count and refusal reason is read from the record's typed events; every
byte figure is the UTF-8 length of compact, key-sorted JSON.
The ``arm_tool_lists`` section measures, with the same compact_bytes, the exact tool list each
comparison arm offers the model (cs_model_client._offered_tools(False) for direct and code;
cs_model_client.chain_arm_tools for the chain arms, in ``chain_arm`` only when a chain index is
given), the stand-in's model calls that carry it per task and their product;
``catalog_projection`` projects each list over CATALOG_SIZE_GRID by PROJECTION_METHOD. No setting
governs either. ``catalog_search`` holds cs_catalog_search.ledger_section: one row per task,
searched over the full customer_service catalog; its refusals are refusal events in the record.
``catalog_size`` pads every arm's offered read list with cs_catalog_padding's invented read-only
distractors, ``offered_catalog_size`` reports the offered read-tool count, and a size below
today's count is refused catalog_size_below_default before anything is written.
``load_on_call_baseline`` gives each task's load-on-call baseline (load_on_call_bytes) beside the
up-front baseline (the direct arm's offered list) and each arm's list bytes minus both, at the
offered catalog and over CATALOG_SIZE_GRID; no setting governs it.
"""

import json
from collections.abc import Callable, Sequence
from enum import Enum
from pathlib import Path
from typing import Any

from ad_mcp import catalog, cs_catalog_padding, cs_model_client, cs_task_replay, record
from ad_mcp.customer_service_tools import SERVER_NAME
from ad_mcp.settings import Settings, load_settings

SENSITIVITY_CALLS = (1, 2, 4, 8)
SENSITIVITY_RESULT_BYTES = (256, 1024, 4096, 16384)
RECORD_NAME = "record.jsonl"
LEDGER_NAME = "ledger.json"
CHAIN_RECORD_NAME = "chain_record.jsonl"
CATALOG_SIZE_GRID = (16, 32, 64, 128, 256, 512, 1024)
PROJECTION_METHOD = "fixed_part_plus_read_tool_part_scaled_linearly"
# The code arm's stand-in is asked write_code once per read task; that request offers the
# read tools, and its code (the reference sequence) completes or is refused, never re-asked.
# The answer request offers no tools.
CODE_ARM_LIST_CALLS = 1
LOAD_ON_CALL_METHOD = "distinct_reference_sequence_tools_offered_list_bytes"
LOAD_ON_CALL_DERIVATION = (
    "Per task: compact_bytes of the offered tool list holding only the distinct tools the "
    "task's reference_sequence calls, each counted once, in sorted key order "
    "(cs_model_client.chain_arm_tools with no chains). The up-front baseline is the direct "
    "arm's offered list of every read tool by the same measure, projected over "
    "CATALOG_SIZE_GRID by PROJECTION_METHOD."
)
LOAD_ON_CALL_LEAVES_OUT = (
    "Left out: the cost of the loading mechanism itself (any discovery or search call, any "
    "meta-tool definition and any extra round trip spent loading a definition), and any "
    "definition a client loads but never calls."
)


class LedgerRefusal(str, Enum):
    OUTPUT_INSIDE_REPOSITORY = "output_inside_repository"
    OUTPUT_EXISTS = "output_exists"
    OUTPUT_UNWRITABLE = "output_unwritable"
    CHAIN_INDEX_INVALID = "chain_index_invalid"
    CATALOG_SIZE_BELOW_DEFAULT = "catalog_size_below_default"


class LedgerError(Exception):
    def __init__(self, reason: LedgerRefusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


def compact_bytes(value: Any) -> int:
    """The UTF-8 byte length of ``value`` as compact, key-sorted JSON."""
    return len(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )


def context_bytes(base: int, call_sizes: Sequence[int]) -> int:
    """Total context bytes over n calls' n+1 turns; turn k holds base plus calls 1..k."""
    running = base
    total = running
    for size in call_sizes:
        running += size
        total += running
    return total


def offered_tools(catalog_size: int | None = None) -> list[dict]:
    """The customer-service read-only tool definitions, sorted by catalog key, padded to
    catalog_size with cs_catalog_padding distractors (None: today's catalog)."""
    return [
        catalog.tool_definition(key)
        for key, entry in sorted(cs_catalog_padding.padded_catalog(catalog_size).items())
        if key.split("/", 1)[0] in (SERVER_NAME, cs_catalog_padding.SERVER_NAME)
        and entry.effect_class == "read_only"
    ]


def sensitivity_table(base: int) -> list[dict]:
    """The fixed calls-by-result-size grid of context bytes over ``base``, calls-major."""
    return [
        {"calls": calls, "result_bytes": size, "context_bytes": context_bytes(base, [size] * calls)}
        for calls in SENSITIVITY_CALLS
        for size in SENSITIVITY_RESULT_BYTES
    ]


def standin_step_calls(replay: cs_task_replay.TaskReplay) -> int:
    """Each step the stand-in asked for on a read task (a refused step counts) plus the
    answer step, which is absent only when refused."""
    return len(replay.step_results) + 1


def arm_list_figure(tools: list[dict], read_part: list[dict]) -> dict:
    """The byte and count figures of one arm's offered tool list and its read-tool part."""
    return {
        "tool_list_bytes": compact_bytes(tools),
        "tool_count": len(tools),
        "read_tool_count": len(read_part),
        "read_tools_bytes": compact_bytes(read_part) if read_part else 0,
    }


def project_list_bytes(figure: dict, catalog_size: int) -> int:
    """The list bytes with the read-tool part scaled to catalog_size tools, integer ceil."""
    if figure["read_tool_count"] == 0:
        return figure["tool_list_bytes"]
    fixed = figure["tool_list_bytes"] - figure["read_tools_bytes"]
    return fixed + -((-figure["read_tools_bytes"] * catalog_size) // figure["read_tool_count"])


def catalog_projection(figures: dict[str, dict]) -> dict:
    """Each arm's projected list bytes over CATALOG_SIZE_GRID, arms in sorted order."""
    return {
        "grid": list(CATALOG_SIZE_GRID),
        "method": PROJECTION_METHOD,
        "arms": {
            arm: [
                {"catalog_size": n, "tool_list_bytes": project_list_bytes(figure, n)}
                for n in CATALOG_SIZE_GRID
            ]
            for arm, figure in sorted(figures.items())
        },
    }


def arm_task_rows(
    replays: list[tuple[dict, cs_task_replay.TaskReplay | None]],
    figures: dict[str, dict],
    calls: Callable[[str, dict, cs_task_replay.TaskReplay], int],
) -> list[dict]:
    """One row per task in file order: each arm's list bytes, list-carrying calls, product."""
    rows = []
    for task, replay in replays:
        if replay is None:
            status = "skipped"
        elif replay.refusal is not None:
            status = "refused"
        else:
            status = "measured"
        arms = {}
        for arm, figure in sorted(figures.items()):
            if replay is None:
                arms[arm] = {"tool_list_bytes": None, "list_calls": None, "list_bytes_total": None}
                continue
            n = calls(arm, task, replay)
            arms[arm] = {
                "tool_list_bytes": figure["tool_list_bytes"],
                "list_calls": n,
                "list_bytes_total": figure["tool_list_bytes"] * n,
            }
        rows.append({"task": task["id"], "status": status, "arms": arms})
    return rows


def load_on_call_bytes(task: dict) -> int:
    """compact_bytes of the offered entries of the distinct tools task's reference_sequence
    calls, each once, in sorted key order."""
    return compact_bytes(
        cs_model_client.chain_arm_tools({step["tool"] for step in task["reference_sequence"]}, {})
    )


def _against(list_bytes: int, up_front: int, loc: int | None) -> dict:
    """One arm's list bytes minus both baselines; every figure None without loc."""
    if loc is None:
        return {
            "tool_list_bytes": None,
            "minus_up_front_bytes": None,
            "minus_load_on_call_bytes": None,
        }
    return {
        "tool_list_bytes": list_bytes,
        "minus_up_front_bytes": list_bytes - up_front,
        "minus_load_on_call_bytes": list_bytes - loc,
    }


def baseline_rows(
    replays: list[tuple[dict, cs_task_replay.TaskReplay | None]],
    figures: dict[str, dict],
    up_front: dict,
) -> list[dict]:
    """One row per task in file order; every figure None for a skipped task."""
    rows = []
    for task, replay in replays:
        if replay is None:
            status = "skipped"
        elif replay.refusal is not None:
            status = "refused"
        else:
            status = "measured"
        loc = None if replay is None else load_on_call_bytes(task)
        up = up_front["tool_list_bytes"]
        by_size = []
        for n in CATALOG_SIZE_GRID:
            up_n = project_list_bytes(up_front, n)
            arms_n = {
                arm: _against(project_list_bytes(figure, n), up_n, loc)
                for arm, figure in sorted(figures.items())
            }
            by_size.append(
                {
                    "catalog_size": n,
                    "load_on_call_bytes": loc,
                    "up_front_bytes": None if loc is None else up_n,
                    "arms": arms_n,
                }
            )
        arms = {
            arm: _against(figure["tool_list_bytes"], up, loc)
            for arm, figure in sorted(figures.items())
        }
        rows.append(
            {
                "task": task["id"],
                "status": status,
                "load_on_call_bytes": loc,
                "up_front_bytes": None if loc is None else up,
                "arms": arms,
                "by_catalog_size": by_size,
            }
        )
    return rows


def load_on_call_section(
    replays: list[tuple[dict, cs_task_replay.TaskReplay | None]],
    figures: dict[str, dict],
    up_front: dict,
) -> dict:
    """The ledger's load_on_call_baseline section."""
    return {
        "method": LOAD_ON_CALL_METHOD,
        "derivation": LOAD_ON_CALL_DERIVATION,
        "leaves_out": LOAD_ON_CALL_LEAVES_OUT,
        "tasks": baseline_rows(replays, figures, up_front),
    }


def _task_entry(
    task: dict, events: list[dict], replay: cs_task_replay.TaskReplay, tools_bytes: int
) -> dict:
    task_id = task["id"]
    tool_calls = sum(1 for e in events if e["kind"] == "tool_call" and e["task_id"] == task_id)
    entry = {
        "task": task_id,
        "group": task["group"],
        "kind": task["kind"],
        "tool_calls": tool_calls,
    }
    if replay.refusal is not None:
        refusal = next(e for e in events if e["kind"] == "refusal" and e["task_id"] == task_id)
        entry.update(status="refused", refusal=refusal["error_type"], context_bytes=None)
        return entry
    sizes = [
        compact_bytes({"tool": step["tool"], "arguments": step["arguments"], "result": result})
        for step, result in zip(task["reference_sequence"], replay.step_results)
    ]
    base = tools_bytes + compact_bytes(task["simulated_user"])
    entry.update(status="measured", refusal=None, context_bytes=context_bytes(base, sizes))
    return entry


def check_output_dir(out_dir: Path, names: tuple[str, ...]) -> Path:
    """Resolve out_dir; refuse it inside the repository or already holding any of names."""
    try:
        resolved = out_dir.resolve()
    except (OSError, RuntimeError):
        raise LedgerError(LedgerRefusal.OUTPUT_UNWRITABLE) from None
    if cs_task_replay.inside_repository(resolved):
        raise LedgerError(LedgerRefusal.OUTPUT_INSIDE_REPOSITORY)
    if any((resolved / name).exists() for name in names):
        raise LedgerError(LedgerRefusal.OUTPUT_EXISTS)
    return resolved


def write_ledger(
    task_path: Path | None,
    out_dir: Path,
    *,
    chains: Path | None = None,
    settings: Settings | None = None,
    catalog_size: int | None = None,
) -> Path:
    """Replay the task file's read tasks into ``out_dir`` and write its ledger there.

    With ``chains`` (a chain-set index), the ledger also holds a ``chain_arm`` section:
    each read task's chain looked up by its intent label and run only when ``settings``
    (default: every setting off) has the chain arm's three settings on.
    The ledger also holds ``arm_tool_lists`` and ``catalog_projection`` (and, with ``chains``,
    the same two under ``chain_arm``), computed with no setting.
    ``catalog_size`` (None: today's catalog) pads every arm's offered read list with
    cs_catalog_padding distractors; ``offered_catalog_size`` reports the offered read-tool
    count; below today's count is refused catalog_size_below_default before anything is
    written."""
    try:
        padded = cs_catalog_padding.padded_catalog(catalog_size)
    except ValueError:
        raise LedgerError(LedgerRefusal.CATALOG_SIZE_BELOW_DEFAULT) from None
    names = (RECORD_NAME, LEDGER_NAME)
    if chains is not None:
        names = (RECORD_NAME, LEDGER_NAME, CHAIN_RECORD_NAME)
    resolved = check_output_dir(out_dir, names)
    doc = cs_task_replay.load_task_file(task_path)
    if chains is not None:
        # Imported here to avoid an import cycle: cs_chain_arm imports this module.
        from ad_mcp import cs_chain_arm

        index = cs_chain_arm.load_chain_index(chains)
    try:
        resolved.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise LedgerError(LedgerRefusal.OUTPUT_UNWRITABLE) from None
    record_path = resolved / RECORD_NAME
    tools_bytes = compact_bytes(offered_tools(catalog_size))
    replays: list[tuple[dict, cs_task_replay.TaskReplay | None]] = []
    for task in doc["tasks"]:
        if task["kind"] == "write":
            replays.append((task, None))
        else:
            replays.append((task, cs_task_replay.replay_task(task, record_path, bound=True)))
    events = record.read(record_path)
    # Imported here: cs_compare imports this module at load time.
    from ad_mcp import cs_compare

    read_list = cs_model_client.chain_arm_tools(cs_compare._read_tools(padded), {})
    direct_arm, code_arm = cs_compare.CompareArm.DIRECT.value, cs_compare.CompareArm.CODE.value
    figures = {
        direct_arm: arm_list_figure(read_list, read_list),
        code_arm: arm_list_figure(read_list, read_list),
    }

    def direct_calls(arm: str, task: dict, replay: cs_task_replay.TaskReplay) -> int:
        return CODE_ARM_LIST_CALLS if arm == code_arm else standin_step_calls(replay)

    entries = []
    for task, replay in replays:
        if replay is None:
            entries.append(
                {
                    "task": task["id"],
                    "group": task["group"],
                    "kind": task["kind"],
                    "status": "skipped",
                    "tool_calls": None,
                    "context_bytes": None,
                    "refusal": None,
                }
            )
        else:
            entries.append(_task_entry(task, events, replay, tools_bytes))
    measured = [entry for entry in entries if entry["status"] == "measured"]
    ledger = {
        "offered_tools_bytes": tools_bytes,
        "tasks": entries,
        "totals": {
            "measured_tasks": len(measured),
            "tool_calls": sum(entry["tool_calls"] for entry in measured),
            "context_bytes": sum(entry["context_bytes"] for entry in measured),
        },
        "sensitivity": sensitivity_table(tools_bytes),
        "arm_tool_lists": {"arms": figures, "tasks": arm_task_rows(replays, figures, direct_calls)},
        "catalog_projection": catalog_projection(figures),
        "offered_catalog_size": len(read_list),
    }
    ledger["load_on_call_baseline"] = load_on_call_section(replays, figures, figures[direct_arm])
    if chains is not None:
        chain_settings = settings if settings is not None else load_settings({})
        results = cs_chain_arm.evaluate_chains(
            doc["tasks"], index, chain_settings, resolved / CHAIN_RECORD_NAME
        )
        by_task = {entry["task"]: entry for entry in entries}
        tasks_by_id = {task["id"]: task for task in doc["tasks"]}
        rows = []
        for result in results:
            row = {
                "task": result.task,
                "intent": result.intent,
                "outcome": result.outcome.value,
                "reason": result.reason,
                "off_settings": list(result.off_settings),
                "chain": None,
                "direct": None,
            }
            if result.outcome is cs_chain_arm.ChainOutcome.MATCHED:
                base = tools_bytes + compact_bytes(tasks_by_id[result.task]["simulated_user"])
                row["chain"] = {
                    "agent_calls": result.agent_calls,
                    "in_chain_tool_calls": result.in_chain_tool_calls,
                    "result_bytes": result.result_bytes,
                    "context_bytes": context_bytes(base, [result.result_bytes]),
                }
                direct = by_task[result.task]
                row["direct"] = {k: direct[k] for k in ("status", "tool_calls", "context_bytes")}
            rows.append(row)
        ledger["chain_arm"] = {
            "tasks": rows,
            "outcome_counts": {
                o.value: sum(1 for r in results if r.outcome is o)
                for o in cs_chain_arm.ChainOutcome
            },
        }
        read_keys = cs_compare._read_tools(padded)
        chain_figures = {
            cs_compare.CompareArm.CHAINS_BESIDE.value: arm_list_figure(
                cs_model_client.chain_arm_tools(read_keys, index),
                cs_model_client.chain_arm_tools(read_keys, {}),
            ),
            cs_compare.CompareArm.CHAINS_ONLY.value: arm_list_figure(
                cs_model_client.chain_arm_tools({}, index), []
            ),
        }
        only = cs_compare.CompareArm.CHAINS_ONLY.value

        def chain_calls(arm: str, task: dict, replay: cs_task_replay.TaskReplay) -> int:
            if arm == only:
                return 1 if task["intent"] in index else 0
            return standin_step_calls(replay)

        ledger["chain_arm"]["tool_lists"] = {
            "arms": chain_figures,
            "tasks": arm_task_rows(replays, chain_figures, chain_calls),
        }
        ledger["chain_arm"]["catalog_projection"] = catalog_projection(chain_figures)
        ledger["chain_arm"]["load_on_call_baseline"] = {
            "tasks": baseline_rows(replays, chain_figures, figures[direct_arm])
        }
    # Imported here: cs_catalog_search imports this module at load time.
    from ad_mcp import cs_catalog_search

    ledger["catalog_search"] = cs_catalog_search.ledger_section(doc["tasks"], record_path)

    ledger_path = resolved / LEDGER_NAME
    ledger_path.write_text(json.dumps(ledger, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return ledger_path
