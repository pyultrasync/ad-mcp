"""Command line entry point for ad-mcp.

With no command, or a required setting missing, this prints one readable
line to stderr and raises ``SystemExit(2)``; it never starts a server and
never waits on stdin.
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NoReturn

from ad_mcp import (
    attended_reuse,
    catalog,
    code_wrap,
    contract,
    cs_task_derivation,
    cs_task_replay,
    kept_approval,
    kept_programs,
    model_client,
    operation_file,
    promotion,
    promotion_events,
    record,
    rerun_operation,
    runner,
    session_reuse,
    settings,
    store,
    tool_pins,
)
from ad_mcp.account_scope import BindingRefusal
from ad_mcp.gateway import (
    _DEFAULT_MAX_CALLS_PER_EXECUTION,
    _DEFAULT_MAX_RESULT_BYTES,
    Gateway,
    capability_for,
)

_EXAMPLE_PATH = (
    Path(__file__).resolve().parents[2]
    / "examples"
    / "operations"
    / "invoices.sum_open_amount_by_customer.json"
)
_EXAMPLE_CUSTOMER_ID = "c-001"
_RUN_TIMEOUT_S = 10.0
# The seed of the invented database write-trial-folder writes, the one docs/SETUP.md uses.
_TRIAL_SEED = 1
# The session and provenance reference an early-failure event carries when the operation
# file holds no usable provenance string.
_UNKNOWN_REF = "unknown"
# The commands that run operation code; each takes --account-binding, and no other does.
_BINDING_COMMANDS = frozenset({"run-example", "run-operation", "run-submitted-code", "demo"})
_ATTENDED_HELP = (
    "run one bare model-written code file once on Monty against configured upstreams declared "
    "allowed for code runs; any command-line start is allowed; it may spend quota at a real "
    "server, bounded by each upstream's call total"
)

_SERVE_STDIO_HELP = (
    "serve tools over MCP stdio: with AD_MCP_EXTERNAL_SERVER_CONFIG unset, the synthetic ledger "
    "tools and the kept-program search and describe tools; with it set, only the configured "
    "upstreams' admitted tools (write tools only while AD_MCP_WRITES_ENABLED is on) and the "
    "kept-program search and describe tools, plus run_kept_program when an upstream is "
    "declared allowed for code runs"
)

# The commands whose caller-given record or store locations are refused when they resolve
# inside the repository (cs_task_replay.inside_repository), mapped to the argparse names
# holding them; a None or empty value is skipped.
_GUARDED_OPTIONS: dict[str, tuple[str, ...]] = {
    "run-example": ("record",),
    "run-operation": ("record",),
    "run-submitted-code": ("record",),
    "run-attended-code": ("record",),
    "run-session-code": ("record",),
    "promote-operation": ("store", "record"),
    "rerun-operation": ("record",),
    "promote-kept-program": ("record",),
    "review-kept-program": ("record",),
    "write-kept-program-summary": ("out",),
    "demo": ("store", "record"),
    "serve-stdio": ("record",),
    "serve-a2a": ("record",),
    "serve-http": ("record",),
}


def main(argv: list[str] | None = None) -> None:
    try:
        settings.load_settings()
    except settings.RetiredSettingError as exc:
        print(f"ad-mcp: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    args = _build_parser().parse_args(argv)
    if args.command is None:
        print("ad-mcp: no command given; try 'ad-mcp run-example --record PATH'", file=sys.stderr)
        raise SystemExit(2)
    _refuse_output_inside_repository(args)
    if args.command in _BINDING_COMMANDS and args.account_binding == "":
        known = args.record or (
            settings.load_settings().record_path if args.command == "run-example" else ""
        )
        if known:
            _record_empty_binding(Path(known))
        print(f"ad-mcp: {args.command}: {BindingRefusal.EMPTY_BINDING.value}", file=sys.stderr)
        raise SystemExit(2)
    if args.command == "list-operations":
        _list_operations(args)
        return
    if args.command == "promote-operation":
        _promote_operation(args)
        return
    if args.command == "rerun-operation":
        _rerun_operation(args)
        return
    if args.command == "serve-stdio":
        _serve_stdio(args)
        return
    if args.command == "demo":
        _demo(args)
        return
    if args.command == "pin-entries":
        if args.upstream is not None:
            _pin_entries_named(args.upstream)
            return
        _pin_entries()
        return
    if args.command == "repin-tools":
        _repin_tools(args)
        return
    if args.command == "list-upstream-tools":
        _list_upstream_tools()
        return
    if args.command == "search-upstream-tools":
        _search_upstream_tools(args.query)
        return
    if args.command == "call-sheet":
        _call_sheet(args.upstream)
        return
    if args.command == "run-operation":
        _run_operation(args)
        return
    if args.command == "impact-report":
        _impact_report(args)
        return
    if args.command == "check-lock":
        _check_lock(args)
        return
    if args.command == "run-session-code":
        _run_session_code(args)
        return
    if args.command == "run-submitted-code":
        _run_submitted_code(args)
        return
    if args.command == "wrap-code":
        _wrap_code(args)
        return
    if args.command == "serve-a2a":
        _serve_a2a(args)
        return
    if args.command == "serve-http":
        _serve_http(args)
        return
    if args.command == "replay-cs-tasks":
        _replay_cs_tasks(args)
        return
    if args.command == "write-invented-database":
        _write_invented_database(args)
        return
    if args.command == "write-trial-folder":
        _write_trial_folder(args)
        return
    if args.command == "serve-invented-database":
        _serve_invented_database(args)
        return
    if args.command == "check-real-upstream-tasks":
        _check_real_upstream_tasks(args)
        return
    if args.command == "check-cs-tasks":
        _check_cs_tasks(args)
        return
    if args.command == "cs-context-ledger":
        _cs_context_ledger(args)
        return
    if args.command == "cs-compare":
        _cs_compare(args)
        return
    if args.command == "cs-compare-verdict":
        _cs_compare_verdict(args)
        return
    if args.command == "check-cs-arm-matrix":
        _check_cs_arm_matrix(args)
        return
    if args.command == "erase-records":
        _erase_records(args)
        return
    if args.command == "erase-capture":
        _erase_capture(args)
        return
    if args.command == "check-cs-search-sizes":
        _check_cs_search_sizes(args)
        return
    if args.command == "reset-code-call-count":
        _reset_code_call_count(args)
        return
    if args.command == "run-attended-code":
        _run_attended_code(args)
        return
    if args.command == "list-kept-programs":
        _list_kept_programs()
        return
    if args.command == "list-duplicate-kept-programs":
        _list_duplicate_kept_programs()
        return
    if args.command == "show-kept-program":
        _show_kept_program(args)
        return
    if args.command == "write-kept-program-page":
        _write_kept_program_page(args)
        return
    if args.command == "write-kept-program-summary":
        _write_kept_program_summary(args)
        return
    if args.command == "propose-kept-program-repair":
        _propose_kept_program_repair(args)
        return
    if args.command == "create-operator-key":
        _create_operator_key()
        return
    if args.command == "sign-kept-program":
        _sign_kept_program(args)
        return
    if args.command == "create-agent-key":
        _create_agent_key()
        return
    if args.command == "sign-kept-program-as-agent":
        _sign_kept_program_as_agent(args)
        return
    if args.command == "promote-kept-program":
        _promote_kept_program(args)
        return
    if args.command == "review-kept-program":
        _review_kept_program(args)
        return
    if args.command in ("run-direct-arm", "run-code-arm", "run-two-arm-trial"):
        _run_task_arm(args)
        return
    if args.command == "model-step":
        _model_step(args)
        return
    record_path =args.record or settings.load_settings().record_path
    if not record_path:
        print("ad-mcp: AD_MCP_RECORD_PATH is not set and --record was not given", file=sys.stderr)
        raise SystemExit(2)
    _run_example(Path(record_path), args.stdio_transport, args.account_binding)


def _guarded_paths(args: argparse.Namespace) -> list[Path]:
    """The locations the command will write: its _GUARDED_OPTIONS values; for run-example
    without --record, AD_MCP_RECORD_PATH; for serve-stdio, the record
    _serve_stdio_record_path resolves; for serve-http, the record _serve_http_record_path
    resolves; for review-kept-program, the record _review_record_path resolves; plus the derived
    server record of demo and of run-example --stdio-transport."""
    given = {name: getattr(args, name) for name in _GUARDED_OPTIONS.get(args.command, ())}
    if args.command == "run-example" and not given["record"]:
        given["record"] = settings.load_settings().record_path
    if args.command == "serve-stdio":
        given["record"] = str(_serve_stdio_record_path(args))
    if args.command == "serve-http":
        given["record"] = str(_serve_http_record_path(args))
    if args.command == "review-kept-program":
        given["record"] = str(_review_record_path(args))
    paths = [Path(value) for value in given.values() if value]
    record_given = given.get("record")
    derives_server = args.command == "demo" or (
        args.command == "run-example" and args.stdio_transport
    )
    if record_given and derives_server:
        paths.append(_server_record_path(Path(record_given)))
    return paths


def _refuse_output_inside_repository(args: argparse.Namespace) -> None:
    """Print one line and exit 2 when any guarded location resolves inside the repository;
    a location that cannot be resolved is left to the command, as before."""
    for path in _guarded_paths(args):
        try:
            inside = cs_task_replay.inside_repository(path)
        except (OSError, RuntimeError):
            continue
        if inside:
            # Imported here so every command that is not refused runs without loading it.
            from ad_mcp.cs_context_ledger import LedgerRefusal

            reason = LedgerRefusal.OUTPUT_INSIDE_REPOSITORY.value
            print(f"ad-mcp: {args.command}: {reason}", file=sys.stderr)
            raise SystemExit(2)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ad-mcp")
    sub = parser.add_subparsers(dest="command")
    ledger = sub.add_parser(
        "cs-context-ledger",
        help="replay a customer-service task file's read tasks through the account-bound "
        "gateway and write each task's tool-call count and context bytes, plus a fixed "
        "sensitivity table, under --out; calls no model",
    )
    ledger.add_argument(
        "--out", required=True, help="output directory outside the repository"
    )
    ledger.add_argument(
        "path",
        nargs="?",
        default=None,
        help="task file outside the repository; default: the development half",
    )
    ledger.add_argument(
        "--chains",
        default=None,
        help="chain-set index file; each read task's chain is looked up only by its intent "
        "label and run on Monty only when AD_MCP_MONTY_EXECUTOR, "
        "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED and AD_MCP_DATA_FLOW_CHECK are all on; "
        "otherwise reported not run",
    )
    ledger.add_argument(
        "--catalog-size",
        type=int,
        default=None,
        help="offered read-catalog size, padded with invented read-only distractors; "
        "default: today's catalog; below today's count is refused",
    )
    compare = sub.add_parser(
        "cs-compare",
        help="run one comparison arm (guarded direct calls by default, or model-written code), "
        "account-bound, over a "
        "customer-service task file with the dry-run stand-in or a model id; "
        "writes report.json and record.jsonl under --out, and failure_trail.json "
        "when a model call fails",
    )
    compare.add_argument("--cap", default=None, help="invocation cap, a whole number > 0; required")
    compare.add_argument(
        "--model",
        default=None,
        help="model choice; required; 'dry-run' or a model id for the local claude command",
    )
    compare.add_argument("--out", required=True, help="output directory outside the repository")
    compare.add_argument(
        "--arm",
        default=None,
        help="comparison arm: 'direct' (default), 'code', 'search-only' (refused as 'code' is), "
        "'chains-only', 'chains-beside' or 'chains-plus-search'; "
        "'code' is refused unless AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED is 1; a chain arm "
        "needs --chains, and reports every task not_run unless "
        "AD_MCP_MONTY_EXECUTOR, AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED and "
        "AD_MCP_DATA_FLOW_CHECK are all 1",
    )
    compare.add_argument(
        "--chains", default=None, help="chain-set index file; read only by a chain arm"
    )
    compare.add_argument(
        "--catalog-size",
        type=int,
        default=None,
        help="offered read-catalog size, padded with invented read-only distractors; "
        "default: today's catalog; below today's count is refused",
    )
    compare.add_argument(
        "--task",
        action="append",
        default=None,
        metavar="ID",
        help="run only this task id; repeatable; default: every task",
    )
    compare.add_argument(
        "path",
        nargs="?",
        default=None,
        help="task file outside the repository; default: the development half",
    )
    verdict = sub.add_parser(
        "cs-compare-verdict",
        help="combine a direct-arm and a code-arm cs-compare report.json into one two-arm "
        "report of task ids, booleans and counts with the verdict; writes only --out, a new "
        "file outside the repository; calls no model",
    )
    verdict.add_argument("direct_report", help="report.json of a cs-compare --arm direct run")
    verdict.add_argument("code_report", help="report.json of a cs-compare --arm code run")
    verdict.add_argument("--cap", default=None, help="combined model-call cap, 1 to 60; required")
    verdict.add_argument("--out", required=True, help="report file to create, outside the repository")
    check = sub.add_parser(
        "check-cs-tasks",
        help="replay the customer-service development half unbound and print each task's "
        "four-part check; calls no model, writes nothing in the repository; an optional "
        "task file defaults to the development half",
    )
    check.add_argument(
        "path",
        nargs="?",
        default=None,
        help="task file outside the repository; default: the development half",
    )
    real_tasks = sub.add_parser(
        "check-real-upstream-tasks",
        help=(
            "validate a real-upstream task file against the configured upstreams declared "
            "allowed for code runs and, with --answers, check each observed answer; prints one "
            "value-free JSON line per task; calls no upstream and no model, writes nothing"
        ),
    )
    real_tasks.add_argument("path", help="real-upstream task file")
    real_tasks.add_argument(
        "--answers",
        default=None,
        help="JSON object of task id to observed answer; default: validate only",
    )
    invented = sub.add_parser(
        "write-invented-database",
        help=(
            "write a seeded invented database (database.sql) and its matching read-only task "
            "file (tasks.json) under --out; the script targets PostgreSQL, the tests check it by "
            "loading it into SQLite, and it has not been loaded into a live PostgreSQL server; "
            "the operator's config must declare an upstream named 'database' allowed for code "
            "runs; connects to nothing and calls no model"
        ),
    )
    invented.add_argument("--seed", type=int, required=True, help="whole number")
    invented.add_argument(
        "--out",
        required=True,
        help="output directory outside the repository, holding neither file yet",
    )
    trial_folder = sub.add_parser(
        "write-trial-folder",
        help=(
            "write a new folder holding the invented database, its task file and a config for "
            "the bundled read-only server, and print the settings to export; pins nothing, "
            "starts no server and calls no model"
        ),
    )
    trial_folder.add_argument("folder", help="new folder outside the repository")
    serve_invented = sub.add_parser(
        "serve-invented-database",
        help="serve a written invented database over MCP stdio with one read-only query tool",
    )
    serve_invented.add_argument(
        "database", help="the database.sql file ad-mcp write-invented-database wrote"
    )
    matrix = sub.add_parser(
        "check-cs-arm-matrix",
        help="run every task of a customer-service task file on every comparison arm with "
        "the dry-run stand-in and fail unless each pair passes or matches its declared "
        "expected outcome; needs AD_MCP_WRITES_ENABLED, AD_MCP_MONTY_EXECUTOR, "
        "AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED and AD_MCP_DATA_FLOW_CHECK on; calls no model",
    )
    matrix.add_argument(
        "path",
        nargs="?",
        default=None,
        help="task file outside the repository; default: the development half",
    )
    sizes = sub.add_parser(
        "check-cs-search-sizes",
        help="run the search-only arm at today's and the larger catalog size with the dry-run "
        "stand-in, print searches and search bytes per size, and fail unless each pair passes "
        "or matches its declared expected outcome; needs the same settings as "
        "check-cs-arm-matrix; calls no model",
    )
    sizes.add_argument(
        "path",
        nargs="?",
        default=None,
        help="task file outside the repository; default: the development half",
    )
    run_example = sub.add_parser("run-example", help="run the worked example operation")
    run_example.add_argument("--record", default=None, help="path to the execution record")
    run_example.add_argument(
        "--stdio-transport",
        action="store_true",
        help="reach the tools through the stdio MCP server, behind the gateway; default off",
    )
    list_ops = sub.add_parser("list-operations", help="list operations visible to a session")
    list_ops.add_argument("--store", required=True, help="path to the operation store")
    list_ops.add_argument("--session", required=True, help="calling session id")
    narrow = list_ops.add_mutually_exclusive_group()
    narrow.add_argument("--name", default=None, help="exact operation name")
    narrow.add_argument("--word", default=None, help="word in name or summary")
    promote = sub.add_parser("promote-operation", help="promote a session-private operation")
    promote.add_argument("--store", required=True, help="path to the operation store")
    promote.add_argument("--record", required=True, help="path to the execution record")
    promote.add_argument("--session", required=True, help="session that owns the operation")
    promote.add_argument("--name", required=True, help="operation name")
    promote.add_argument("--version", required=True, help="operation version")
    promote.add_argument("--owner", required=True, help="accountable owner after promotion")
    promote.add_argument(
        "--approval",
        default=None,
        metavar="PATH",
        help="signed reviewed approval (JSON) raising the tier to promoted_reviewed; needs "
        "--public-key; keep it outside the repository",
    )
    promote.add_argument(
        "--public-key",
        default=None,
        metavar="PATH",
        help="operator's raw 32-byte Ed25519 public key; needs --approval; keep it outside "
        "the repository",
    )
    rerun_cmd = sub.add_parser(
        "rerun-operation",
        help="rerun one promoted_reviewed stored operation on the invented tools; no model call",
    )
    rerun_cmd.add_argument("--store", required=True, help="path to the operation store")
    rerun_cmd.add_argument("--record", required=True, help="path to the execution record")
    rerun_cmd.add_argument("--name", required=True, help="operation name")
    rerun_cmd.add_argument("--version", required=True, help="operation version")
    rerun_cmd.add_argument(
        "--arg", action="append", default=[], metavar="NAME=JSON", help="one input; repeatable"
    )
    serve = sub.add_parser(
        "serve-stdio", help=_SERVE_STDIO_HELP, description=_SERVE_STDIO_HELP
    )
    serve.add_argument(
        "--record",
        default=None,
        help="path to the execution record; default AD_MCP_RECORD_PATH, then "
        "$HOME/ad-mcp-records/serve-stdio/record.jsonl",
    )
    serve.add_argument(
        "--allow",
        action="append",
        default=None,
        help="synthetic server/tool to allow; repeatable; default: every synthetic tool; not "
        "used when AD_MCP_EXTERNAL_SERVER_CONFIG is set",
    )
    serve.add_argument(
        "--lifetime-s",
        type=float,
        default=None,
        help="capability lifetime in seconds; default 3600",
    )
    demo_cmd = sub.add_parser(
        "demo", help="store one operation, run it twice over stdio on Monty, show one refusal"
    )
    demo_cmd.add_argument("--store", required=True, help="path to the operation store")
    demo_cmd.add_argument("--record", required=True, help="path to the execution record")
    pin_cmd = sub.add_parser(
        "pin-entries",
        help="print the dependency entries to pin for the configured external server's tools",
    )
    pin_cmd.add_argument(
        "upstream",
        nargs="?",
        default=None,
        help="a configured upstream's name: print entries for every tool it lists instead",
    )
    repin = sub.add_parser(
        "repin-tools",
        help=(
            "list the external upstream and overwrite only its entries in the "
            "AD_MCP_TOOL_PIN_PATH pin file, accepting its current tools"
        ),
    )
    repin.add_argument(
        "upstream",
        nargs="?",
        default=None,
        help="a configured upstream's name: accept its whole current listing instead",
    )
    sub.add_parser(
        "list-upstream-tools",
        help=(
            "list every configured upstream's tools with read-only class, admission and pin "
            "digests; writes nothing"
        ),
    )
    search_cmd = sub.add_parser(
        "search-upstream-tools",
        help=(
            "word search over the configured upstreams' tools the served list would admit; "
            "prints one JSON document; writes nothing"
        ),
    )
    search_cmd.add_argument(
        "query", help="words matched case-insensitively against tool name and description"
    )
    call_sheet_cmd = sub.add_parser(
        "call-sheet",
        help="print one JSON call sheet for a configured upstream's tools; writes nothing",
    )
    call_sheet_cmd.add_argument("upstream", help="a configured upstream's name")
    run_op = sub.add_parser(
        "run-operation",
        help="run one operation file on Monty against the configured external server",
    )
    run_op.add_argument("path", help="operation file, outside the repository")
    run_op.add_argument("--record", required=True, help="path to the execution record")
    run_op.add_argument(
        "--arg", action="append", default=[], metavar="NAME=JSON", help="one input; repeatable"
    )
    impact = sub.add_parser(
        "impact-report",
        help=(
            "report which stored and file operations pin each observed external tool, "
            "whether each pin still matches, and which kept programs a changed tool stops; "
            "reads only"
        ),
    )
    impact.add_argument("--store", required=True, help="path to the operation store")
    impact.add_argument(
        "--tool-record",
        default=None,
        help="tool-listing record; default AD_MCP_TOOL_LISTING_RECORD_PATH",
    )
    impact.add_argument("paths", nargs="*", help="operation files, outside the repository")
    check_lock = sub.add_parser(
        "check-lock",
        help="check a registered-values lock file and print its content hash; reads only",
    )
    check_lock.add_argument("path", help="lock file")
    wrap_code = sub.add_parser(
        "wrap-code",
        help=(
            "wrap a bare code file as a model-written operation over the synthetic tools "
            "and print it; runs nothing and writes nothing"
        ),
    )
    wrap_code.add_argument("path", help="bare code file")
    run_sub = sub.add_parser(
        "run-submitted-code",
        help=(
            "run one submitted operation file once on Monty against the synthetic tools, "
            "always as model-written"
        ),
    )
    run_sub.add_argument("path", help="submitted operation file, outside the repository")
    run_sub.add_argument("--record", required=True, help="path to the execution record")
    run_sub.add_argument(
        "--arg",
        action="append",
        default=[],
        metavar="NAME=JSON",
        help="one input; repeatable",
    )
    session = sub.add_parser(
        "run-session-code",
        help=(
            "run two or more stated needs, each with its submitted operation file, once each "
            "on Monty against the synthetic tools, as one session with a freshly minted id"
        ),
    )
    session.add_argument(
        "--need",
        action="append",
        nargs=2,
        default=[],
        metavar=("NEED", "PATH"),
        help="one stated need and its submitted operation file; repeatable, at least two",
    )
    session.add_argument("--record", required=True, help="path to the execution record")
    attended = sub.add_parser(
        "run-attended-code", help=_ATTENDED_HELP, description=_ATTENDED_HELP
    )
    attended.add_argument("path", nargs="?", default=None, help="bare code file")
    attended.add_argument(
        "--need",
        action="append",
        nargs=2,
        default=[],
        metavar=("NEED", "PATH"),
        help=(
            "one stated need and its bare code file; repeatable, in place of "
            "PATH; --arg is accepted with exactly one need; "
            "needs run in order under one fresh session id; a need whose exact text "
            "matches an earlier clean need reruns that need's code while its pins and identity "
            "are unchanged, "
            "and the run stops at the first need that fails"
        ),
    )
    attended.add_argument(
        "--kept",
        nargs=2,
        default=None,
        metavar=("NAME", "VERSION"),
        help=(
            "rerun one kept model-written program by name and version in place of PATH; "
            "no model call and no approval; every code-run check still applies"
        ),
    )
    attended.add_argument("--record", required=True, help="path to the execution record")
    attended.add_argument(
        "--arg",
        action="append",
        default=[],
        metavar="NAME=JSON",
        help="one input; repeatable",
    )
    sub.add_parser(
        "list-kept-programs",
        help="list the kept model-written programs, one JSON line each; reads only",
    )
    sub.add_parser(
        "list-duplicate-kept-programs",
        help=(
            "list groups of kept programs with the same stated need and the same called tools, "
            "which are likely duplicates; reads only"
        ),
    )
    show_kept = sub.add_parser(
        "show-kept-program",
        help=(
            "show one kept model-written program: its code, each tool's kept and current pin and "
            "its run count over the record files read; lists the named upstreams' tools; reads only"
        ),
    )
    show_kept.add_argument("name", help="kept program name")
    show_kept.add_argument("version", help="kept program version")
    show_kept.add_argument(
        "--record",
        action="append",
        default=[],
        metavar="PATH",
        help="also count runs in this execution record; repeatable; read, never written",
    )
    write_page = sub.add_parser(
        "write-kept-program-page",
        help=(
            "write one self-contained static HTML review page for one kept program (need, code, "
            "each tool's stored and current fingerprint, approval state, code hash); lists the "
            "named upstreams' tools; approves nothing"
        ),
    )
    write_page.add_argument("name", help="kept program name")
    write_page.add_argument("version", help="kept program version")
    write_page.add_argument(
        "--out",
        required=True,
        metavar="PATH",
        help="new HTML file to write, outside the repository; never overwritten",
    )
    write_summary = sub.add_parser(
        "write-kept-program-summary",
        help=(
            "write one owner-only JSON summary of the kept programs, their review state and the "
            "counts of one execution record; opens no upstream and changes nothing it reads"
        ),
    )
    write_summary.add_argument(
        "--record", required=True, metavar="PATH", help="execution record to count; only read"
    )
    write_summary.add_argument(
        "--out",
        required=True,
        metavar="PATH",
        help="JSON file to write, outside the repository; an existing file is replaced",
    )
    propose_repair = sub.add_parser(
        "propose-kept-program-repair",
        help=(
            "ask a model once for a repair of one kept program stopped by a tool change and write "
            "proposal.py and summary.txt under --out; lists the upstreams' tools, calls no tool, "
            "runs, approves and registers nothing; a real model may spend quota"
        ),
    )
    propose_repair.add_argument("name", help="kept program name")
    propose_repair.add_argument("version", help="kept program version")
    propose_repair.add_argument(
        "--model", required=True, help="a model id, or dry-run for the stub that calls nothing"
    )
    propose_repair.add_argument(
        "--out", required=True, help="new output directory outside the repository"
    )
    model_step = sub.add_parser(
        "model-step",
        help="ask a model for one step, or for code, over a JSON list of MCP tools; calls no "
        "tool, runs no code and writes no record; a real model may spend quota",
    )
    model_step.add_argument(
        "--model", required=True, help="a model id, or dry-run for the stub that calls nothing"
    )
    model_step.add_argument(
        "--tools", required=True, help="a JSON file holding a list of MCP tool objects"
    )
    model_step.add_argument("--request", required=True, help="the user request, as plain text")
    model_step.add_argument(
        "--code-instructions",
        default=None,
        help="ask for code that follows these instructions instead of the next step",
    )
    direct_arm_cmd = sub.add_parser(
        "run-direct-arm",
        help=(
            "run the direct tool call arm of a real-upstream task file with a model over the "
            "configured upstreams' read-only tools; writes answers.json, report.json and "
            "record.jsonl under --out; a real model spends quota, bounded by --cap"
        ),
    )
    direct_arm_cmd.add_argument("path", help="task file (JSON); keep it outside the repository")
    direct_arm_cmd.add_argument(
        "--cap",
        default=None,
        help="total model calls for the whole run, a whole number > 0; required, no default",
    )
    direct_arm_cmd.add_argument(
        "--model", required=True, help="a model id, or dry-run for the stub that calls nothing"
    )
    direct_arm_cmd.add_argument(
        "--out", required=True, help="new output directory outside the repository"
    )
    code_arm_cmd = sub.add_parser(
        "run-code-arm",
        help=(
            "run the Code Mode arm of a real-upstream task file: ask a model for a program per "
            "task and run it on Monty under every rule 11 check; writes answers.json, "
            "report.json, programs.json, programs/ and record.jsonl under --out; a real model "
            "spends quota, bounded by --cap"
        ),
    )
    code_arm_cmd.add_argument("path", help="task file (JSON); keep it outside the repository")
    code_arm_cmd.add_argument(
        "--cap",
        default=None,
        help="total model calls for the whole run, retries included, a whole number > 0; "
        "required, no default",
    )
    code_arm_cmd.add_argument(
        "--model", required=True, help="a model id, or dry-run for the stub that calls nothing"
    )
    code_arm_cmd.add_argument(
        "--out", required=True, help="new output directory outside the repository"
    )
    code_arm_cmd.add_argument(
        "--non-production",
        action="store_true",
        help="state that this is the non-production test setup of rule 11; required, not verified",
    )
    trial_cmd = sub.add_parser(
        "run-two-arm-trial",
        help=(
            "run the direct arm and the Code Mode arm of a real-upstream task file, task by task "
            "under one model call cap, and print each result and the verdict; writes report.json, "
            "direct/ and code_mode/ under --out; a real model spends quota, bounded by --cap"
        ),
    )
    trial_cmd.add_argument("path", help="task file (JSON); keep it outside the repository")
    trial_cmd.add_argument(
        "--cap",
        default=None,
        help="total model calls of both arms together, retries included, 1 to 200; required, no "
        "default. It bounds this run only: the approved 200 calls cover the whole trial, so "
        "subtract the calls of earlier runs yourself",
    )
    trial_cmd.add_argument(
        "--model", required=True, help="a model id, or dry-run for the stub that calls nothing"
    )
    trial_cmd.add_argument(
        "--out", required=True, help="new output directory outside the repository"
    )
    trial_cmd.add_argument(
        "--non-production",
        action="store_true",
        help="state that this is the non-production test setup of rule 11; required, not verified",
    )
    sub.add_parser(
        "create-operator-key",
        help=(
            "create the operator key pair once, asking for a passphrase twice at an interactive "
            "terminal; never overwrites a key"
        ),
    )
    sign_kept = sub.add_parser(
        "sign-kept-program",
        help=(
            "show one kept model-written program, then ask for the operator key passphrase at an "
            "interactive terminal and write an approval of its exact code; promotes nothing"
        ),
    )
    sign_kept.add_argument("name", help="kept program name")
    sign_kept.add_argument("version", help="kept program version")
    sign_kept.add_argument(
        "--approval",
        required=True,
        metavar="PATH",
        help="new file to write the signed approval to, outside the repository; never overwritten",
    )
    sub.add_parser(
        "create-agent-key",
        help=(
            "create the agent key pair once, its private half unencrypted; trusts nothing until "
            "the operator installs the public half; never overwrites a key"
        ),
    )
    sign_agent = sub.add_parser(
        "sign-kept-program-as-agent",
        help=(
            "write an approval of one kept model-written program's exact code signed with the "
            "trusted agent key, with no prompt; promotes nothing"
        ),
    )
    sign_agent.add_argument("name", help="kept program name")
    sign_agent.add_argument("version", help="kept program version")
    sign_agent.add_argument(
        "--approval",
        required=True,
        metavar="PATH",
        help="new file to write the signed approval to, outside the repository; never overwritten",
    )
    promote_kept = sub.add_parser(
        "promote-kept-program",
        help=(
            "raise one kept model-written program to promoted_reviewed with a signed "
            "approval naming its code hash; it stays marked model-written and every code-run "
            "check still applies on rerun"
        ),
    )
    promote_kept.add_argument("name", help="kept program name")
    promote_kept.add_argument("version", help="kept program version")
    promote_kept.add_argument(
        "--approval",
        required=True,
        metavar="PATH",
        help="signed reviewed approval (JSON); keep it outside the repository",
    )
    promote_kept.add_argument("--record", required=True, help="path to the execution record")
    review_kept = sub.add_parser(
        "review-kept-program",
        help=(
            "at an interactive terminal, show one kept program, require every tool it uses to "
            "be confirmed unchanged, ask for the last 6 characters of its code hash and then "
            "the operator key passphrase, then sign and promote it"
        ),
    )
    review_kept.add_argument(
        "part", help="a part of the kept program's name that matches exactly one program"
    )
    review_kept.add_argument(
        "--record",
        default=None,
        metavar="PATH",
        help=(
            "execution record for the promotion event; "
            "default $HOME/ad-mcp-records/promotions.jsonl"
        ),
    )
    reset_count = sub.add_parser(
        "reset-code-call-count",
        help=(
            "append one reset event for a named upstream, or for every upstream with --all, "
            "to the fixed model-written code-call ledger; starts no run and calls no tool"
        ),
    )
    reset_count.add_argument("upstream", nargs="?", default=None, help="configured upstream name")
    reset_count.add_argument("--all", action="store_true", help="reset every upstream")
    serve_a2a = sub.add_parser(
        "serve-a2a",
        help=(
            "serve the local A2A JSON-RPC face; off unless AD_MCP_A2A_FACE=1; "
            "SendMessage and GetTask are refused unless --record is given"
        ),
    )
    serve_a2a.add_argument(
        "--host", default="127.0.0.1", help="bind address; only 127.0.0.1 is accepted"
    )
    serve_a2a.add_argument(
        "--port", type=int, default=0, help="bind port; default 0 picks a free port"
    )
    serve_a2a.add_argument(
        "--record", default=None, help="execution record path; with it, SendMessage runs one "
        "submitted operation and GetTask reads its task"
    )
    serve_http = sub.add_parser(
        "serve-http",
        help=(
            "serve the configured upstreams' admitted tools, the kept-program search and "
            "describe tools and, when an upstream is declared allowed for code runs, "
            "run_kept_program (reviewed programs only) over MCP Streamable HTTP on 127.0.0.1 only"
        ),
    )
    serve_http.add_argument(
        "--host", default="127.0.0.1", help="bind address; only 127.0.0.1 is accepted"
    )
    serve_http.add_argument(
        "--port", type=int, default=0, help="bind port; default 0 picks a free port"
    )
    serve_http.add_argument(
        "--record",
        default=None,
        help=(
            "execution record path; default AD_MCP_RECORD_PATH, then "
            "$HOME/ad-mcp-records/serve-http/record.jsonl"
        ),
    )
    replay = sub.add_parser(
        "replay-cs-tasks",
        help=(
            "replay a customer-service task file's reference sequences through the gateway, "
            "unbound, recompute each fact, compare it exactly with the stated value and print "
            "each task's position and outcome code; exit 1 unless all consistent; no record"
        ),
    )
    replay.add_argument(
        "path",
        nargs="?",
        default=None,
        help="task file outside the repository; default: the development half",
    )
    erase = sub.add_parser(
        "erase-records",
        help=(
            "erase named execution record files outside the repository as whole files; "
            "without --confirm only reports what it would erase"
        ),
    )
    erase.add_argument("paths", nargs="*", help="execution record files, outside the repository")
    erase.add_argument(
        "--past-retention",
        action="store_true",
        help="name no paths; select whole record files under $HOME/ad-mcp-records whose newest "
        "event is older than AD_MCP_RECORD_RETENTION_DAYS whole days; unset selects nothing",
    )
    erase.add_argument(
        "--confirm", action="store_true", help="erase the files; without it nothing changes"
    )
    erase_capture = sub.add_parser(
        "erase-capture",
        help=(
            "erase the upstream call capture file (AD_MCP_CAPTURE_FILE) outside the "
            "repository as a whole file; without --confirm only reports what it would erase"
        ),
    )
    erase_capture.add_argument("path", help="the capture file, outside the repository")
    erase_capture.add_argument(
        "--confirm", action="store_true", help="erase the file; without it nothing changes"
    )
    for name in sorted(_BINDING_COMMANDS):
        sub.choices[name].add_argument(
            "--account-binding",
            default=None,
            help="the one account this run is bound to; default unbound; "
            "never read from the environment",
        )
    return parser


def _list_operations(args: argparse.Namespace) -> None:
    import os

    from ad_mcp import external_config, lookup_drift

    # With no upstream config set, nothing is listed, as in _promote_operation.
    configured = os.environ.get(external_config.CONFIG_ENV, "").strip() != ""
    try:
        found = lookup_drift.lookup(
            Path(args.store),
            args.session,
            name=args.name,
            word=args.word,
            upstreams=_lookup_upstreams() if configured else None,
        )
    except store.InvalidSearchFilter as exc:
        print(f"ad-mcp: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except promotion.PromotionRefused as exc:
        print(f"ad-mcp: list-operations: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if found.unreachable:
        first = found.unreachable[0]
        print(f"ad-mcp: list-operations: {first.reason.value}: {first.kind}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(found.entries))
    for problem in found.problems:
        print(
            f"ad-mcp: list-operations: bad store file: {problem.file}: {problem.reason.value}",
            file=sys.stderr,
        )
    for item in found.excluded:
        print(
            f"ad-mcp: list-operations: excluded: {item.name}@{item.version}: "
            f"{item.reason.value}: {item.tool}",
            file=sys.stderr,
        )


def _promote_operation(args: argparse.Namespace) -> None:
    import os

    from ad_mcp import external_config

    # With no upstream config set, promotion is exactly as before: nothing is listed.
    configured = os.environ.get(external_config.CONFIG_ENV, "").strip() != ""
    if (args.approval is None) != (args.public_key is None):
        print(
            "ad-mcp: promote-operation: --approval and --public-key must be given together",
            file=sys.stderr,
        )
        raise SystemExit(2)
    approval: object = None
    public_key = b""
    if args.approval is not None:
        try:
            raw_approval = Path(args.approval).read_bytes()
            public_key = Path(args.public_key).read_bytes()
        except OSError as exc:
            print(
                f"ad-mcp: promote-operation: cannot read approval or public key: {exc}",
                file=sys.stderr,
            )
            raise SystemExit(1) from exc
        try:
            approval = json.loads(raw_approval)
        except ValueError:
            # Not JSON: passed on as bytes, a non-mapping that reviewed_approval.verify refuses
            # as malformed_approval.
            approval = raw_approval
    try:
        event = promotion.promote(
            Path(args.store),
            Path(args.record),
            args.name,
            args.version,
            session_id=args.session,
            owner=args.owner,
            catalog=catalog.build_catalog(),
            upstreams=_promotion_upstreams if configured else None,
            approval=approval,
            public_key=public_key,
        )
    except (promotion.PromotionRefused, store.BadStoreFiles) as exc:
        print(f"ad-mcp: promotion refused: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(event, sort_keys=True))


def _rerun_operation(args: argparse.Namespace) -> None:
    """Rerun one promoted_reviewed stored operation by name@version; exit 1 with the typed
    reason when a gate refuses, exit 2 when it cannot be loaded or is contract-invalid."""
    try:
        op_args = operation_file.parse_arguments(args.arg)
    except operation_file.OperationFileError as exc:
        print(f"ad-mcp: rerun-operation: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    current = settings.load_settings()
    try:
        outcome = rerun_operation.rerun(
            Path(args.store),
            Path(args.record),
            args.name,
            args.version,
            op_args,
            use_container_executor=current.container_executor,
            use_monty_executor=current.monty_executor,
            return_size_limit_bytes=(
                DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES
                if current.return_size_limit_bytes is None
                else current.return_size_limit_bytes
            ),
            data_flow_check=current.data_flow_check,
            upstreams=lambda operation: _needed_upstreams(operation, False),
            tool_pin_location=current.tool_pin_path,
        )
    except (store.OperationNotFound, store.InvalidOperationKey) as exc:
        print(f"ad-mcp: rerun-operation: not_found: {args.name}@{args.version}", file=sys.stderr)
        raise SystemExit(2) from exc
    except store.BadStoreFiles as exc:
        print(f"ad-mcp: rerun-operation: bad store file: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except contract.ContractError as exc:
        print(f"ad-mcp: rerun-operation: contract_invalid: {exc.code}", file=sys.stderr)
        raise SystemExit(2) from exc
    if isinstance(outcome, rerun_operation.RerunRefused):
        print(f"ad-mcp: rerun-operation: refused: {outcome.reason.value}", file=sys.stderr)
        raise SystemExit(1)
    if not outcome.result.ok:
        print(f"ad-mcp: rerun-operation failed: {outcome.result.error_type}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(outcome.result.value))


def _promotion_upstreams(operation: dict) -> promotion.UpstreamListing:
    """The configured upstreams the operation names, each opened in first-reference order,
    listed once and closed; nothing is called and no pin is written. An upstream the config
    does not name raises ConfigError as _needed_upstreams does."""
    from ad_mcp import http_transport, list_upstream_tools

    specs = _needed_upstreams(operation, False)
    listed: dict[str, dict[str, Any]] = {}
    for name, spec in specs.items():
        try:
            with list_upstream_tools.open_spec(spec) as session:
                listed[name] = {tool.name: tool for tool in session.list_tools()}
        except http_transport.HttpTransportError as exc:
            raise promotion.PromotionRefused("transport_failed", exc.kind) from exc
    return promotion.UpstreamListing(
        listed=listed,
        recorded_pins=tool_pins.recorded_pins(settings.load_settings().tool_pin_path, specs),
        read_only_overrides={name: spec.read_only_overrides for name, spec in specs.items()},
    )


def _lookup_upstreams() -> Callable[[dict], promotion.UpstreamListing]:
    """The upstreams callable for one lookup: as _promotion_upstreams, but each configured
    upstream is opened and listed at most once per lookup, only when a visible operation names
    it; one whose listing fails with a transport error raises lookup_drift.UpstreamUnreachable
    for that and every later operation naming it, and is not opened again."""
    from ad_mcp import http_transport, list_upstream_tools, lookup_drift

    listed: dict[str, dict[str, Any]] = {}
    failed: dict[str, Any] = {}

    def upstreams(operation: dict) -> promotion.UpstreamListing:
        specs = _needed_upstreams(operation, False)
        for name, spec in specs.items():
            if name in failed:
                raise lookup_drift.UpstreamUnreachable(failed[name])
            if name in listed:
                continue
            try:
                with list_upstream_tools.open_spec(spec) as session:
                    listed[name] = {tool.name: tool for tool in session.list_tools()}
            except http_transport.HttpTransportError as exc:
                from ad_mcp import upstream_word_search as uws

                failed[name] = uws.UpstreamFailure(
                    name, uws.UpstreamFailureReason.TRANSPORT_FAILED, exc.kind
                )
                raise lookup_drift.UpstreamUnreachable(failed[name]) from exc
        return promotion.UpstreamListing(
            listed={name: listed[name] for name in specs},
            recorded_pins=tool_pins.recorded_pins(settings.load_settings().tool_pin_path, specs),
            read_only_overrides={name: spec.read_only_overrides for name, spec in specs.items()},
        )

    return upstreams


# The serve-stdio record when neither --record nor AD_MCP_RECORD_PATH is given: under the
# records folder docs/SETUP.md names, with the home folder read at call time.
_SERVE_STDIO_DEFAULT_RECORD = ("ad-mcp-records", "serve-stdio", "record.jsonl")


def _serve_stdio_record_path(args: argparse.Namespace) -> Path:
    """The serve-stdio record: --record, then AD_MCP_RECORD_PATH, then
    $HOME/ad-mcp-records/serve-stdio/record.jsonl, with the home folder read at call time."""
    chosen = args.record or settings.load_settings().record_path
    if chosen:
        return Path(chosen)
    return Path.home().joinpath(*_SERVE_STDIO_DEFAULT_RECORD)


def _serve_stdio(args: argparse.Namespace) -> None:
    # Imported here so every other command runs without loading the MCP SDK.
    from contextlib import ExitStack

    from ad_mcp import external_config, mcp_server

    allowed = tuple(args.allow) if args.allow else mcp_server.DEFAULT_ALLOWED_TOOLS
    lifetime_s = args.lifetime_s if args.lifetime_s is not None else mcp_server.DEFAULT_LIFETIME_S
    # The whole config is checked before any upstream is opened.
    try:
        specs = external_config.load_upstreams()
    except external_config.ConfigError as exc:
        print(f"ad-mcp: serve-stdio: invalid_config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    with ExitStack() as stack:
        served: tuple = ()
        if not isinstance(specs, external_config.NotConfigured):
            # Imported only once a config is loaded.
            from ad_mcp import upstream_startup

            # With a config, only the connected upstreams' admitted tools are served.
            served = (specs, upstream_startup.open_all(specs, stack))
        try:
            mcp_server.serve(_serve_stdio_record_path(args), allowed, lifetime_s, *served)
        except mcp_server.ServeConfigError as exc:
            print(f"ad-mcp: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc


def _serve_a2a(args: argparse.Namespace) -> None:
    """Start the local A2A face; exit 2 while AD_MCP_A2A_FACE is off or the host is not loopback.

    With --record, SendMessage runs one submitted operation against that execution record and
    GetTask reads its task; without it, both are refused as before.
    """
    # Imported here so every other command runs without loading the A2A face.
    from ad_mcp import a2a_face, a2a_tasks

    loaded = settings.load_settings()
    tasks = (
        None
        if args.record is None
        else a2a_tasks.TaskService(
            run=functools.partial(
                run_submitted_operation,
                return_size_limit_bytes=loaded.return_size_limit_bytes,
            ),
            record_path=Path(args.record),
            monty_runs_generated_unreviewed=loaded.monty_runs_generated_unreviewed,
        )
    )
    try:
        a2a_face.serve(args.host, args.port, enabled=loaded.a2a_face, tasks=tasks)
    except a2a_face.A2AFaceRefused as exc:
        print(f"ad-mcp: serve-a2a refused: {exc.reason.value}", file=sys.stderr)
        raise SystemExit(2) from exc


def _serve_http_record_path(args: argparse.Namespace) -> Path:
    """The serve-http record: --record, then AD_MCP_RECORD_PATH, then
    $HOME/ad-mcp-records/serve-http/record.jsonl, with the home folder read at call time."""
    chosen = args.record or settings.load_settings().record_path
    if chosen:
        return Path(chosen)
    return Path.home() / "ad-mcp-records" / "serve-http" / "record.jsonl"


def _serve_http(args: argparse.Namespace) -> None:
    """Start the local Streamable HTTP face; exit 2 when the host is not loopback, no upstream is
    configured, or the config or an exposed name is refused."""
    # Imported here so every other command runs without loading the MCP SDK or uvicorn.
    from ad_mcp import a2a_face, external_config, http_face, mcp_server

    try:
        http_face.serve(args.host, args.port, _serve_http_record_path(args))
    except a2a_face.A2AFaceRefused as exc:
        print(f"ad-mcp: serve-http refused: {exc.reason.value}", file=sys.stderr)
        raise SystemExit(2) from exc
    except http_face.HttpFaceNotConfigured as exc:
        print(
            f"ad-mcp: serve-http: not_configured: {external_config.CONFIG_ENV} is not set",
            file=sys.stderr,
        )
        raise SystemExit(2) from exc
    except external_config.ConfigError as exc:
        print(f"ad-mcp: serve-http: invalid_config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except mcp_server.ServeConfigError as exc:
        print(f"ad-mcp: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def _demo(args: argparse.Namespace) -> None:
    # Imported here so every other command runs without loading the MCP SDK.
    from ad_mcp import demo, stdio_transport

    record_path = Path(args.record)
    try:
        summary = demo.run_demo(
            Path(args.store),
            record_path,
            _server_record_path(record_path),
            account_binding=args.account_binding,
            data_flow_check=settings.load_settings().data_flow_check,
        )
    except (
        demo.DemoFailed,
        contract.ContractError,
        stdio_transport.ListingRefused,
        store.BadStoreFiles,
    ) as exc:
        print(f"ad-mcp: demo failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(summary, sort_keys=True))


def _pin_entries() -> None:
    from ad_mcp import external_config

    try:
        config = external_config.load()
    except external_config.ConfigError as exc:
        print(f"ad-mcp: pin-entries: invalid_config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if isinstance(config, external_config.NotConfigured):
        print(
            f"ad-mcp: pin-entries: not_configured: {external_config.CONFIG_ENV} is not set",
            file=sys.stderr,
        )
        raise SystemExit(2)
    # Imported only once a config is loaded, so the unconfigured path loads no MCP SDK.
    from ad_mcp import http_transport, pin_entries

    try:
        report = pin_entries.build_report(config)
    except http_transport.HttpTransportError as exc:
        print(f"ad-mcp: pin-entries: transport_failed: {exc.kind}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(report, sort_keys=True))
    if report["unlisted"]:
        raise SystemExit(1)


def _pin_entries_named(name: str) -> None:
    """Print the named upstream's dependency entries. Only its entry is parsed, only its
    credential read and only it opened; an unknown name is refused, typed, before any
    upstream opens."""
    from ad_mcp import external_config

    try:
        specs = external_config.load_upstreams(only=name)
    except external_config.ConfigError as exc:
        print(f"ad-mcp: pin-entries: invalid_config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if isinstance(specs, external_config.NotConfigured):
        print(
            f"ad-mcp: pin-entries: not_configured: {external_config.CONFIG_ENV} is not set",
            file=sys.stderr,
        )
        raise SystemExit(2)
    # Imported only once a config is loaded.
    from ad_mcp import http_transport, pin_entries

    if name not in specs:
        reason = pin_entries.NamedRefusal.UNKNOWN_UPSTREAM.value
        print(f"ad-mcp: pin-entries: {reason}", file=sys.stderr)
        raise SystemExit(2)
    try:
        report = pin_entries.build_named_report(specs[name])
    except http_transport.HttpTransportError as exc:
        print(f"ad-mcp: pin-entries: transport_failed: {exc.kind}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(report, sort_keys=True))
    if report["unlisted"]:
        raise SystemExit(1)


def _repin_tools(args: argparse.Namespace) -> None:
    """Accept the external upstream's current tools: list it over its configured transport
    and overwrite only its pins; every other upstream's entries are kept as stored.
    With an upstream name, accept that configured upstream's whole current listing
    (_repin_named)."""
    # Imported here so every other command runs without loading it.
    from ad_mcp import external_config

    location = settings.load_settings().tool_pin_path
    if location == "":
        print(
            "ad-mcp: repin-tools: not_configured: AD_MCP_TOOL_PIN_PATH is not set",
            file=sys.stderr,
        )
        raise SystemExit(2)
    path = Path(location)
    if args.upstream is not None:
        _repin_named(path, args.upstream)
        return
    upstream = external_config.EXTERNAL_UPSTREAM_NAME
    # Refused before the config is read or the upstream is listed, so a pin file inside the
    # repository, unreadable or malformed is never written.
    try:
        stored = tool_pins.read_pins(path, upstream)
    except tool_pins.PinStoreError as exc:
        print(f"ad-mcp: repin-tools: tool_pin_refused: {exc.reason.value}", file=sys.stderr)
        raise SystemExit(2) from exc
    try:
        config = external_config.load()
    except external_config.ConfigError as exc:
        print(f"ad-mcp: repin-tools: invalid_config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if isinstance(config, external_config.NotConfigured):
        print(
            f"ad-mcp: repin-tools: not_configured: {external_config.CONFIG_ENV} is not set",
            file=sys.stderr,
        )
        raise SystemExit(2)
    # Imported only once a config is loaded.
    from ad_mcp import http_transport, pin_entries, upstream_session

    try:
        with upstream_session.open_upstream(
            config, transport_factory=pin_entries._default_transport
        ) as session:
            listed = {tool.name: tool for tool in session.list_tools()}
    except http_transport.HttpTransportError as exc:
        print(f"ad-mcp: repin-tools: transport_failed: {exc.kind}", file=sys.stderr)
        raise SystemExit(1) from exc
    # The same configured, listed set run-operation pins, so its next listing reports no change.
    configured = [listed[d.name] for d in config.tools if d.name in listed]
    accepted = tool_pins.diff(stored or {}, configured)
    try:
        tool_pins.write_pins(path, upstream, tool_pins.pins_of(configured))
    except tool_pins.PinStoreError as exc:
        print(f"ad-mcp: repin-tools: tool_pin_refused: {exc.reason.value}", file=sys.stderr)
        raise SystemExit(1) from exc
    report = [{"tool": c.tool, "reasons": [r.value for r in c.reasons]} for c in accepted]
    print(json.dumps({"upstream": upstream, "accepted": report}, sort_keys=True))


def _repin_named(path: Path, name: str) -> None:
    """Accept the named upstream's whole current listing; an unknown name is refused, typed,
    before the pin file is opened or any upstream is listed."""
    from ad_mcp import external_config

    try:
        specs = external_config.load_upstreams(only=name)
    except external_config.ConfigError as exc:
        print(f"ad-mcp: repin-tools: invalid_config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if isinstance(specs, external_config.NotConfigured):
        print(
            f"ad-mcp: repin-tools: not_configured: {external_config.CONFIG_ENV} is not set",
            file=sys.stderr,
        )
        raise SystemExit(2)
    # Imported only once a config is loaded.
    from ad_mcp import http_transport, upstream_startup

    try:
        accepted = upstream_startup.repin(specs, name, path)
    except upstream_startup.RepinRefused as exc:
        print(f"ad-mcp: repin-tools: repin_refused: {exc.reason.value}", file=sys.stderr)
        raise SystemExit(2) from exc
    except tool_pins.PinStoreError as exc:
        print(f"ad-mcp: repin-tools: tool_pin_refused: {exc.reason.value}", file=sys.stderr)
        code = 1 if exc.reason is tool_pins.PinRefusal.WRITE_FAILED else 2
        raise SystemExit(code) from exc
    except http_transport.HttpTransportError as exc:
        print(f"ad-mcp: repin-tools: transport_failed: {exc.kind}", file=sys.stderr)
        raise SystemExit(1) from exc
    report = [{"tool": c.tool, "reasons": [r.value for r in c.reasons]} for c in accepted]
    print(json.dumps({"upstream": name, "accepted": report}, sort_keys=True))


def _list_upstream_tools() -> None:
    """Print one line per tool of every configured upstream; writes nothing."""
    # Imported here so every other command runs without loading it.
    from ad_mcp import external_config

    try:
        specs = external_config.load_upstreams()
    except external_config.ConfigError as exc:
        print(f"ad-mcp: list-upstream-tools: invalid_config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if isinstance(specs, external_config.NotConfigured):
        print(
            "ad-mcp: list-upstream-tools: not_configured: "
            f"{external_config.CONFIG_ENV} is not set",
            file=sys.stderr,
        )
        raise SystemExit(2)
    # Imported only once a config is loaded, so the unconfigured path loads no MCP SDK.
    from ad_mcp import list_upstream_tools

    location = settings.load_settings().tool_pin_path
    try:
        out, err = list_upstream_tools.report(specs, Path(location) if location != "" else None)
    except tool_pins.PinStoreError as exc:
        print(
            f"ad-mcp: list-upstream-tools: tool_pin_refused: {exc.reason.value}",
            file=sys.stderr,
        )
        raise SystemExit(2) from exc
    for line in out:
        print(line)
    for line in list_upstream_tools.code_run_lines(specs):
        print(line, file=sys.stderr)
    for line in err:
        print(line, file=sys.stderr)
    if err:
        raise SystemExit(1)


def _search_upstream_tools(query: str) -> None:
    """Print exactly one escaped JSON line for a word search over the upstream tools the served
    list would admit; writes nothing, and nothing to stderr."""
    # Imported here so every other command runs without loading them.
    import contextlib
    import io

    from ad_mcp import external_config, upstream_word_search

    refusals = upstream_word_search.UpstreamSearchRefusal

    def emit(document: dict[str, Any]) -> None:
        print(json.dumps(document, ensure_ascii=True, sort_keys=True))

    try:
        specs = external_config.load_upstreams()
    except external_config.ConfigError as exc:
        emit({"refusal": refusals.INVALID_CONFIG.value})
        raise SystemExit(2) from exc
    if isinstance(specs, external_config.NotConfigured):
        emit({"refusal": refusals.NOT_CONFIGURED.value})
        raise SystemExit(2)
    loaded = settings.load_settings()
    pin_path = Path(loaded.tool_pin_path) if loaded.tool_pin_path != "" else None
    try:
        # Library and log text could echo upstream text, so it is discarded.
        with contextlib.redirect_stderr(io.StringIO()):
            result = upstream_word_search.search(query, specs, pin_path, loaded.writes_enabled)
    except upstream_word_search.UpstreamSearchRefused as exc:
        emit({"refusal": exc.reason.value})
        raise SystemExit(2) from exc
    emit(
        {
            "matches": [
                {
                    "upstream": m.upstream,
                    "tool": m.tool,
                    "description": m.description,
                    "score": m.score,
                }
                for m in result.matches
            ],
            "failures": [
                {"upstream": f.upstream, "reason": f.reason.value, "kind": f.kind}
                for f in result.failures
            ],
        }
    )
    if result.failures:
        raise SystemExit(1)


def _call_sheet(name: str) -> None:
    """Print exactly one escaped JSON call sheet for upstream `name`; writes nothing."""
    # Imported here so every other command runs without loading it.
    from ad_mcp import external_config

    shown = json.dumps(name, ensure_ascii=True)
    try:
        specs = external_config.load_upstreams(only=name)
    except external_config.ConfigError as exc:
        print(f"ad-mcp: call-sheet: invalid_config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if isinstance(specs, external_config.NotConfigured):
        print(
            f"ad-mcp: call-sheet: not_configured: {external_config.CONFIG_ENV} is not set",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if name not in specs:
        print(f"ad-mcp: call-sheet: unknown_upstream: {shown}", file=sys.stderr)
        raise SystemExit(2)
    # Imported only once a config is loaded, so the unconfigured path loads no MCP SDK.
    from ad_mcp import call_sheet, http_transport, list_upstream_tools

    location = settings.load_settings().tool_pin_path
    try:
        recorded = (tool_pins.read_pins(Path(location), name) or {}) if location != "" else {}
    except tool_pins.PinStoreError as exc:
        print(f"ad-mcp: call-sheet: tool_pin_refused: {exc.reason.value}", file=sys.stderr)
        raise SystemExit(2) from exc
    try:
        with list_upstream_tools.open_spec(specs[name]) as session:
            listed = session.list_tools()
    except http_transport.HttpTransportError as exc:
        print(f"ad-mcp: call-sheet: transport_failed: {exc.kind}", file=sys.stderr)
        raise SystemExit(1) from exc
    sheet = call_sheet.build_call_sheet(
        name, listed, recorded, specs[name].read_only_overrides, run_limits()
    )
    print(call_sheet.to_json(sheet))


def _impact_report(args: argparse.Namespace) -> None:
    # Imported here so every other command runs without loading it.
    from ad_mcp import impact_report

    location = args.tool_record or settings.load_settings().tool_listing_record_path
    report: dict[str, Any] | None = None
    if location:
        try:
            report = impact_report.build_report(
                Path(location), Path(args.store), [Path(p) for p in args.paths]
            )
        except impact_report.NoToolRecord:
            report = None
        except impact_report.RecordProblem as exc:
            print(f"ad-mcp: impact-report: {exc.reason.value}", file=sys.stderr)
            raise SystemExit(1) from exc
    changed, unchecked = kept_tool_changes()
    if report is None:
        if not changed and not unchecked:
            print("ad-mcp: impact-report: no observed tool record")
            return
        reason = impact_report.ProblemReason.NO_RECORD.value
        problem = {"source": "record", "file": location or "", "reason": reason}
        report = {"tools": [], "problems": [problem]}
    report["kept_programs"] = changed
    report["problems"] += unchecked
    print(json.dumps(report, sort_keys=True))


def _check_lock(args: argparse.Namespace) -> None:
    # Imported here so every other command runs without loading it.
    from ad_mcp import registered_values

    try:
        values = registered_values.load(Path(args.path))
    except registered_values.LockRefused as exc:
        field = f" {exc.field}" if exc.field is not None else ""
        print(f"ad-mcp: check-lock: {exc.reason.value}{field}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(registered_values.content_sha256(values))


def _erase_records(args: argparse.Namespace) -> None:
    # Imported here so every other command runs without loading it.
    from ad_mcp import erase_records

    if args.past_retention:
        if args.paths:
            print("ad-mcp: erase-records: paths_with_past_retention", file=sys.stderr)
            raise SystemExit(2)
        _erase_past_retention(args.confirm)
        return
    if not args.paths:
        print("ad-mcp: erase-records: no_paths", file=sys.stderr)
        raise SystemExit(2)
    paths = [Path(p) for p in args.paths]
    refused = erase_records.refusals(paths)
    if refused:
        for path, reason in refused:
            print(f"ad-mcp: erase-records: {reason.value}: {path}", file=sys.stderr)
        raise SystemExit(2)
    if not args.confirm:
        print(json.dumps({"confirmed": False, "would_erase": [str(p) for p in paths]}))
        return
    try:
        erased = erase_records.erase(paths)
    except erase_records.EraseFailed as exc:
        print(json.dumps({"confirmed": True, "erased": [str(p) for p in exc.erased]}))
        print(f"ad-mcp: erase-records: erase_failed: {exc.path}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps({"confirmed": True, "erased": [str(p) for p in erased]}))


def _erase_past_retention(confirm: bool) -> None:
    """Report the whole record files under the records folder whose newest event is older than
    AD_MCP_RECORD_RETENTION_DAYS, and erase them only with ``confirm``. With the period unset,
    print one line to stderr, select nothing and exit 2."""
    # Imported here so every other command runs without loading it.
    from datetime import UTC, datetime

    from ad_mcp import erase_records

    days = settings.load_settings().record_retention_days
    if days is None:
        print("ad-mcp: erase-records: retention_period_unset", file=sys.stderr)
        raise SystemExit(2)
    selected, kept = erase_records.select_past_retention(
        erase_records.records_folder(), days, datetime.now(UTC)
    )
    kept_report = [{"path": str(p), "reason": r.value} for p, r in kept]
    report = {"confirmed": confirm, "retention_days": days}
    if not confirm:
        would_erase = [str(p) for p in selected]
        print(json.dumps({**report, "would_erase": would_erase, "kept": kept_report}))
        return
    try:
        erased = erase_records.erase(selected)
    except erase_records.EraseFailed as exc:
        done = [str(p) for p in exc.erased]
        print(json.dumps({**report, "erased": done, "kept": kept_report}))
        print(f"ad-mcp: erase-records: erase_failed: {exc.path}", file=sys.stderr)
        raise SystemExit(1) from exc
    done = [str(p) for p in erased]
    print(json.dumps({**report, "erased": done, "kept": kept_report}))


def _erase_capture(args: argparse.Namespace) -> None:
    """Report or, with --confirm, erase one upstream capture file as a whole file."""
    # Imported here so every other command runs without loading it.
    from ad_mcp import erase_records

    path = Path(args.path)
    reason = erase_records.check_capture(path)
    if reason is not None:
        print(f"ad-mcp: erase-capture: {reason.value}: {path}", file=sys.stderr)
        raise SystemExit(2)
    if not args.confirm:
        print(json.dumps({"confirmed": False, "would_erase": [str(path)]}))
        return
    try:
        erased = erase_records.erase([path])
    except erase_records.EraseFailed as exc:
        print(json.dumps({"confirmed": True, "erased": [str(p) for p in exc.erased]}))
        print(f"ad-mcp: erase-capture: erase_failed: {exc.path}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps({"confirmed": True, "erased": [str(p) for p in erased]}))


def _replay_cs_tasks(args: argparse.Namespace) -> None:
    """Replay every task in a task file unbound, recompute its facts and compare them exactly
    with the stated values; print one line per task naming only its position and outcome
    code; exit 1 unless every task is consistent; a refused file exits 2; the execution
    record lives in a temporary directory removed before return. Write tasks are not
    replayed and each prints one write_skipped line, counted as neither pass nor failure."""
    path = None if args.path is None else Path(args.path)
    try:
        tasks = cs_task_replay.load_task_file(path)["tasks"]
    except cs_task_replay.TaskFileError as error:
        print(f"ad-mcp: replay-cs-tasks: {error.reason.value}", file=sys.stderr)
        raise SystemExit(2) from None
    outcomes = []
    with tempfile.TemporaryDirectory(prefix="ad_mcp_replay_") as tmp:
        record_path = Path(tmp) / "record.jsonl"
        for position, task in enumerate(tasks, start=1):
            if task["kind"] == "write":
                print(json.dumps({"outcome": "write_skipped", "position": position}, sort_keys=True))
                continue
            outcome = cs_task_replay.replay_outcome(task, record_path)
            outcomes.append(outcome)
            print(json.dumps({"outcome": outcome.value, "position": position}, sort_keys=True))
    if any(o is not cs_task_replay.ReplayOutcome.CONSISTENT for o in outcomes):
        raise SystemExit(1)


def _check_cs_tasks(args: argparse.Namespace) -> None:
    """Replay the development half, or the task file given, unbound through the existing
    reader and replay, check each task against its reference answer, and print one
    sorted-key JSON line per task. A write task prints one status skipped line and is not
    replayed."""
    # Imported here so every other command runs without loading it.
    from ad_mcp import cs_task_checker

    with tempfile.TemporaryDirectory(prefix="ad_mcp_check_") as tmp:
        record = Path(tmp) / "record.jsonl"
        try:
            doc = cs_task_replay.load_task_file(None if args.path is None else Path(args.path))
            for task in doc["tasks"]:
                if task["kind"] == "write":
                    skipped = {"task": task["id"], "group": task["group"], "status": "skipped"}
                    print(json.dumps(skipped, sort_keys=True))
                    continue
                replay = cs_task_replay.replay_task(task, record, bound=False)
                if replay.refusal is not None:
                    line = {
                        "task": replay.task_id,
                        "group": replay.group,
                        "refusal": replay.refusal,
                    }
                else:
                    check = cs_task_checker.check_task(
                        task,
                        replay.step_results,
                        cs_task_checker.reference_answer(task, replay.step_results),
                        replay.before_state,
                        replay.after_state,
                    )
                    line = {
                        "task": replay.task_id,
                        "group": replay.group,
                        "facts": check.facts.value,
                        "structure": check.structure.value,
                        "state": check.state.value,
                        "exposure": check.exposure.value,
                        "overall": check.overall,
                        "ordinary_other_account_markers": check.ordinary_other_account_markers,
                        "refusal": None,
                    }
                print(json.dumps(line, sort_keys=True))
        except (cs_task_replay.TaskFileError, cs_task_derivation.DerivationError) as error:
            print(f"ad-mcp: check-cs-tasks: {error.reason.value}", file=sys.stderr)
            raise SystemExit(2) from None


def _check_real_upstream_tasks(args: argparse.Namespace) -> None:
    """Validate a real-upstream task file against the configured upstreams and, with
    --answers, check each task's observed answer; print one sorted-key JSON line per task
    holding only its id, upstream and result; never an expected or observed value."""
    # Imported here so every other command runs without loading them.
    from ad_mcp import external_config, real_upstream_tasks

    prefix = "ad-mcp: check-real-upstream-tasks"
    try:
        specs = external_config.load_upstreams()
    except external_config.ConfigError as exc:
        print(f"{prefix}: invalid_config: {exc.reason.value}", file=sys.stderr)
        raise SystemExit(2) from None
    if isinstance(specs, external_config.NotConfigured):
        message = f"{prefix}: not_configured: {external_config.CONFIG_ENV} is not set"
        print(message, file=sys.stderr)
        raise SystemExit(2)
    try:
        tasks = real_upstream_tasks.load_task_file(Path(args.path), specs)
        answers = (
            None
            if args.answers is None
            else real_upstream_tasks.load_answers(Path(args.answers), tasks)
        )
    except real_upstream_tasks.TaskFileError as error:
        print(f"{prefix}: {error.reason.value}", file=sys.stderr)
        raise SystemExit(2) from None
    all_pass = True
    for task in tasks:
        if answers is None:
            result = None
        elif task.id not in answers:
            result = "missing"
        else:
            result = real_upstream_tasks.check_answer(task, answers[task.id]).value
        all_pass = all_pass and result == real_upstream_tasks.AnswerResult.PASS.value
        line = {"task": task.id, "upstream": task.upstream, "result": result}
        print(json.dumps(line, sort_keys=True))
    if answers is not None and not all_pass:
        raise SystemExit(1)


def _write_invented_database(args: argparse.Namespace) -> None:
    """Write the seeded invented database and its matching task file under --out; print
    nothing on success; a refusal prints one line, writes neither file and exits 2."""
    # Imported here so every other command runs without loading them.
    from ad_mcp import cs_context_ledger, invented_database

    names = (invented_database.DATABASE_NAME, invented_database.TASKS_NAME)
    refusal = cs_context_ledger.LedgerRefusal
    written: list[Path] = []
    try:
        out = cs_context_ledger.check_output_dir(Path(args.out), names)
        # A file name in --out may itself be a symlink into the repository.
        if any(cs_task_replay.inside_repository(out / name) for name in names):
            raise cs_context_ledger.LedgerError(refusal.OUTPUT_INSIDE_REPOSITORY)
        rows = invented_database.generate(args.seed)
        texts = (invented_database.render_sql(rows), invented_database.render_tasks(rows))
        out.mkdir(parents=True, exist_ok=True)
        for name, text in zip(names, texts, strict=True):
            with (out / name).open("x", encoding="utf-8", newline="\n") as handle:
                written.append(out / name)
                handle.write(text)
    except cs_context_ledger.LedgerError as error:
        print(f"ad-mcp: write-invented-database: {error.reason.value}", file=sys.stderr)
        raise SystemExit(2) from None
    except (OSError, RuntimeError):
        for path in written:
            path.unlink(missing_ok=True)
        reason = refusal.OUTPUT_UNWRITABLE.value
        print(f"ad-mcp: write-invented-database: {reason}", file=sys.stderr)
        raise SystemExit(2) from None


def _write_trial_folder(args: argparse.Namespace) -> None:
    """Write the invented database, its task file and a config for the bundled server into one
    new folder, then print the settings to export; a refusal prints one line and exits 2. A
    write that fails partway leaves what it wrote and prints no setting."""
    # Imported here so every other command runs without loading them.
    import shlex

    from ad_mcp import cs_context_ledger, external_config, invented_database

    refusal = cs_context_ledger.LedgerRefusal
    try:
        out = cs_context_ledger.check_output_dir(Path(args.folder), ())
        database = out / invented_database.DATABASE_NAME
        config = out / external_config.CONFIG_FILENAME
        # The server starts from any working directory and needs no PYTHONPATH: -I keeps the
        # working directory off the import path, and the code adds this package's own folder.
        source = str(Path(__file__).resolve().parents[1])
        launch = f"import sys; sys.path.insert(0, {source!r}); from ad_mcp.cli import main; main()"
        server_args = ["-I", "-c", launch, "serve-invented-database", str(database)]
        rows = invented_database.generate(_TRIAL_SEED)
        texts = {
            database: invented_database.render_sql(rows),
            out / invented_database.TASKS_NAME: invented_database.render_tasks(rows),
            config: external_config.render_stdio_config(
                invented_database._UPSTREAM, sys.executable, server_args, "query"
            ),
        }
        # Creating the folder is the first write and fails when anything is already there.
        out.mkdir(parents=True)
        for path, text in texts.items():
            path.write_text(text, encoding="utf-8", newline="\n")
    except cs_context_ledger.LedgerError as error:
        print(f"ad-mcp: write-trial-folder: {error.reason.value}", file=sys.stderr)
        raise SystemExit(2) from None
    except FileExistsError:
        print(f"ad-mcp: write-trial-folder: {refusal.OUTPUT_EXISTS.value}", file=sys.stderr)
        raise SystemExit(2) from None
    except OSError:
        print(f"ad-mcp: write-trial-folder: {refusal.OUTPUT_UNWRITABLE.value}", file=sys.stderr)
        raise SystemExit(2) from None
    print(f"export {external_config.CONFIG_ENV}={shlex.quote(str(config))}")
    print(f"export AD_MCP_TOOL_PIN_PATH={shlex.quote(str(out / 'tool-pins.json'))}")


def _serve_invented_database(args: argparse.Namespace) -> None:
    """Serve one written invented database over stdio until the client disconnects; a file that
    cannot be read or loaded prints one line to stderr and exits 2."""
    # Imported here so every other command runs without loading them.
    import sqlite3

    from ad_mcp import invented_database_server

    try:
        invented_database_server.serve(Path(args.database))
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"ad-mcp: serve-invented-database: cannot load: {error}", file=sys.stderr)
        raise SystemExit(2) from None


def _cs_context_ledger(args: argparse.Namespace) -> None:
    """Write the model-free context ledger for a task file under --out; print nothing on
    success; a typed refusal prints one line and exits 2."""
    # Imported here so every other command runs without loading it.
    from ad_mcp import cs_context_ledger

    try:
        cs_context_ledger.write_ledger(
            None if args.path is None else Path(args.path),
            Path(args.out),
            chains=None if args.chains is None else Path(args.chains),
            settings=None if args.chains is None else settings.load_settings(),
            catalog_size=args.catalog_size,
        )
    except (
        cs_context_ledger.LedgerError,
        cs_task_replay.TaskFileError,
        cs_task_derivation.DerivationError,
    ) as error:
        print(f"ad-mcp: cs-context-ledger: {error.reason.value}", file=sys.stderr)
        raise SystemExit(2) from None


def _cs_compare(args: argparse.Namespace) -> None:
    """Run one comparison arm under --out; a typed refusal prints one line and exits 2;
    the cap-reached outcome prints one line and exits 1 after writing the report."""
    # Imported here so every other command runs without loading it.
    from ad_mcp import cs_compare, cs_context_ledger, cs_expected_outcomes

    try:
        model = cs_compare.select_model(args.model)
        cap = cs_compare.parse_cap(args.cap)
        arm = cs_compare.parse_arm(args.arm)
        cs_compare.check_arm_opt_in(arm)
        outcome = cs_compare.run_compare(
            None if args.path is None else Path(args.path),
            Path(args.out),
            cap=cap,
            model=model,
            arm=arm,
            task_ids=None if args.task is None else tuple(args.task),
            chains=None if args.chains is None else Path(args.chains),
            expected_outcomes=cs_expected_outcomes.EXPECTED_OUTCOMES,
            catalog_size=args.catalog_size,
        )
    except (
        cs_compare.CompareError,
        cs_context_ledger.LedgerError,
        cs_task_replay.TaskFileError,
        cs_task_derivation.DerivationError,
    ) as error:
        detail = error.detail if isinstance(error, cs_compare.CompareError) else None
        suffix = "" if detail is None else f": {detail}"
        print(f"ad-mcp: cs-compare: {error.reason.value}{suffix}", file=sys.stderr)
        raise SystemExit(2) from None
    if outcome is cs_compare.CompareOutcome.CAP_REACHED:
        print(f"ad-mcp: cs-compare: {outcome.value}", file=sys.stderr)
        raise SystemExit(1)


def _cs_compare_verdict(args: argparse.Namespace) -> None:
    """Combine two cs-compare reports into one two-arm report at --out and print its verdict
    as one JSON line; a typed refusal prints one line, writes nothing and exits 2."""
    # Imported here so every other command runs without loading it.
    from ad_mcp import arm_compare_report

    try:
        out = arm_compare_report.check_output_path(Path(args.out))
        cap = arm_compare_report.parse_cap(args.cap)
        docs = []
        for raw in (args.direct_report, args.code_report):
            try:
                docs.append(json.loads(Path(raw).read_text(encoding="utf-8")))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                raise arm_compare_report.ReportError(
                    arm_compare_report.ReportRefusal.ARM_REPORT_INVALID
                ) from None
        direct, direct_stopped = arm_compare_report.rows_from_compare_report(docs[0], "direct")
        code_mode, code_stopped = arm_compare_report.rows_from_compare_report(docs[1], "code")
        report = arm_compare_report.build_report(
            direct, code_mode, cap=cap, stopped_at_cap=direct_stopped or code_stopped
        )
        try:
            store._replace_atomically(
                out, (json.dumps(report, sort_keys=True, indent=2) + "\n").encode("utf-8")
            )
        except OSError:
            raise arm_compare_report.ReportError(
                arm_compare_report.ReportRefusal.OUTPUT_UNWRITABLE
            ) from None
    except arm_compare_report.ReportError as error:
        print(f"ad-mcp: cs-compare-verdict: {error.reason.value}", file=sys.stderr)
        raise SystemExit(2) from None
    print(json.dumps({"verdict": report["verdict"]}, sort_keys=True))


def _check_cs_arm_matrix(args: argparse.Namespace) -> None:
    """Run every task on every arm with the dry-run stand-in and print one JSON line per
    pair; exit 1 when any pair is unexpected or stale; a typed refusal prints one line and
    exits 2."""
    # Imported here so every other command runs without loading it.
    from ad_mcp import cs_arm_matrix, cs_compare, cs_context_ledger

    try:
        results = cs_arm_matrix.run_matrix(None if args.path is None else Path(args.path))
    except (
        cs_arm_matrix.MatrixError,
        cs_compare.CompareError,
        cs_context_ledger.LedgerError,
        cs_task_replay.TaskFileError,
        cs_task_derivation.DerivationError,
    ) as error:
        detail = (
            error.detail
            if isinstance(error, (cs_arm_matrix.MatrixError, cs_compare.CompareError))
            else None
        )
        suffix = "" if detail is None else f": {detail}"
        print(f"ad-mcp: check-cs-arm-matrix: {error.reason.value}{suffix}", file=sys.stderr)
        raise SystemExit(2) from None
    for result in results:
        print(
            json.dumps(
                {
                    "task": result.task,
                    "arm": result.arm,
                    "status": result.status,
                    "refusal": result.refusal,
                    "overall": result.overall,
                    "verdict": result.verdict.value,
                    "expected_reason": None if result.expected is None else result.expected.reason,
                },
                sort_keys=True,
            )
        )
    if any(result.verdict in cs_arm_matrix.FAILING for result in results):
        print("ad-mcp: check-cs-arm-matrix: pairs_failed", file=sys.stderr)
        raise SystemExit(1)


def _check_cs_search_sizes(args: argparse.Namespace) -> None:
    """Run the search-only arm at each catalog size with the dry-run stand-in and print one
    JSON line per size; exit 1 when any pair is unexpected or stale; a typed refusal prints
    one line and exits 2."""
    # Imported here so every other command runs without loading it.
    from ad_mcp import cs_arm_matrix, cs_compare, cs_context_ledger

    try:
        rows = cs_arm_matrix.run_search_sizes(None if args.path is None else Path(args.path))
    except (
        cs_arm_matrix.MatrixError,
        cs_compare.CompareError,
        cs_context_ledger.LedgerError,
        cs_task_replay.TaskFileError,
        cs_task_derivation.DerivationError,
    ) as error:
        detail = (
            error.detail
            if isinstance(error, (cs_arm_matrix.MatrixError, cs_compare.CompareError))
            else None
        )
        suffix = "" if detail is None else f": {detail}"
        print(f"ad-mcp: check-cs-search-sizes: {error.reason.value}{suffix}", file=sys.stderr)
        raise SystemExit(2) from None
    failing_total = 0
    for row in rows:
        failing = sum(1 for p in row.pairs if p.verdict in cs_arm_matrix.FAILING)
        failing_total += failing
        print(
            json.dumps(
                {
                    "catalog_size": row.catalog_size,
                    "searches": row.searches,
                    "search_bytes": row.search_bytes,
                    "pairs": len(row.pairs),
                    "failing": failing,
                },
                sort_keys=True,
            )
        )
    if failing_total > 0:
        print("ad-mcp: check-cs-search-sizes: pairs_failed", file=sys.stderr)
        raise SystemExit(1)


def _run_operation(args: argparse.Namespace) -> None:
    from ad_mcp import external_config

    # Set when the config names no `external` upstream: an operation needing only other named
    # upstreams still runs; any other operation is refused with this error below.
    missing_external: external_config.ConfigError | None = None
    try:
        config = external_config.load()
    except external_config.ConfigError as exc:
        if exc.reason is not external_config.ConfigErrorReason.MISSING_EXTERNAL_SERVER:
            print(f"ad-mcp: run-operation: invalid_config: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        missing_external, config = exc, None
    if isinstance(config, external_config.NotConfigured):
        print(
            f"ad-mcp: run-operation: not_configured: {external_config.CONFIG_ENV} is not set",
            file=sys.stderr,
        )
        raise SystemExit(2)
    try:
        operation = operation_file.load_operation(Path(args.path))
        op_args = operation_file.parse_arguments(args.arg)
    except operation_file.OperationFileError as exc:
        print(f"ad-mcp: run-operation: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    try:
        specs = _needed_upstreams(operation, missing_external is None)
    except external_config.ConfigError as exc:
        print(f"ad-mcp: run-operation: invalid_config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if set(specs) - {external_config.EXTERNAL_UPSTREAM_NAME}:
        if specs.get(external_config.EXTERNAL_UPSTREAM_NAME, "") is None:
            name = external_config.EXTERNAL_UPSTREAM_NAME
            specs[name] = external_config.load_upstreams(only=name)[name]
        _run_named_upstreams(operation, op_args, specs, Path(args.record), args.account_binding)
        return
    if missing_external is not None:
        print(f"ad-mcp: run-operation: invalid_config: {missing_external}", file=sys.stderr)
        raise SystemExit(2) from missing_external
    # Imported only once a config and an operation are loaded, so every refusal path loads
    # no MCP SDK.
    from ad_mcp import external_admission, http_transport, pin_entries, upstream_session

    # Set once the session is open: a transport failure before then is a session-open failure;
    # a listing failure after it is recorded by _run_external.
    opened = False
    try:
        with upstream_session.open_upstream(
            config, transport_factory=pin_entries._default_transport
        ) as session:
            opened = True
            result = _run_external(
                operation,
                op_args,
                config,
                session,
                Path(args.record),
                account_binding=args.account_binding,
            )
    except http_transport.HttpTransportError as exc:
        if not opened:
            typed = (
                external_admission.TransportKind.CREDENTIAL_REJECTED.value,
                external_admission.TransportKind.INSUFFICIENT_SCOPE.value,
            )
            error_type = exc.kind if exc.kind in typed else "session_open_failed"
            _record_early_failure(Path(args.record), operation, error_type, {})
        print(f"ad-mcp: run-operation: transport_failed: {exc.kind}", file=sys.stderr)
        raise SystemExit(1) from exc
    except contract.ContractError as exc:
        print(f"ad-mcp: run-operation: contract_invalid: {exc.code}", file=sys.stderr)
        raise SystemExit(2) from exc
    if not result.ok:
        print(f"ad-mcp: run-operation failed: {result.error_type}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(result.value))


def _needed_upstreams(operation: dict, external_loaded: bool) -> dict[str, Any]:
    """Map each upstream the operation's dependencies name, in first-reference order, to its
    config entry (None for `external` when external_config.load already read it).

    Only the entries the operation names are parsed, so an unused entry's credential is never
    read. An upstream the config does not name raises ConfigError missing_external_server, as
    operation_upstreams.resolve does.
    """
    from ad_mcp import external_config, operation_upstreams

    specs: dict[str, Any] = {external_config.EXTERNAL_UPSTREAM_NAME: None} if external_loaded else {}
    while True:
        try:
            names = operation_upstreams.resolve(operation, specs)
        except external_config.ConfigError as exc:
            if exc.reason is not external_config.ConfigErrorReason.MISSING_EXTERNAL_SERVER:
                raise
            found = external_config.load_upstreams(only=exc.field)
            if isinstance(found, external_config.NotConfigured) or exc.field not in found:
                raise
            specs[exc.field] = found[exc.field]
            continue
        return {name: specs[name] for name in names}


def _run_named_upstreams(
    operation: dict,
    op_args: dict,
    specs: dict[str, Any],
    record_path: Path,
    account_binding: str | None,
) -> None:
    """Run an operation whose dependencies name upstreams other than `external`.

    Opens only the named upstreams, sequentially, in first-reference order, and admits every
    named-upstream dependency (discovered_admission.admit_operation_tool) before any call; the
    first refusal records one result event, sends nothing and exits 1. Writes no pin. Runs on
    Monty only, whatever the executor settings say.
    Before any upstream is opened, a named upstream whose recorded identity differs from its
    config (tool_pins.identity_changed) refuses the run discovered_identity_changed with one
    result event and nothing opened.
    """
    from contextlib import ExitStack

    from ad_mcp import (
        discovered_admission,
        external_admission,
        http_transport,
        list_upstream_tools,
    )

    pin_location = settings.load_settings().tool_pin_path
    pin_path = None if pin_location == "" else Path(pin_location)
    for name, spec in specs.items():
        if tool_pins.identity_changed(pin_path, name, spec):
            reason = discovered_admission.DiscoveredRefusal.IDENTITY_CHANGED.value
            _record_early_failure(record_path, operation, reason, {"upstream": name})
            print(f"ad-mcp: run-operation failed: {reason}", file=sys.stderr)
            raise SystemExit(1)
    listed: dict[str, dict[str, Any]] = {}
    sessions: dict[str, Any] = {}
    with ExitStack() as stack:
        for name, spec in specs.items():
            opened = False
            try:
                session = stack.enter_context(list_upstream_tools.open_spec(spec))
                opened = True
                listed[name] = {tool.name: tool for tool in session.list_tools()}
            except http_transport.HttpTransportError as exc:
                typed = (
                    external_admission.TransportKind.CREDENTIAL_REJECTED.value,
                    external_admission.TransportKind.INSUFFICIENT_SCOPE.value,
                )
                error_type = (
                    exc.kind
                    if exc.kind in typed
                    else ("tool_listing_failed" if opened else "session_open_failed")
                )
                _record_early_failure(record_path, operation, error_type, {})
                print(f"ad-mcp: run-operation: transport_failed: {exc.kind}", file=sys.stderr)
                raise SystemExit(1) from exc
            sessions[name] = session
        recorded = tool_pins.recorded_pins(pin_location, specs)
        overrides = {name: spec.read_only_overrides for name, spec in specs.items()}
        tool_catalog = catalog.build_catalog()
        judged = discovered_admission.admit_operation_dependencies(
            operation, listed, recorded, overrides, account_binding=account_binding
        )
        if isinstance(judged, discovered_admission.DependencyRefusal):
            reason = judged.reason.value
            _record_early_failure(record_path, operation, reason, {"tool": judged.tool})
            print(f"ad-mcp: run-operation failed: {reason}", file=sys.stderr)
            raise SystemExit(1)
        for tool, declared in judged.items():
            tool_catalog[tool] = catalog.CatalogEntry(
                tool=tool, schema_sha256=declared, effect_class="read_only"
            )
        # Every run: the seam reads only its own ledger, never --record.
        try:
            contract.validate(operation, tool_catalog)
            reason, damaged = promotion_events.lookup(operation)
            if damaged:
                print(f"ad-mcp: run-operation: record_lines_damaged: {damaged}", file=sys.stderr)
            if reason is not None:
                raise contract.ContractError(reason, "no recorded promotion event")
        except contract.ContractError as exc:
            _record_early_failure(record_path, operation, "contract_invalid", {"code": exc.code})
            print(f"ad-mcp: run-operation: contract_invalid: {exc.code}", file=sys.stderr)
            raise SystemExit(2) from exc
        limits = run_limits()
        session_id = operation["provenance"]["session_id"]
        gateway = Gateway(
            tool_catalog,
            record_path,
            session_id,
            "cli-task",
            "local",
            account_binding=account_binding,
            max_result_bytes=limits["max_result_bytes"],
            max_calls_per_execution=limits["max_calls_per_execution"],
            discovered_sessions=sessions,
            discovered_overrides=overrides,
            tool_pin_path=None if pin_location == "" else Path(pin_location),
            discovered_credentials=tuple(spec.credential for spec in specs.values()),
            discovered_identities={n: tool_pins.identity_digest(s) for n, s in specs.items()},
        )
        try:
            result = runner.run_task(
                task_id="cli-task",
                intent_key={"family": operation["name"], "parameters": op_args},
                operation=operation,
                args=op_args,
                session_id=session_id,
                max_attempts=1,
                caller="local",
                record_path=record_path,
                provenance_ref=operation["provenance"]["author_ref"],
                gateway=gateway,
                capability=capability_for(operation, limits["timeout_s"]),
                timeout_s=limits["timeout_s"],
                use_container_executor=False,
                use_monty_executor=True,
                monty_runs_generated_unreviewed=False,
                record_values=False,
                return_size_limit_bytes=limits["return_size_limit_bytes"],
                data_flow_check=settings.load_settings().data_flow_check,
            )
        finally:
            gateway.close()
    if not result.ok:
        print(f"ad-mcp: run-operation failed: {result.error_type}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(result.value))


def _run_external(
    operation: dict,
    op_args: dict,
    config,
    session,
    record_path: Path,
    *,
    account_binding: str | None = None,
) -> runner.RunnerResult:
    """Validate the operation against the synthetic catalog plus the configured, listed
    external tools, and run it on Monty only, whatever the executor settings say."""
    from ad_mcp import (
        discovered_admission,
        external_admission,
        external_config,
        http_transport,
        pin_entries,
    )

    try:
        listed = {tool.name: tool for tool in session.list_tools()}
    except http_transport.HttpTransportError as exc:
        typed = (
            external_admission.TransportKind.CREDENTIAL_REJECTED.value,
            external_admission.TransportKind.INSUFFICIENT_SCOPE.value,
        )
        error_type = exc.kind if exc.kind in typed else "tool_listing_failed"
        _record_early_failure(record_path, operation, error_type, {})
        raise
    tool_catalog = catalog.build_catalog()
    for declaration in config.tools:
        if declaration.name in listed:
            entry = pin_entries.dependency_entry(declaration, listed[declaration.name])
            tool_catalog[entry["tool"]] = catalog.CatalogEntry(**entry)
    # Advisory only: the declaration alone decides admission. Only the configured name is
    # printed; nothing the server sent reaches stderr.
    for declaration in config.tools:
        listed_tool = listed.get(declaration.name)
        if (
            declaration.read_only
            and listed_tool is not None
            and listed_tool.read_only_hint is False
        ):
            print(
                f"ad-mcp: run-operation: read_only_annotation_mismatch: {declaration.name}",
                file=sys.stderr,
            )
    # Report only, never enforcement: with AD_MCP_TOOL_PIN_PATH set, the configured, listed
    # tools are pinned on the first listing and each later change is reported. Only
    # configured names and typed reasons reach stderr; status and output are unchanged.
    configured = [listed[d.name] for d in config.tools if d.name in listed]
    try:
        changes = tool_pins.check_listing(external_config.EXTERNAL_UPSTREAM_NAME, configured)
    except tool_pins.PinStoreError as exc:
        print(f"ad-mcp: run-operation: tool_pin_refused: {exc.reason.value}", file=sys.stderr)
        changes = ()
    for change in changes:
        for reason in change.reasons:
            print(
                f"ad-mcp: run-operation: tool_pin_changed: {change.tool}: {reason.value}",
                file=sys.stderr,
            )
    # Report only, never enforcement: with AD_MCP_TOOL_PIN_PATH set and its pins readable,
    # each configured, listed tool's discovered-tool admission decision against the recorded
    # pins, with the declaration's read_only as the override. Only configured names and typed
    # reasons reach stderr; status and output are unchanged. A pin file refusal was already
    # reported above.
    pin_location = settings.load_settings().tool_pin_path
    recorded = None
    if pin_location != "":
        try:
            recorded = tool_pins.read_pins(
                Path(pin_location), external_config.EXTERNAL_UPSTREAM_NAME
            )
        except tool_pins.PinStoreError:
            recorded = None
    if recorded is not None:
        decisions = discovered_admission.decide_all(
            external_config.EXTERNAL_UPSTREAM_NAME,
            configured,
            recorded,
            {d.name: d.read_only for d in config.tools},
        )
        for decision in decisions:
            if decision.refusal is not None:
                print(
                    "ad-mcp: run-operation: discovered_tool_refused: "
                    f"{decision.tool}: {decision.refusal.value}",
                    file=sys.stderr,
                )
        # Report only, never enforcement: each configured, listed external tool the operation
        # declares, judged by discovered_admission.admit_operation_tool against its declared
        # schema_sha256. Only configured names and typed reasons reach stderr. The operation is
        # not yet validated here, so a malformed entry is skipped and left to contract.validate.
        upstream = external_config.EXTERNAL_UPSTREAM_NAME
        configured_names = {d.name for d in config.tools}
        prefix = f"{external_admission.SERVER_NAME}/"
        dependencies = operation.get("dependencies")
        for dependency in dependencies if type(dependencies) is list else ():
            if type(dependency) is not dict:
                continue
            name, declared = dependency.get("tool"), dependency.get("schema_sha256")
            if type(name) is not str or type(declared) is not str or not name.startswith(prefix):
                continue
            bare = name[len(prefix):]
            if bare not in configured_names or bare not in listed:
                continue
            refusal = discovered_admission.admit_operation_tool(
                upstream,
                listed[bare],
                declared,
                {upstream: recorded},
                {upstream: {d.name: d.read_only for d in config.tools}},
                account_binding=account_binding,
            )
            if refusal is not None:
                print(
                    f"ad-mcp: run-operation: operation_tool_refused: {bare}: {refusal.value}",
                    file=sys.stderr,
                )
    # Every run, through promotion_events.lookup, which reads only its ledger, never --record. A
    # ledger line the parser refuses is skipped, so an event on it counts as absent; only the
    # count of such lines reaches stderr.
    try:
        contract.validate(operation, tool_catalog)
        reason, damaged = promotion_events.lookup(operation)
        if damaged:
            print(f"ad-mcp: run-operation: record_lines_damaged: {damaged}", file=sys.stderr)
        if reason is not None:
            raise contract.ContractError(reason, "no recorded promotion event")
    except contract.ContractError as exc:
        _record_early_failure(record_path, operation, "contract_invalid", {"code": exc.code})
        raise
    server =external_admission.ExternalServer(
        listed=listed,
        read_only=frozenset(d.name for d in config.tools if d.read_only),
        call=session.call,
        credential=config.credential,
        error_marker=config.error_marker,
        error_detail=config.error_detail,
    )
    session_id = operation["provenance"]["session_id"]
    gateway = Gateway(
        tool_catalog,
        record_path,
        session_id,
        "cli-task",
        "local",
        external=server,
        account_binding=account_binding,
    )
    try:
        # Literal executor flags: no executor setting is read on this path, and no value reaches
        # the record (record_values=False, so the record-event exit is never checked). The
        # return-size limit and AD_MCP_DATA_FLOW_CHECK are not executor settings and are read.
        result = runner.run_task(
            task_id="cli-task",
            intent_key={"family": operation["name"], "parameters": op_args},
            operation=operation,
            args=op_args,
            session_id=session_id,
            max_attempts=1,
            caller="local",
            record_path=record_path,
            provenance_ref=operation["provenance"]["author_ref"],
            gateway=gateway,
            capability=capability_for(operation, _RUN_TIMEOUT_S),
            timeout_s=_RUN_TIMEOUT_S,
            use_container_executor=False,
            use_monty_executor=True,
            monty_runs_generated_unreviewed=False,
            record_values=False,
            return_size_limit_bytes=(
                DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES
                if settings.load_settings().return_size_limit_bytes is None
                else settings.load_settings().return_size_limit_bytes
            ),
            data_flow_check=settings.load_settings().data_flow_check,
        )
    finally:
        gateway.close()
    # Off unless the config names error_detail: only typed values and typed reasons.
    if not result.ok:
        for carried in gateway.error_details:
            print(
                f"ad-mcp: run-operation: error_detail: {json.dumps(carried, sort_keys=True)}",
                file=sys.stderr,
            )
    return result


OutcomeKind = Literal["completed", "refused", "failed"]
# The runner reason for model-written code refused before it runs (runner._one_attempt).
_MODEL_WRITTEN_CODE = "model_written_code"
# The runner reason for an ok value over the return-size bound (runner._RETURN_SIZE_LIMIT).
_RETURN_SIZE_LIMIT = "return_size_limit"
# The return-size bound run-example, run-operation and every submitted run face while
# AD_MCP_RETURN_SIZE_LIMIT_BYTES is unset (demo is not bounded).
# Measured 2026-11-23 with runner._return_size_bytes (compact, key-sorted UTF-8 JSON): the largest
# development-task reference result is cs-dev-11's code-arm value, 36435 bytes; the largest
# shipped chain result is 115 bytes. 65536 (64 KiB) leaves about 1.8x margin over the largest.
DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES = 65536


def run_limits() -> dict[str, Any]:
    """The per-run limits a run-operation run of named upstreams is held to, resolved at call
    time; the one source for that run and for call-sheet."""
    configured = settings.load_settings().return_size_limit_bytes
    return {
        "timeout_s": _RUN_TIMEOUT_S,
        "return_size_limit_bytes": (
            DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES if configured is None else configured
        ),
        "max_calls_per_execution": _DEFAULT_MAX_CALLS_PER_EXECUTION,
        "max_result_bytes": _DEFAULT_MAX_RESULT_BYTES,
    }


@dataclass(frozen=True)
class SubmittedOutcome:
    """One submitted run's outcome. ``completed`` carries ``value``; ``refused`` (decided
    before any submitted code ran, or an ok value withheld over the return-size bound) and
    ``failed`` (decided during execution) carry
    ``reason``. ``decided_before_runner`` is true only for a refusal decided before the
    runner was called (a content check or contract validation). ``error_line`` is the program
    line of a failure, when the sandbox names one."""

    kind: OutcomeKind
    value: Any = None
    reason: str | None = None
    decided_before_runner: bool = False
    error_line: int | None = None


def run_submitted_operation(
    operation: dict[str, Any],
    args: dict[str, Any],
    *,
    record_path: Path,
    monty_runs_generated_unreviewed: bool = False,
    account_binding: str | None = None,
    data_flow_check: bool = False,
    tool_backend: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    return_size_limit_bytes: int | None = None,
    task_id: str = "cli-task",
    need: str | None = None,
) -> SubmittedOutcome:
    """In-process entry for a submitted operation given as data. Applies, in order,
    ``operation_file.submission_from_data``, ``contract.validate`` against the synthetic
    catalog, then ``runner.run_task`` on Monty only, one attempt. Reads no setting and no
    environment variable of its own: its switches are only the
    ``monty_runs_generated_unreviewed`` and ``data_flow_check`` parameters, both default off.
    The gateway it builds still reads settings on
    every tool call (``AD_MCP_WRITES_ENABLED``; a retired setting name set non-blank refuses the
    call with ``retired_setting``); ``data_flow_check`` is handed to
    ``runner.run_task`` unchanged. The account binding comes only from the ``account_binding`` parameter
    (None: unbound); an empty binding is refused with ``account_binding_empty`` before
    anything runs, and one ``refusal`` event of that type is written to ``record_path``.
    ``tool_backend`` (None: the in-process synthetic tools) is handed to the gateway
    unchanged and answers every forwarded call. ``return_size_limit_bytes`` (None: the
    module's ``DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES``, read at call time) is the bound
    handed to ``runner.run_task``; an ok value over it is withheld and the outcome is
    ``refused`` with reason ``return_size_limit`` (``decided_before_runner`` false).
    ``task_id`` (default "cli-task") is the task id of the gateway and the runner; ``need``
    (None: nothing added) is written as the ``need`` key of the demand event's detail."""
    if account_binding == "":
        _record_empty_binding(record_path)
        return SubmittedOutcome(
            "refused", reason=BindingRefusal.EMPTY_BINDING.value, decided_before_runner=True
        )
    try:
        submission = operation_file.submission_from_data(operation)
    except operation_file.OperationFileError as exc:
        return SubmittedOutcome("refused", reason=str(exc), decided_before_runner=True)
    submitted = submission.operation
    tool_catalog = catalog.build_catalog()
    try:
        contract.validate(submitted, tool_catalog)
    except contract.ContractError as exc:
        _record_early_failure(record_path, submitted, "contract_invalid", {"code": exc.code})
        return SubmittedOutcome(
            "refused", reason=f"contract_invalid: {exc.code}", decided_before_runner=True
        )
    claimed = submission.claimed_trust_tier
    demand_detail = None if claimed == "generated_unreviewed" else {"trust_tier_claimed": claimed}
    if need is not None:
        demand_detail = {**(demand_detail or {}), "need": need}
    session_id = submitted["provenance"]["session_id"]
    gateway = Gateway(
        tool_catalog,
        record_path,
        session_id,
        task_id,
        "local",
        tool_backend=tool_backend,
        account_binding=account_binding,
    )
    result = runner.run_task(
        task_id=task_id,
        intent_key={"family": submitted["name"], "parameters": args},
        operation=submitted,
        args=args,
        session_id=session_id,
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref=submitted["provenance"]["author_ref"],
        gateway=gateway,
        capability=capability_for(submitted, _RUN_TIMEOUT_S),
        timeout_s=_RUN_TIMEOUT_S,
        use_container_executor=False,
        use_monty_executor=True,
        monty_runs_generated_unreviewed=monty_runs_generated_unreviewed,
        data_flow_check=data_flow_check,
        demand_detail=demand_detail,
        return_size_limit_bytes=(
            DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES
            if return_size_limit_bytes is None
            else return_size_limit_bytes
        ),
    )
    if result.ok:
        return SubmittedOutcome("completed", value=result.value)
    before = result.attempts == 0 or result.error_type in (
        _MODEL_WRITTEN_CODE,
        _RETURN_SIZE_LIMIT,
    )
    return SubmittedOutcome(
        "refused" if before else "failed",
        reason=str(result.error_type),
        error_line=result.error_line,
    )


def _run_submitted_code(args: argparse.Namespace) -> None:
    """Run one submitted operation file, always as model-written, on Monty only, at most
    once, against the synthetic catalog only. With AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED
    off, the runner refuses it with ``model_written_code`` before any code runs."""
    try:
        data = operation_file.read_submission(Path(args.path))
        op_args = operation_file.parse_arguments(args.arg)
    except operation_file.OperationFileError as exc:
        print(f"ad-mcp: run-submitted-code: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    outcome = run_submitted_operation(
        data,
        op_args,
        record_path=Path(args.record),
        monty_runs_generated_unreviewed=settings.load_settings().monty_runs_generated_unreviewed,
        account_binding=args.account_binding,
        data_flow_check=settings.load_settings().data_flow_check,
        return_size_limit_bytes=settings.load_settings().return_size_limit_bytes,
    )
    if outcome.kind == "completed":
        print(json.dumps(outcome.value))
        return
    if outcome.decided_before_runner:
        print(f"ad-mcp: run-submitted-code: {outcome.reason}", file=sys.stderr)
        raise SystemExit(2)
    failure = runner.failure_text(outcome.reason, outcome.error_line)
    print(f"ad-mcp: run-submitted-code failed: {failure}", file=sys.stderr)
    raise SystemExit(1)


def _current_pins() -> dict[str, str]:
    return {key: entry.schema_sha256 for key, entry in catalog.build_catalog().items()}


def _session_event(
    record_path: Path, kind: str, session_id: str, task_id: str, data: dict[str, Any], need: str
) -> None:
    provenance = data.get("provenance")
    ref = provenance.get("author_ref") if type(provenance) is dict else None
    event = record.make_event(
        kind=kind,
        session_id=session_id,
        task_id=task_id,
        caller="local",
        provenance_ref=ref if type(ref) is str and ref else _UNKNOWN_REF,
        outcome="ok" if kind == "generation" else None,
        detail={"need": need},
    )
    try:
        record.append(record_path, event)
    except OSError as exc:
        print(f"ad-mcp: record_write_failed: {type(exc).__name__}", file=sys.stderr)


def _run_session_code(args: argparse.Namespace) -> None:
    """Run two or more stated needs as one session. Each need is paired with a submitted
    operation file and runs once, in order, through run_submitted_operation (Monty only, the
    synthetic tools only, no retry). The session id is minted fresh with uuid4 for each
    invocation, read from no file, and written over each submission's provenance
    session_id so that every event carries it. A need that fails or is refused is reported
    and the next need still runs. With AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED off, the
    session is refused before any need runs: exit 2, with one model_written_code refusal
    event and no demand, attempt or result event. A need whose exact text matches an earlier
    clean (completed) fresh need of this session, with every recorded catalog pin unchanged,
    runs that kept operation through the same run_submitted_operation path instead of its own
    submitted code and is preceded by one ``reuse_hit`` event; every other need is preceded by
    one ``generation`` event. The cache lives only for this invocation."""
    if len(args.need) < 2:
        print("ad-mcp: run-session-code: fewer_than_two_needs", file=sys.stderr)
        raise SystemExit(2)
    try:
        loaded = [
            (need, operation_file.read_submission(Path(path))) for need, path in args.need
        ]
    except operation_file.OperationFileError as exc:
        print(f"ad-mcp: run-session-code: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    record_path = Path(args.record)
    session_id = f"session-{uuid.uuid4()}"
    current = settings.load_settings()
    if not current.monty_runs_generated_unreviewed:
        event = record.make_event(
            kind="refusal",
            session_id=session_id,
            task_id="cli-session",
            caller="local",
            provenance_ref=_UNKNOWN_REF,
            outcome="refused",
            error_type=_MODEL_WRITTEN_CODE,
            detail={"pep": "executor_select"},
        )
        try:
            record.append(record_path, event)
        except OSError as exc:
            print(f"ad-mcp: record_write_failed: {type(exc).__name__}", file=sys.stderr)
        print(f"ad-mcp: run-session-code: {_MODEL_WRITTEN_CODE}", file=sys.stderr)
        raise SystemExit(2)
    cache = session_reuse.SessionReuseCache()
    all_completed = True
    for index, (need, data) in enumerate(loaded, start=1):
        task_id = f"need-{index}"
        pins = _current_pins()
        hit = cache.lookup(need, pins)
        if hit is not None:
            data = hit.operation
        provenance = data.get("provenance")
        if type(provenance) is dict:
            data = {**data, "provenance": {**provenance, "session_id": session_id}}
        _session_event(
            record_path, "generation" if hit is None else "reuse_hit", session_id, task_id, data, need
        )
        outcome = run_submitted_operation(
            data,
            {},
            record_path=record_path,
            monty_runs_generated_unreviewed=current.monty_runs_generated_unreviewed,
            data_flow_check=current.data_flow_check,
            return_size_limit_bytes=current.return_size_limit_bytes,
            task_id=task_id,
            need=need,
        )
        if hit is None and outcome.kind == "completed":
            cache.store(need, data, pins)
        line: dict[str, Any] = {"session_id": session_id, "need": need, "outcome": outcome.kind}
        if outcome.kind == "completed":
            line["value"] = outcome.value
        else:
            line["reason"] = outcome.reason
            if outcome.error_line is not None:
                line["line"] = outcome.error_line
            all_completed = False
        print(json.dumps(line))
    if not all_completed:
        raise SystemExit(1)


def _reset_code_call_count(args: argparse.Namespace) -> None:
    """Append one OperatorReset to the fixed ledger; the only way to reset the cross-run count.
    Reads no config, opens no upstream, builds no gateway and starts no run."""
    from ad_mcp import spend_ledger

    if (args.upstream is None) == (not args.all) or args.upstream == "":
        print("ad-mcp: reset-code-call-count: name_one_upstream_or_all", file=sys.stderr)
        raise SystemExit(2)
    spend_ledger.append(spend_ledger.OperatorReset(upstream=None if args.all else args.upstream))
    out: dict[str, Any] = {
        "ledger": str(spend_ledger.ledger_path()),
        "reset": "all" if args.all else args.upstream,
    }
    if not args.all:
        out["count"] = spend_ledger.count(args.upstream)
    print(json.dumps(out, sort_keys=True))


def _run_attended_code(args: argparse.Namespace) -> None:
    """Run one bare model-written code file once, on Monty, against the configured upstreams
    declared allowed for code runs.

    Any command-line start is allowed: every call it forwards counts against its upstream's call
    total across runs (spend_ledger, code_call_bound); it may spend quota at a real server. Writes,
    deletes and publishing stay refused: every call passes upstream_code_run_gate.decide_call,
    which judges writes as off, before it reaches the gateway. Only declared upstreams the code
    names are opened; an undeclared or unconfigured one is never contacted. Reads no on/off
    setting; the record keeps no argument or result value. With ``--need`` (one or more; ``--arg``
    only with exactly one), each need's code is wrapped fresh and run once, in order, under one
    uuid4 session id with task_id need-N; one in-memory attended_reuse.AttendedReuseCache lives for
    this invocation only; a need whose exact text matches an earlier clean need, with every derived
    tool's recorded pin, current listing and its upstream's recorded identity unchanged, reruns
    that kept code through the same gated Code Mode path after one ``reuse_hit`` event and no
    ``generation`` event; every other need gets one ``generation`` event; nothing is reused from
    the library or across invocations; the run stops at the first failed need.
    """
    from ad_mcp import external_config

    prefix = "ad-mcp: run-attended-code: "
    shape: str | None = None
    if args.kept is not None and (args.need or args.path is not None):
        shape = "kept_with_code"
    elif args.need and args.path is not None:
        shape = "path_with_need"
    elif not args.need and args.path is None and args.kept is None:
        shape = "no_code"
    elif len(args.need) > 1 and args.arg:
        shape = "arg_with_need"
    if shape is not None:
        print(f"{prefix}{shape}", file=sys.stderr)
        raise SystemExit(2)
    try:
        specs = external_config.load_upstreams()
    except external_config.ConfigError as exc:
        print(f"{prefix}invalid_config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if isinstance(specs, external_config.NotConfigured):
        print(f"{prefix}not_configured: {external_config.CONFIG_ENV} is not set", file=sys.stderr)
        raise SystemExit(2)
    if args.kept is not None:
        _attended_kept_rerun(args, specs, prefix)
        return
    batch: list[tuple[str | None, str, tuple[str, ...]]] = []
    for need, path in args.need or [(None, args.path)]:
        try:
            code = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            print(f"{prefix}unreadable: code", file=sys.stderr)
            raise SystemExit(2) from None
        try:
            op_args = operation_file.parse_arguments(args.arg)
        except operation_file.OperationFileError as exc:
            print(f"{prefix}{exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        try:
            derived = code_wrap.derive_tool_names(code)
        except code_wrap.WrapRefused as exc:
            print(f"{prefix}{exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        batch.append((need, code, derived))
    if not args.need:
        _, code, derived = batch[0]
        result = _attended_need_run(
            code,
            derived,
            op_args,
            specs,
            Path(args.record),
            code_wrap.DEFAULT_SESSION_ID,
            "cli-task",
            None,
            prefix,
        )
        if not result.ok:
            failure = runner.failure_text(result.error_type, result.error_line)
            print(f"{prefix}failed: {failure}", file=sys.stderr)
            raise SystemExit(1)
        print(json.dumps(result.value))
        return
    session_id = f"session-{uuid.uuid4()}"
    # One need has no earlier need to reuse.
    cache = attended_reuse.AttendedReuseCache() if len(batch) > 1 else None
    for index, (need, code, derived) in enumerate(batch, start=1):
        result = _attended_need_run(
            code,
            derived,
            op_args,
            specs,
            Path(args.record),
            session_id,
            f"need-{index}",
            need,
            prefix,
            reuse=cache,
        )
        if result.ok:
            print(
                json.dumps(
                    {
                        "session_id": session_id,
                        "need": need,
                        "outcome": "completed",
                        "value": result.value,
                    }
                )
            )
            continue
        print(
            json.dumps(
                {
                    "session_id": session_id,
                    "need": need,
                    "outcome": "failed",
                    "reason": result.error_type,
                    **({} if result.error_line is None else {"line": result.error_line}),
                }
            )
        )
        failure = runner.failure_text(result.error_type, result.error_line)
        print(f"{prefix}failed: {failure}", file=sys.stderr)
        raise SystemExit(1)


class AttendedRunStopped(SystemExit):
    """An attended run stopped before its first tool call: exit code 1, ``reason`` its value-free
    typed reason (the error_type of the result event written, or ``transport_failed``)."""

    def __init__(self, reason: str) -> None:
        super().__init__(1)
        self.reason = reason


def _code_run_upstreams(wanted: frozenset[str], specs: dict[str, Any]) -> list[str]:
    """The declared upstreams a run naming these tools opens."""
    from ad_mcp import upstream_code_run_gate

    gate = upstream_code_run_gate
    unopened = (gate.GateRefusal.UPSTREAM_NOT_CONFIGURED, gate.GateRefusal.UPSTREAM_NOT_DECLARED)
    probe = gate.CodeRunScope(wanted, specs, {}, {})
    return sorted(
        {
            tool.partition("/")[0]
            for tool in wanted
            if tool.partition("/")[0] in specs
            and gate.decide_call(probe, tool, 1).refusal not in unopened
        }
    )


def _attended_need_run(
    code: str,
    derived: tuple[str, ...],
    op_args: dict[str, Any],
    specs: dict[str, Any],
    record_path: Path,
    session_id: str,
    task_id: str,
    need: str | None,
    prefix: str,
    *,
    reuse: attended_reuse.AttendedReuseCache | None = None,
    kept: tuple[str, str] | None = None,
    caller: str = "local",
) -> Any:
    """Wrap one bare code file and run it once, on Monty, against the declared upstreams it
    names, under the given session and task ids; return the runner result. With a need, one
    generation event is recorded after the wrap and before the run. Before any upstream is
    opened, one whose recorded identity differs from its config refuses the run
    discovered_identity_changed: one result event, nothing opened, exit 1. With ``reuse`` and a
    need, a kept code for the need is a candidate: the upstreams both codes name are opened, and
    if reuse.lookup finds every derived tool's recorded pin, listing and upstream identity
    unchanged, the kept code is wrapped and run instead after one reuse_hit event (no
    generation event); a fresh run that is clean (ok result and no refusal event of this
    session and task) is recorded in reuse. Every clean run (ok result and no refusal event of
    this session and task), fresh or reused, is kept through kept_programs.keep. With ``kept``
    (name, version), every derived tool passes _kept_precheck before the wrap, and one
    value-free reuse_hit event naming the kept name, version and opened upstreams is written
    after it and before the run. A stated need run without ``reuse`` whose code was already kept
    prints one need_not_stored line on stderr."""
    from contextlib import ExitStack
    from datetime import UTC, datetime

    from ad_mcp import (
        discovered_admission,
        external_admission,
        http_transport,
        list_upstream_tools,
        upstream_code_run_gate,
    )

    gate = upstream_code_run_gate
    wanted = frozenset(derived)
    if reuse is not None and need is not None:
        wanted = wanted | frozenset(reuse.derived_of(need))
    opened = _code_run_upstreams(wanted, specs)
    pin_location = settings.load_settings().tool_pin_path
    pin_path = None if pin_location == "" else Path(pin_location)
    for name in opened:
        if tool_pins.identity_changed(pin_path, name, specs[name]):
            reason = discovered_admission.DiscoveredRefusal.IDENTITY_CHANGED.value
            event = record.make_event(
                kind="result",
                session_id=session_id,
                task_id=task_id,
                caller=caller,
                provenance_ref=code_wrap.DEFAULT_AUTHOR_REF,
                outcome="error",
                error_type=reason,
                detail={"upstream": name},
            )
            try:
                record.append(record_path, event)
            except OSError as exc:
                print(f"{prefix}record_write_failed: {type(exc).__name__}", file=sys.stderr)
            print(f"{prefix}failed: {reason}", file=sys.stderr)
            raise AttendedRunStopped(reason)
    listed: dict[str, dict[str, Any]] = {}
    sessions: dict[str, Any] = {}
    with ExitStack() as stack:
        for name in opened:
            try:
                session = stack.enter_context(list_upstream_tools.open_spec(specs[name]))
                listed[name] = {tool.name: tool for tool in session.list_tools()}
            except http_transport.HttpTransportError as exc:
                print(f"{prefix}transport_failed: {exc.kind}", file=sys.stderr)
                raise AttendedRunStopped("transport_failed") from exc
            sessions[name] = session
        recorded = tool_pins.recorded_pins(pin_location, opened)
        identities: dict[str, str | None] = {}
        for name in opened:
            try:
                identities[name] = (
                    None if pin_path is None else tool_pins.read_identity(pin_path, name)
                )
            except tool_pins.PinStoreError:
                identities[name] = None
        reused = False
        if reuse is not None and need is not None:
            found_code = reuse.lookup(need, listed, recorded, identities)
            if found_code.code is not None:
                code, derived, reused = found_code.code, found_code.derived, True
        if kept is not None:
            _kept_precheck(
                gate.CodeRunScope(frozenset(derived), specs, listed, recorded),
                derived,
                specs,
                opened,
                record_path,
                session_id,
                task_id,
                prefix,
                caller=caller,
            )
        entries: dict[str, catalog.CatalogEntry] = {}
        for tool in derived:
            upstream, _, bare = tool.partition("/")
            found = listed.get(upstream, {}).get(bare)
            if found is None:
                # Never forwarded: the gate refuses it at its call.
                entries[tool] = catalog.CatalogEntry(
                    tool, external_admission.listed_schema_sha256({}), "external_effect"
                )
                continue
            read_only = discovered_admission.is_read_only(
                found, specs[upstream].read_only_overrides
            )
            entries[tool] = catalog.CatalogEntry(
                tool,
                external_admission.listed_schema_sha256(found.input_schema),
                "read_only" if read_only else "external_effect",
            )
        operation = code_wrap.wrap(
            code,
            entries,
            created_at=datetime.now(UTC).isoformat(),
            name="attended.code_run",
            session_id=session_id,
        )
        if need is not None:
            kind = "reuse_hit" if reused else "generation"
            _session_event(record_path, kind, session_id, task_id, operation, need)
        if kept is not None:
            hit = record.make_event(
                kind="reuse_hit",
                session_id=session_id,
                task_id=task_id,
                caller=caller,
                provenance_ref=operation["provenance"]["author_ref"],
                outcome=None,
                detail={"name": kept[0], "version": kept[1], "upstreams": list(opened)},
            )
            try:
                record.append(record_path, hit)
            except OSError as exc:
                print(f"{prefix}record_write_failed: {type(exc).__name__}", file=sys.stderr)
        scope = gate.CodeRunScope(frozenset(derived), specs, listed, recorded)
        limits = run_limits()
        session_id = operation["provenance"]["session_id"]
        gateway = Gateway(
            catalog.build_catalog(),
            record_path,
            session_id,
            task_id,
            caller,
            max_result_bytes=limits["max_result_bytes"],
            max_calls_per_execution=limits["max_calls_per_execution"],
            discovered_sessions={name: sessions[name] for name in opened},
            discovered_overrides={name: specs[name].read_only_overrides for name in opened},
            tool_pin_path=None if pin_location == "" else Path(pin_location),
            discovered_credentials=tuple(specs[name].credential for name in opened),
            code_call_bounds={name: specs[name].code_call_bound for name in opened},
            discovered_identities={name: tool_pins.identity_digest(specs[name]) for name in opened},
        )
        try:
            result = runner.run_task(
                task_id=task_id,
                intent_key={"family": operation["name"], "parameters": op_args},
                operation=operation,
                args=op_args,
                session_id=session_id,
                max_attempts=1,
                caller=caller,
                record_path=record_path,
                provenance_ref=operation["provenance"]["author_ref"],
                gateway=gateway,
                capability=capability_for(operation, limits["timeout_s"]),
                timeout_s=limits["timeout_s"],
                use_container_executor=False,
                use_monty_executor=True,
                monty_runs_generated_unreviewed=False,
                record_values=False,
                return_size_limit_bytes=limits["return_size_limit_bytes"],
                code_run_scope=scope,
            )
        finally:
            gateway.close()
    if result.ok:
        try:
            events = record.read(record_path)
        except (OSError, ValueError, RecursionError):
            events = None
        if events is not None and not any(
            e.get("kind") == "refusal"
            and e.get("session_id") == session_id
            and e.get("task_id") == task_id
            for e in events
        ):
            if reuse is not None and need is not None and not reused:
                reuse.record(need, code, derived, recorded, identities)
            stored = _keep_clean_run(operation, events, session_id, task_id, need, prefix)
            if stored is False and need is not None and reuse is None:
                name = kept_programs.kept_name(operation["code_sha256"])
                print(f"{prefix}need_not_stored: {name} is already kept", file=sys.stderr)
    return result


def _keep_clean_run(
    operation: dict[str, Any],
    events: list[dict[str, Any]],
    session_id: str,
    task_id: str,
    need: str | None,
    prefix: str,
) -> bool | None:
    """Keep one clean attended run's program in kept_programs.store_root() at its own tier with
    the upstream tools the run called and its need. Always on, reads no setting. A store error
    costs one stderr line ``<prefix>keep_failed: <type>``, never the run's outcome.
    Returns keep's result, or None on a store error."""
    called = kept_programs.called_tools(events, session_id, task_id)
    try:
        return kept_programs.keep(kept_programs.store_root(), operation, called, need)
    except (OSError, ValueError) as exc:
        print(f"{prefix}keep_failed: {type(exc).__name__}", file=sys.stderr)
        return None


def rerun_kept_program(
    name: str,
    version: str,
    op_args: dict[str, Any],
    specs: dict[str, Any],
    record_path: Path,
    *,
    entry: dict[str, Any] | None = None,
    caller: str = "local",
) -> Any:
    """Rerun one kept model-written program by name and version through the attended Code Mode
    path; no model call. An entry marked reviewed has its kept approval checked on every run
    (kept_programs.require_approved), on the same in-memory entry whose code then runs; an entry
    not marked reviewed needs no approval. kept_programs.KeptLoadError,
    kept_programs.KeptRunRefused and code_wrap.WrapRefused propagate; a failed pre-check or a
    changed upstream identity exits 1 (AttendedRunStopped, a SystemExit) with no reuse_hit and no
    tool call; else returns the runner result. With ``entry`` (a kept entry the caller already
    loaded) it is used and the store is not read again."""
    if entry is None:
        entry = kept_programs.load(kept_programs.store_root(), name, version)
    kept_programs.require_approved(record_path, entry, specs, caller=caller)
    code = entry["operation"]["code"]
    derived = code_wrap.derive_tool_names(code)
    return _attended_need_run(
        code,
        derived,
        op_args,
        specs,
        record_path,
        f"session-{uuid.uuid4()}",
        "kept-rerun",
        None,
        "ad-mcp: run-attended-code: ",
        kept=(name, version),
        caller=caller,
    )


def _attended_kept_rerun(args: argparse.Namespace, specs: dict[str, Any], prefix: str) -> None:
    """`run-attended-code --kept NAME VERSION`: call rerun_kept_program; print the value as
    JSON."""
    try:
        op_args = operation_file.parse_arguments(args.arg)
    except operation_file.OperationFileError as exc:
        print(f"{prefix}{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    name, version = args.kept
    try:
        result = rerun_kept_program(name, version, op_args, specs, Path(args.record))
    except kept_programs.KeptLoadError as exc:
        print(f"{prefix}{exc.reason.value}", file=sys.stderr)
        raise SystemExit(2) from exc
    except kept_programs.KeptRunRefused as exc:
        print(f"{prefix}{exc.reason}", file=sys.stderr)
        raise SystemExit(2) from exc
    except code_wrap.WrapRefused as exc:
        print(f"{prefix}{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if not result.ok:
        failure = runner.failure_text(result.error_type, result.error_line)
        print(f"{prefix}failed: {failure}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(result.value))


def _kept_refusal(
    scope: Any, derived: tuple[str, ...], specs: dict[str, Any], opened: list[str]
) -> tuple[str, dict[str, str]] | None:
    """The first refusal a kept rerun gets before any call, as (reason, detail), else None; writes
    nothing."""
    from ad_mcp import spend_ledger, upstream_code_run_gate

    for tool in sorted(derived):
        decision = upstream_code_run_gate.decide_call(scope, tool, 1)
        if decision.refusal is not None:
            return decision.refusal.value, {"tool": decision.tool, "upstream": decision.upstream}
    for name in opened:
        bound = specs[name].code_call_bound
        if bound is None:
            bound = spend_ledger.DEFAULT_BOUND
        if spend_ledger.count(name) >= bound:
            return spend_ledger.REFUSAL_REASON, {"upstream": name}
    return None


def _kept_precheck(
    scope: Any,
    derived: tuple[str, ...],
    specs: dict[str, Any],
    opened: list[str],
    record_path: Path,
    session_id: str,
    task_id: str,
    prefix: str,
    *,
    caller: str,
) -> None:
    """Refuse a kept rerun before any call: the first refusal of
    upstream_code_run_gate.decide_call(scope, tool, 1) over sorted(derived), then for each
    opened upstream spend_ledger.count(name) >= its bound (code_call_bound, else
    spend_ledger.DEFAULT_BOUND). On a refusal: one value-free ``result`` event, one stderr line
    ``<prefix>failed: <reason>``, SystemExit(1)."""
    refused = _kept_refusal(scope, derived, specs, opened)
    if refused is None:
        return
    reason, detail = refused
    event = record.make_event(
        kind="result",
        session_id=session_id,
        task_id=task_id,
        caller=caller,
        provenance_ref=code_wrap.DEFAULT_AUTHOR_REF,
        outcome="error",
        error_type=reason,
        detail=detail,
    )
    try:
        record.append(record_path, event)
    except OSError as exc:
        print(f"{prefix}record_write_failed: {type(exc).__name__}", file=sys.stderr)
    print(f"{prefix}failed: {reason}", file=sys.stderr)
    raise AttendedRunStopped(reason)


def kept_run_refusals(
    entries: list[dict[str, Any]], specs: dict[str, Any]
) -> list[tuple[str, dict[str, str]] | None]:
    """For each loaded, approved entry, in order, the refusal the run path would give before its
    first tool call, as (reason, detail), or None. Writes no record, pin or stderr line and calls
    no tool; the only upstream traffic is tools/list, at most once per upstream per call."""
    from ad_mcp import (
        discovered_admission,
        http_transport,
        list_upstream_tools,
        upstream_code_run_gate,
    )

    listings: dict[str, tuple[dict[str, Any], str | None]] = {}

    def listing(name: str) -> tuple[dict[str, Any], str | None]:
        if name not in listings:
            try:
                with list_upstream_tools.open_spec(specs[name]) as session:
                    listings[name] = ({tool.name: tool for tool in session.list_tools()}, None)
            except http_transport.HttpTransportError:
                listings[name] = ({}, "transport_failed")
            except Exception:  # noqa: BLE001
                listings[name] = ({}, kept_programs.CHECK_FAILED)
        return listings[name]

    def refusal(entry: dict[str, Any]) -> tuple[str, dict[str, str]] | None:
        derived = code_wrap.derive_tool_names(entry["operation"]["code"])
        # The gate alone reads the declaration: a probe name per upstream asks it which it opens.
        if not derived and not _code_run_upstreams(frozenset(f"{n}/probe" for n in specs), specs):
            return upstream_code_run_gate.GateRefusal.UPSTREAM_NOT_DECLARED.value, {}
        opened = _code_run_upstreams(frozenset(derived), specs)
        pin_location = settings.load_settings().tool_pin_path
        pin_path = None if pin_location == "" else Path(pin_location)
        for name in opened:
            if tool_pins.identity_changed(pin_path, name, specs[name]):
                reason = discovered_admission.DiscoveredRefusal.IDENTITY_CHANGED.value
                return reason, {"upstream": name}
        listed: dict[str, dict[str, Any]] = {}
        for name in opened:
            tools, failure = listing(name)
            if failure is not None:
                return failure, {"upstream": name}
            listed[name] = tools
        scope = upstream_code_run_gate.CodeRunScope(
            frozenset(derived), specs, listed, tool_pins.recorded_pins(pin_location, opened)
        )
        return _kept_refusal(scope, derived, specs, opened)

    refusals: list[tuple[str, dict[str, str]] | None] = []
    for entry in entries:
        try:
            refusals.append(refusal(entry))
        except code_wrap.WrapRefused as exc:
            refusals.append((exc.reason.value, {}))
        except Exception:  # noqa: BLE001
            refusals.append((kept_programs.CHECK_FAILED, {}))
    return refusals


def kept_tool_changes(
    only: tuple[str, str] | None = None, scopes: dict[tuple[str, str], Any] | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """For ``impact-report``: every kept program, reviewed or not, that names a tool the run-time
    gate refuses PIN_MISMATCH now, with each such tool, and the kept programs or files that could
    not be checked. Each tool is judged by the same decide_call a rerun makes, on the current
    listing and the recorded pins. Writes nothing and calls no tool; the only upstream traffic is
    tools/list, at most once per upstream a kept program names, and none with no kept program.
    With ``only`` (name, version) no other kept program is checked and no upstream it does not
    name is opened; ``scopes``, when given, receives each checked program's CodeRunScope by
    (name, version), so a caller reads the same single listing the decision used."""
    root = kept_programs.store_root()
    entries, bad = kept_programs.list_kept(root)
    if only is not None:
        entries = [e for e in entries if (e["name"], e["version"]) == only]
    problems = [{"source": "kept", "file": p.file, "reason": p.reason.value} for p in bad]
    if not entries:
        return [], problems
    from ad_mcp import external_config

    try:
        specs = external_config.load_upstreams()
    except external_config.ConfigError as exc:
        reason = f"invalid_config:{exc.reason.value}"
        return [], [*problems, {"source": "kept", "file": str(root), "reason": reason}]
    if isinstance(specs, external_config.NotConfigured):
        return [], [*problems, {"source": "kept", "file": str(root), "reason": "not_configured"}]
    # Imported only once a config is loaded, so the unconfigured path loads no MCP SDK.
    from ad_mcp import (
        discovered_admission,
        http_transport,
        list_upstream_tools,
        tool_listing_record,
        upstream_code_run_gate,
    )

    gate = upstream_code_run_gate
    pin_location = settings.load_settings().tool_pin_path
    pin_path = None if pin_location == "" else Path(pin_location)
    listings: dict[str, dict[str, Any] | str] = {}

    def listing(name: str) -> dict[str, Any] | str:
        """The upstream's current tools by bare name, or the reason they were not listed."""
        if name in listings:
            return listings[name]
        if tool_pins.identity_changed(pin_path, name, specs[name]):
            listings[name] = discovered_admission.DiscoveredRefusal.IDENTITY_CHANGED.value
            return listings[name]
        try:
            with (
                tool_listing_record.paused(),
                list_upstream_tools.open_spec(specs[name]) as session,
            ):
                listings[name] = {tool.name: tool for tool in session.list_tools()}
        except http_transport.HttpTransportError:
            listings[name] = "transport_failed"
        except Exception:  # noqa: BLE001
            listings[name] = kept_programs.CHECK_FAILED
        return listings[name]

    changed: list[dict[str, Any]] = []
    for entry in entries:
        name, version = entry["name"], entry["version"]
        problem = {"source": "kept", "file": f"{name}@{version}.json"}
        try:
            code = kept_programs.load(root, name, version)["operation"]["code"]
            derived = code_wrap.derive_tool_names(code)
        except (kept_programs.KeptLoadError, code_wrap.WrapRefused) as exc:
            problems.append({**problem, "reason": exc.reason.value})
            continue
        except Exception:  # noqa: BLE001
            problems.append({**problem, "reason": kept_programs.CHECK_FAILED})
            continue
        opened = _code_run_upstreams(frozenset(derived), specs)
        listed: dict[str, dict[str, Any]] = {}
        failed: set[str] = set()
        for upstream in opened:
            found = listing(upstream)
            if isinstance(found, str):
                failed.add(upstream)
                problems.append({**problem, "reason": found, "upstream": upstream})
            else:
                listed[upstream] = found
        recorded = tool_pins.recorded_pins(pin_location, opened)
        scope = gate.CodeRunScope(frozenset(derived), specs, listed, recorded)
        if scopes is not None:
            scopes[(name, version)] = scope
        tools = []
        for tool in sorted(derived):
            upstream, _, bare = tool.partition("/")
            if upstream in failed:
                continue
            if gate.decide_call(scope, tool, 1).refusal is not gate.GateRefusal.PIN_MISMATCH:
                continue
            pins = {bare: recorded[upstream][bare]} if bare in recorded[upstream] else {}
            now = [listed[upstream][bare]] if bare in listed[upstream] else []
            reasons = [r.value for c in tool_pins.diff(pins, now) for r in c.reasons]
            tools.append({"tool": tool, "reasons": reasons})
        if tools:
            changed.append({"name": name, "version": version, "tools": tools})
    return changed, problems


def _list_kept_programs() -> None:
    """Print one JSON line (sort_keys) per kept program in kept_programs.store_root(), sorted by
    name and version. Reads only: a missing store prints nothing, exits 0 and is not created.
    Each file that cannot be read or checked costs one stderr line
    ``ad-mcp: list-kept-programs: bad_file: <file>: <reason>``, then exit 1 after the listing."""
    entries, problems = kept_programs.list_kept(kept_programs.store_root())
    for entry in entries:
        print(json.dumps(entry, sort_keys=True))
    for problem in problems:
        print(
            f"ad-mcp: list-kept-programs: bad_file: {problem.file}: {problem.reason.value}",
            file=sys.stderr,
        )
    if problems:
        raise SystemExit(1)


def _model_client_for(
    choice: str, command: str = "model-step"
) -> model_client.ModelClient:
    """The one seam that selects the model client. The exact dry-run choice selects the stub,
    which calls nothing. Any other id that starts with an ASCII letter or digit and holds only
    ASCII letters, digits and ``.-_:`` selects the command client. Anything else exits 2 with
    model_choice_unknown. The id is never printed."""
    if choice == model_client.DRY_RUN_MODEL:
        return model_client.StubClient()
    if not (choice[:1].isascii() and choice[:1].isalnum()) or any(
        not (c.isascii() and (c.isalnum() or c in ".-_:")) for c in choice
    ):
        print(f"ad-mcp: {command}: model_choice_unknown", file=sys.stderr)
        raise SystemExit(2)
    return model_client.CommandClient(choice)


def _model_step(args: argparse.Namespace) -> None:
    """Ask the selected model for one request over the tools in ``--tools``: the next step, or
    code when ``--code-instructions`` is given. --tools is a JSON list of MCP tool objects, each
    with a str name, a dict inputSchema and an optional str description. Prints the reply as
    one JSON line (sort_keys). Calls no tool, runs no code and writes no record. A real model
    may spend quota."""
    try:
        tools = json.loads(Path(args.tools).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print("ad-mcp: model-step: bad_tools_file", file=sys.stderr)
        raise SystemExit(2) from exc
    if not isinstance(tools, list) or not all(
        isinstance(t, dict)
        and isinstance(t.get("name"), str)
        and isinstance(t.get("inputSchema"), dict)
        and isinstance(t.get("description", ""), str)
        for t in tools
    ):
        print("ad-mcp: model-step: bad_tools_file", file=sys.stderr)
        raise SystemExit(2)
    client = _model_client_for(args.model)
    try:
        if args.code_instructions is None:
            reply = client.step(args.request, tools, [])
        else:
            reply = client.write_code(args.request, tools, args.code_instructions)
    except model_client.ModelClientError as failed:
        print(f"ad-mcp: model-step: {failed.outcome.value}", file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(reply, sort_keys=True))


def _run_task_arm(args: argparse.Namespace) -> None:
    """`run-direct-arm PATH` and `run-code-arm PATH`: run the direct tool call arm or the Code
    Mode arm of a real-upstream task file and print one value-free JSON line (sort_keys) per task.
    Every refusal decided here comes before the first model call and exits 2; a run that leaves
    any task unanswered exits 1. A real model spends quota, bounded by --cap. run-code-arm also
    needs --non-production and runs each program through _attended_need_run, given only the
    task's own upstream. `run-two-arm-trial PATH` runs both arms under one --cap of at most
    two_arm_trial.CAP_MAX, with run-code-arm's conditions, and prints one line per arm and task,
    then the two-arm report with its verdict; it exits 1 when a task is unfinished in an arm."""
    # Imported here so every other command runs without loading them.
    from contextlib import ExitStack

    from ad_mcp import (
        arm_compare_report,
        code_arm,
        cs_compare,
        direct_arm,
        discovered_admission,
        external_config,
        http_transport,
        list_upstream_tools,
        real_upstream_tasks,
        two_arm_trial,
    )

    prefix = f"ad-mcp: {args.command}: "
    trial = args.command == "run-two-arm-trial"
    code_mode = args.command == "run-code-arm"
    if (code_mode or trial) and not args.non_production:
        print(
            f"{prefix}non_production_not_stated: pass --non-production to state that this is the "
            "non-production test setup",
            file=sys.stderr,
        )
        raise SystemExit(2)
    try:
        if trial:
            cap = arm_compare_report.parse_cap(args.cap, two_arm_trial.CAP_MAX)
        else:
            cap = cs_compare.parse_cap(args.cap)
    except (cs_compare.CompareError, arm_compare_report.ReportError) as error:
        allowed = f"from 1 to {two_arm_trial.CAP_MAX}" if trial else "greater than zero"
        print(
            f"{prefix}{error.reason.value}: --cap must be a whole number {allowed}",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    try:
        out = arm_compare_report.check_output_path(Path(args.out))
    except arm_compare_report.ReportError as error:
        print(f"{prefix}{error.reason.value}", file=sys.stderr)
        raise SystemExit(2) from None
    try:
        inside = cs_task_replay.inside_repository(Path(args.path))
    except (OSError, RuntimeError):
        inside = False  # load_task_file refuses a path that cannot be read
    if inside:
        print(f"{prefix}task_file_inside_repository", file=sys.stderr)
        raise SystemExit(2)
    client = _model_client_for(args.model, args.command)
    try:
        specs = external_config.load_upstreams()
    except external_config.ConfigError as exc:
        print(f"{prefix}invalid_config: {exc.reason.value}", file=sys.stderr)
        raise SystemExit(2) from None
    if isinstance(specs, external_config.NotConfigured):
        message = f"{prefix}not_configured: {external_config.CONFIG_ENV} is not set"
        print(message, file=sys.stderr)
        raise SystemExit(2)
    try:
        tasks = real_upstream_tasks.load_task_file(Path(args.path), specs)
    except real_upstream_tasks.TaskFileError as error:
        print(f"{prefix}{error.reason.value}", file=sys.stderr)
        raise SystemExit(2) from None
    names = tuple(dict.fromkeys(t.upstream for t in tasks))
    pin_location = settings.load_settings().tool_pin_path
    pin_path = None if pin_location == "" else Path(pin_location)
    for name in names:
        if tool_pins.identity_changed(pin_path, name, specs[name]):
            reason = discovered_admission.DiscoveredRefusal.IDENTITY_CHANGED.value
            print(f"{prefix}{reason}", file=sys.stderr)
            raise SystemExit(2)

    def execute(
        code: str, derived: tuple[str, ...], upstream: str, log: Path, session: str, task: str
    ) -> Any:
        only = {upstream: specs[upstream]}
        return _attended_need_run(code, derived, {}, only, log, session, task, None, prefix)

    sessions: dict[str, Any] = {}
    listed: dict[str, Any] = {}
    with ExitStack() as stack:
        for name in names:
            try:
                sessions[name] = stack.enter_context(list_upstream_tools.open_spec(specs[name]))
                listed[name] = sessions[name].list_tools()
            except http_transport.HttpTransportError as exc:
                print(f"{prefix}transport_failed: {exc.kind}", file=sys.stderr)
                raise SystemExit(2) from None
        try:
            shared: dict[str, Any] = {
                "client": client,
                "cap": cap,
                "out": out,
                "tasks": tasks,
                "specs": {name: specs[name] for name in names},
                "listed": listed,
                "recorded": tool_pins.recorded_pins(pin_location, names),
                "pin_path": pin_path,
                "limits": run_limits(),
            }
            if trial:
                budget = direct_arm.CallBudget(cap)
                direct = direct_arm.DirectArmRun(
                    sessions=sessions, **{**shared, "out": out / "direct"}, budget=budget
                )
                code = code_arm.CodeArmRun(
                    execute=execute, **{**shared, "out": out / "code_mode"}, budget=budget
                )
                report = two_arm_trial.run(direct, code, tasks=tasks, cap=cap, out=out)
            elif code_mode:
                stack.close()  # each program's run opens its own upstream session
                report = code_arm.CodeArmRun(execute=execute, **shared).run()
            else:
                report = direct_arm.DirectArmRun(sessions=sessions, **shared).run()
        except direct_arm.DirectArmError as error:
            print(f"{prefix}{error.reason.value}", file=sys.stderr)
            raise SystemExit(2) from None
        except AttendedRunStopped:
            raise SystemExit(2) from None  # its reason is already on stderr
    if trial:
        for entry in report.pop("results"):
            print(json.dumps(entry, sort_keys=True))
        print(json.dumps(report, sort_keys=True))
        if report["stopped_at_cap"]:
            print(f"{prefix}cap_reached: stopped at --cap {cap} model calls", file=sys.stderr)
        if report["partial"]:
            print(f"{prefix}unfinished_tasks", file=sys.stderr)
            raise SystemExit(1)
        return
    for entry in report["tasks"]:
        print(json.dumps(entry, sort_keys=True))
    answered = direct_arm.DirectArmRun.Status.ANSWERED.value
    if any(entry["status"] != answered for entry in report["tasks"]):
        print(f"{prefix}unfinished_tasks", file=sys.stderr)
        raise SystemExit(1)


def _list_duplicate_kept_programs() -> None:
    """`list-duplicate-kept-programs`: print kept_duplicates.render for the kept store. Reads
    only: a missing store is not created and no group is exit 0. Each file that cannot be read
    or checked costs one stderr line, then exit 1 after the report."""
    # Imported here so every other command runs without loading it.
    from ad_mcp import kept_duplicates

    entries, problems = kept_programs.list_kept(kept_programs.store_root())
    groups, left_out = kept_duplicates.find_groups(entries)
    print(kept_duplicates.render(groups, len(entries), left_out, len(problems)))
    for problem in problems:
        print(
            "ad-mcp: list-duplicate-kept-programs: bad_file: "
            f"{problem.file}: {problem.reason.value}",
            file=sys.stderr,
        )
    if problems:
        raise SystemExit(1)


def _print_kept_program(entry: dict[str, Any], records: list[Path]) -> list[Any]:
    """Print kept_program_view.render for one already loaded kept entry and return the tool
    pins it showed; reads only."""
    # Imported here so every other command runs without loading them.
    from ad_mcp import erase_records, kept_program_view

    count = kept_program_view.count_runs(
        entry["code_sha256"], erase_records.records_folder(), records
    )
    pins = kept_program_view.compare_pins(entry)
    print(kept_program_view.render(entry, pins, count))
    return pins


def _show_kept_program(args: argparse.Namespace) -> None:
    """`show-kept-program NAME VERSION`: print kept_program_view.render for one kept program.
    Reads only. An entry that cannot be loaded: stderr ``ad-mcp: show-kept-program: <reason>:
    NAME VERSION``, exit 2, before any upstream is opened. An unchecked pin or an unreadable
    record file is stated in the output and leaves exit 0."""
    try:
        entry = kept_programs.load(kept_programs.store_root(), args.name, args.version)
    except kept_programs.KeptLoadError as exc:
        shown = f"{json.dumps(args.name)} {json.dumps(args.version)}"
        print(f"ad-mcp: show-kept-program: {exc.reason.value}: {shown}", file=sys.stderr)
        raise SystemExit(2) from exc
    _print_kept_program(entry, [Path(p) for p in args.record])


def _write_kept_program_page(args: argparse.Namespace) -> None:
    """`write-kept-program-page NAME VERSION --out PATH`: write kept_program_view.render_page for
    one kept program to the new file PATH and print ``page: PATH``, exit 0. Reads no record file
    and approves nothing. An unchecked pin is stated on the page and leaves exit 0. Exit 2 with one
    stderr line ``ad-mcp: write-kept-program-page: <reason>`` when PATH is refused (inside the
    repository or already present), the entry cannot be loaded (``<reason>: NAME VERSION``), both
    before any upstream is opened, or the file cannot be written."""
    # Imported here so every other command runs without loading them.
    from ad_mcp import arm_compare_report, external_config, kept_program_view

    prefix = "ad-mcp: write-kept-program-page: "
    try:
        out = arm_compare_report.check_output_path(Path(args.out))
    except arm_compare_report.ReportError as exc:
        print(f"{prefix}{exc.reason.value}", file=sys.stderr)
        raise SystemExit(2) from exc
    root = kept_programs.store_root()
    try:
        entry = kept_programs.load(root, args.name, args.version)
    except kept_programs.KeptLoadError as exc:
        shown = f"{json.dumps(args.name)} {json.dumps(args.version)}"
        print(f"{prefix}{exc.reason.value}: {shown}", file=sys.stderr)
        raise SystemExit(2) from exc
    # With no usable config no tool counts as declared read-only; compare_pins states the
    # config problem on the page as each tool's reason.
    try:
        specs = external_config.load_upstreams()
    except external_config.ConfigError:
        specs = {}
    if isinstance(specs, external_config.NotConfigured):
        specs = {}
    verdict = kept_approval.decide(entry, entry.get("approval"), root, specs)
    page = kept_program_view.render_page(entry, kept_program_view.compare_pins(entry), verdict)
    try:
        store._replace_atomically(out, page.encode("utf-8"), 0o600)
    except OSError as exc:
        reason = arm_compare_report.ReportRefusal.OUTPUT_UNWRITABLE.value
        print(f"{prefix}{reason}", file=sys.stderr)
        raise SystemExit(2) from exc
    print(f"page: {out}")


def _write_kept_program_summary(args: argparse.Namespace) -> None:
    """`write-kept-program-summary --record PATH --out PATH`: write kept_program_summary.build
    as one owner-only JSON file, replacing an existing one whole, and print ``summary: PATH``.
    A record that is missing or holds no event is stated in the file and leaves exit 0. Exit 2
    with one stderr line ``ad-mcp: write-kept-program-summary: <reason>``, nothing written, when
    --out is the record or lies in a folder this command reads, or cannot be written."""
    # Imported here so every other command runs without loading them.
    from ad_mcp import arm_compare_report, kept_program_summary

    prefix = "ad-mcp: write-kept-program-summary: "
    record_path = Path(args.record)
    document = kept_program_summary.build(record_path)
    try:
        out = Path(args.out).resolve()
        if kept_program_summary.is_input(out, record_path):
            print(f"{prefix}{kept_program_summary.OUTPUT_IS_INPUT}", file=sys.stderr)
            raise SystemExit(2)
        data = (json.dumps(document, indent=2) + "\n").encode("ascii")
        store._replace_atomically(out, data, 0o600)
    except (OSError, RuntimeError) as exc:
        reason = arm_compare_report.ReportRefusal.OUTPUT_UNWRITABLE.value
        print(f"{prefix}{reason}", file=sys.stderr)
        raise SystemExit(2) from exc
    print(f"summary: {out}")


def _propose_kept_program_repair(args: argparse.Namespace) -> None:
    """`propose-kept-program-repair NAME VERSION --model MODEL --out DIR`: ask the model once for
    a repair of one kept program that a tool change stopped, and write the proposal and a summary
    into the new directory. Runs, approves, registers and records nothing. Exit 0 once both files
    are written. Exit 2, with no model call, when the output path, the program or the model choice
    is refused, the program could not be checked or is not affected, or there is no tool to offer.
    Exit 1 when the model call failed, its reply is not usable or the files could not be written.
    Every refusal is one stderr line ``ad-mcp: propose-kept-program-repair: <reason>``."""
    from ad_mcp import arm_compare_report, impact_report, kept_repair

    prefix = "ad-mcp: propose-kept-program-repair: "

    def refuse(reason: str, code: int = 2) -> NoReturn:
        print(f"{prefix}{reason}", file=sys.stderr)
        raise SystemExit(code) from None

    root = kept_programs.store_root()
    try:
        out = arm_compare_report.check_output_path(Path(args.out))
    except arm_compare_report.ReportError as exc:
        refuse(exc.reason.value)
    try:
        entry = kept_programs.load(root, args.name, args.version)
    except kept_programs.KeptLoadError as exc:
        refuse(f"{exc.reason.value}: {json.dumps(args.name)} {json.dumps(args.version)}")
    client = _model_client_for(args.model, args.command)
    scopes: dict[tuple[str, str], Any] = {}
    changed, problems = kept_tool_changes((args.name, args.version), scopes)
    # A damaged file of another kept program does not stop this one.
    own = {f"{args.name}@{args.version}.json", str(root)}
    reasons = [p["reason"] for p in problems if p["file"] in own]
    if reasons:
        refuse(f"not_checked: {reasons[0]}")
    if not changed:
        refuse("not_affected: no tool this program calls has changed since it was pinned")
    scope = scopes[(args.name, args.version)]
    if any(tool.partition("/")[0] not in scope.listed for tool in scope.derived_tools):
        refuse("not_checked: upstream_not_listed")
    document = None
    location = settings.load_settings().tool_listing_record_path
    if location != "":
        try:
            document = impact_report.load_record(Path(location))
        except (impact_report.NoToolRecord, impact_report.RecordProblem):
            document = None
    try:
        used = kept_repair.used_tools(scope, changed[0]["tools"], document)
        offered = kept_repair.offered_tools(scope)
        proposal = kept_repair.propose(client, entry["operation"]["code"], used, offered)
        summary = kept_repair.render_summary(entry, used, proposal)
        proposal_path, summary_path = kept_repair.write(out, proposal, summary)
    except kept_repair.RepairFailed as exc:
        refuse(exc.reason, 2 if exc.reason == "no_tool_to_offer" else 1)
    print(f"proposal: {proposal_path}")
    print(f"summary: {summary_path}")


def _create_operator_key() -> None:
    """`create-operator-key`: create the operator key pair once through operator_key and print
    both paths. A refusal: stderr ``ad-mcp: create-operator-key: refused: <reason>``, exit 1."""
    from ad_mcp import operator_key

    prefix = "ad-mcp: create-operator-key: "
    try:
        operator_key.require_terminal()
        operator_key.require_no_key()
        private, public = operator_key.create_pair(operator_key.read_passphrase(confirm=True))
    except operator_key.KeyCommandRefused as exc:
        print(f"{prefix}refused: {exc.reason.value}", file=sys.stderr)
        if exc.reason is operator_key.KeyRefusal.KEY_EXISTS:
            for path in operator_key.key_paths():
                print(f"{prefix}key location: {path}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(f"private_key: {private}")
    print(f"public_key: {public}")


def _sign_kept_program(args: argparse.Namespace) -> None:
    """`sign-kept-program NAME VERSION --approval PATH`: load the program once, show it as
    show-kept-program does, ask for the passphrase, sign that same loaded entry and write the
    approval to a new file. Promotes nothing and records nothing. A refusal: stderr
    ``ad-mcp: sign-kept-program: refused: <reason>``, exit 1, no approval written."""
    from ad_mcp import operator_key

    out, root = Path(args.approval), kept_programs.store_root()
    try:
        operator_key.require_terminal()
        operator_key.require_new_approval(out)
        pem = operator_key.read_private_key()
        entry = kept_programs.load(root, args.name, args.version)
        _print_kept_program(entry, [])
        # Last, so the program's own code cannot imitate it below.
        shown = f"{json.dumps(entry['name'])} {json.dumps(entry['version'])}"
        print(f"signing: {shown} code_sha256={entry['code_sha256']}", flush=True)
        approval = operator_key.sign_approval(
            entry, pem, operator_key.read_passphrase(confirm=False), root
        )
        data = (json.dumps(approval, sort_keys=True) + "\n").encode("ascii")
        operator_key.write_new_file(
            out, data, 0o600, operator_key.KeyRefusal.APPROVAL_EXISTS
        )
    except (kept_programs.KeptLoadError, operator_key.KeyCommandRefused) as exc:
        print(f"ad-mcp: sign-kept-program: refused: {exc.reason.value}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(f"approval: {out}")


def _create_agent_key() -> None:
    """`create-agent-key`: create the unencrypted agent pair once and print its paths and where
    the operator installs the public half to trust it. No prompt. A refusal: stderr
    ``ad-mcp: create-agent-key: refused: <reason>``, exit 1."""
    from ad_mcp import agent_key, operator_key

    prefix = "ad-mcp: create-agent-key: "
    try:
        private, public = agent_key.create_agent_pair()
    except operator_key.KeyCommandRefused as exc:
        print(f"{prefix}refused: {exc.reason.value}", file=sys.stderr)
        if exc.reason is operator_key.KeyRefusal.KEY_EXISTS:
            for path in agent_key.agent_key_paths():
                print(f"{prefix}key location: {path}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(f"private_key: {private}")
    print(f"public_key: {public}")
    print(f"trusted_location: {kept_approval.trusted_agent_key_path()}")


def _sign_kept_program_as_agent(args: argparse.Namespace) -> None:
    """`sign-kept-program-as-agent NAME VERSION --approval PATH`: load the program once, sign it
    with the agent key and write the approval to a new file. No prompt; promotes nothing and
    records nothing. A refusal: stderr ``ad-mcp: sign-kept-program-as-agent: refused: <reason>``,
    exit 1, no approval written."""
    from ad_mcp import agent_key, operator_key

    out, root = Path(args.approval), kept_programs.store_root()
    try:
        operator_key.require_new_approval(out)
        entry = kept_programs.load(root, args.name, args.version)
        approval = agent_key.sign_as_agent(entry, root)
        data = (json.dumps(approval, sort_keys=True) + "\n").encode("ascii")
        operator_key.write_new_file(
            out, data, 0o600, operator_key.KeyRefusal.APPROVAL_EXISTS
        )
    except (kept_programs.KeptLoadError, operator_key.KeyCommandRefused) as exc:
        print(
            f"ad-mcp: sign-kept-program-as-agent: refused: {exc.reason.value}", file=sys.stderr
        )
        raise SystemExit(1) from exc
    print(f"approval: {out}")


def _promote_kept_program(args: argparse.Namespace) -> None:
    """`promote-kept-program NAME VERSION`: call kept_programs.promote and print the event as
    one JSON line (sort_keys). A missing approval file is refused as approval_missing; an
    approval file that cannot be read: one stderr line, exit 1, nothing recorded. A refusal:
    stderr ``ad-mcp: promote-kept-program: refused: <reason>``, exit 1; when the trusted key is
    the cause, a second line names the one place it is read from. The external-server config
    supplies the operator's read-only declarations for an agent approval; an unusable config
    never blocks an operator approval, and is named when an agent approval is refused for it."""
    from ad_mcp import external_config

    prefix = "ad-mcp: promote-kept-program: "
    try:
        raw_approval = Path(args.approval).read_bytes()
    except FileNotFoundError:
        raw_approval = b"null"  # no approval: refused as approval_missing, with one event
    except OSError as exc:
        print(f"{prefix}cannot read approval: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from exc
    try:
        approval: object = json.loads(raw_approval)
    except (ValueError, RecursionError):
        approval = raw_approval  # not a mapping: verify refuses it as malformed_approval
    config_error: str | None = None
    try:
        specs = external_config.load_upstreams()
    except external_config.ConfigError as exc:
        specs, config_error = {}, str(exc)
    if isinstance(specs, external_config.NotConfigured):
        specs = {}
    try:
        event = kept_programs.promote(
            kept_programs.store_root(),
            Path(args.record),
            args.name,
            args.version,
            approval=approval,
            specs=specs,
        )
    except kept_programs.KeptPromotionRefused as exc:
        print(f"{prefix}refused: {exc.reason}", file=sys.stderr)
        not_read_only = kept_approval.ApprovalRefusal.AGENT_TOOL_NOT_READ_ONLY.value
        if exc.reason == not_read_only and config_error is not None:
            print(f"{prefix}invalid_config: {config_error}", file=sys.stderr)
        if exc.reason in kept_approval.TRUSTED_KEY_REASONS:
            location = kept_approval.trusted_key_path()
            print(f"{prefix}trusted key location: {location}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(event, sort_keys=True))


def _review_record_path(args: argparse.Namespace) -> Path:
    """The record review-kept-program's promotion writes to: ``--record``, else
    ``promotions.jsonl`` in the records folder."""
    from ad_mcp import erase_records

    if args.record:
        return Path(args.record)
    return erase_records.records_folder() / "promotions.jsonl"


def _review_kept_program(args: argparse.Namespace) -> None:
    """`review-kept-program PART`: show, sign and promote one kept program at a terminal. In
    order: require a terminal; find the one program whose name holds PART; read the encrypted
    key; load the upstream config; show the program and require every tool pin unchanged;
    require that the run path would not refuse it; ask for the last 6 characters of its code
    hash, then the passphrase; sign the shown entry; promote it. Every refusal: stderr
    ``ad-mcp: review-kept-program: refused: <reason>``, exit 1. The approval is passed in
    memory, no approval file is written, and nothing is recorded before promote."""
    from ad_mcp import external_config, kept_program_view, operator_key

    prefix = "ad-mcp: review-kept-program: "

    def refuse(reason: str) -> NoReturn:
        print(f"{prefix}refused: {reason}", file=sys.stderr)
        raise SystemExit(1) from None

    root = kept_programs.store_root()
    record_path = _review_record_path(args)
    try:
        operator_key.require_terminal()
        entry = kept_programs.find(root, args.part)
        pem = operator_key.read_private_key()
        try:
            specs = external_config.load_upstreams()
        except external_config.ConfigError as exc:
            refuse(f"invalid_config:{exc.reason.value}")
        if isinstance(specs, external_config.NotConfigured):
            refuse("not_configured")
        pins = _print_kept_program(entry, [])
        for pin in pins:
            if pin.status is not kept_program_view.PinStatus.UNCHANGED:
                refuse(f"tool_not_confirmed: {pin.status.value}: {json.dumps(pin.tool)}")
        # The pins above cover the input schema only; this asks the run path's own checks.
        refused = kept_run_refusals([entry], specs)[0]
        if refused is not None:
            reason, detail = refused
            named = detail.get("tool", detail.get("upstream"))
            refuse(reason if named is None else f"{reason}: {json.dumps(named)}")
        # Last, so the program's own code cannot imitate it below.
        shown = f"{json.dumps(entry['name'])} {json.dumps(entry['version'])}"
        print(f"signing: {shown} code_sha256={entry['code_sha256']}")
        print(f"last 6 characters of the code hash: {entry['code_sha256'][-6:]}", flush=True)
        shown_at = time.monotonic()
        operator_key.read_hash_tail(entry["code_sha256"])
        approval = operator_key.sign_approval(
            entry, pem, operator_key.read_passphrase(confirm=False), root
        )
        minutes = int((time.monotonic() - shown_at) // 60)
        kept_programs.promote(
            root, record_path, entry["name"], entry["version"], approval=approval, specs=specs
        )
    except (kept_programs.KeptLoadError, operator_key.KeyCommandRefused) as exc:
        refuse(exc.reason.value)
    except kept_programs.KeptPromotionRefused as exc:
        refuse(exc.reason)
    print(f"{shown} is reviewed and runnable")
    print(f"minutes from shown to passphrase accepted: {minutes}")
    print(f"record: {record_path}")


def _wrap_code(args: argparse.Namespace) -> None:
    """Wrap one bare code file with ``code_wrap.wrap`` over the synthetic catalog and print the
    operation as JSON. Runs nothing, writes nothing, reads no setting; a refusal exits 2."""
    from datetime import UTC, datetime

    try:
        code = Path(args.path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        print("ad-mcp: wrap-code: unreadable: code", file=sys.stderr)
        raise SystemExit(2) from None
    try:
        operation = code_wrap.wrap(
            code, catalog.build_catalog(), created_at=datetime.now(UTC).isoformat()
        )
    except code_wrap.WrapRefused as exc:
        print(f"ad-mcp: wrap-code: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    print(json.dumps(operation))


def _record_early_failure(
    record_path: Path, operation: dict, error_type: str, detail: dict
) -> None:
    """Append one value-free ``result`` event for a run-operation failure before the runner
    starts. A record that cannot be written costs one stderr line, never the failure itself."""
    provenance = operation.get("provenance")
    refs = provenance if type(provenance) is dict else {}
    session_id, author_ref = (
        value if type(value) is str and value else _UNKNOWN_REF
        for value in (refs.get("session_id"), refs.get("author_ref"))
    )
    event = record.make_event(
        kind="result",
        session_id=session_id,
        task_id="cli-task",
        caller="local",
        provenance_ref=author_ref,
        outcome="error",
        error_type=error_type,
        detail=detail,
    )
    try:
        record.append(record_path, event)
    except OSError as exc:
        print(f"ad-mcp: run-operation: record_write_failed: {type(exc).__name__}", file=sys.stderr)


def _record_empty_binding(record_path: Path) -> None:
    """Append one ``refusal`` event with error type ``account_binding_empty`` for a run refused
    before anything was loaded. A record that cannot be written costs one stderr line, never
    the refusal itself."""
    event = record.make_event(
        kind="refusal",
        session_id=_UNKNOWN_REF,
        task_id="cli-task",
        caller="local",
        provenance_ref=_UNKNOWN_REF,
        outcome="refused",
        error_type=BindingRefusal.EMPTY_BINDING.value,
        detail={},
    )
    try:
        record.append(record_path, event)
    except OSError as exc:
        print(f"ad-mcp: record_write_failed: {type(exc).__name__}", file=sys.stderr)


def _run_example(
    record_path: Path, stdio_transport: bool = False, account_binding: str | None = None
) -> None:
    operation = json.loads(_EXAMPLE_PATH.read_text())
    session_id = operation["provenance"]["session_id"]
    # Matches the documented request flow (ARCHITECTURE.md): the caller asks
    # for name@version and the store loads it, honouring visibility, before
    # anything is validated or run. The store root is a fresh temp directory
    # per run: run-example seeds and reads back its own one operation.
    with tempfile.TemporaryDirectory(prefix="ad_mcp_store_") as store_root:
        store.put(Path(store_root), operation)
        loaded = store.get(Path(store_root), operation["name"], operation["version"], session_id)
    result = _execute(loaded, session_id, record_path, stdio_transport, account_binding)
    if not result.ok:
        print(f"ad-mcp: run-example failed: {result.error_type}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(result.value))


def _execute(
    operation: dict,
    session_id: str,
    record_path: Path,
    stdio_transport: bool = False,
    account_binding: str | None = None,
) -> runner.RunnerResult:
    tool_catalog = catalog.build_catalog()
    contract.validate(operation, tool_catalog)
    reason, damaged = promotion_events.lookup(operation)
    if damaged:
        print(f"ad-mcp: run-example: record_lines_damaged: {damaged}", file=sys.stderr)
    if reason is not None:
        raise contract.ContractError(reason, "no recorded promotion event")
    if not stdio_transport:
        gateway = Gateway(
            tool_catalog,
            record_path,
            session_id,
            "cli-task",
            "local",
            account_binding=account_binding,
        )
        return _run_task(operation, session_id, record_path, gateway)
    # Imported here so the default path runs without loading the MCP SDK.
    from ad_mcp import stdio_transport as transport

    pins = {d["tool"]: d["schema_sha256"] for d in operation["dependencies"]}
    try:
        with transport.open_session(pins, _server_record_path(record_path)) as session:
            gateway = Gateway(
                tool_catalog,
                record_path,
                session_id,
                "cli-task",
                "local",
                tool_backend=session.call,
                account_binding=account_binding,
            )
            return _run_task(operation, session_id, record_path, gateway)
    except transport.ListingRefused as exc:
        print(f"ad-mcp: run-example refused: {exc.reason.value}: {exc.tool}", file=sys.stderr)
        raise SystemExit(1) from exc


def _run_task(
    operation: dict, session_id: str, record_path: Path, gateway: Gateway
) -> runner.RunnerResult:
    return runner.run_task(
        task_id="cli-task",
        intent_key={
            "family": operation["name"],
            "parameters": {"customer_id": _EXAMPLE_CUSTOMER_ID},
        },
        operation=operation,
        args={"customer_id": _EXAMPLE_CUSTOMER_ID},
        session_id=session_id,
        max_attempts=1,
        caller="local",
        record_path=record_path,
        provenance_ref=operation["provenance"]["author_ref"],
        gateway=gateway,
        capability=capability_for(operation, _RUN_TIMEOUT_S),
        timeout_s=_RUN_TIMEOUT_S,
        use_container_executor=settings.load_settings().container_executor,
        use_monty_executor=settings.load_settings().monty_executor,
        monty_runs_generated_unreviewed=settings.load_settings().monty_runs_generated_unreviewed,
        return_size_limit_bytes=(
            DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES
            if settings.load_settings().return_size_limit_bytes is None
            else settings.load_settings().return_size_limit_bytes
        ),
        data_flow_check=settings.load_settings().data_flow_check,
    )


def _server_record_path(record_path: Path) -> Path:
    """The server's own record, kept apart from the run's record so a forwarded call
    is counted once in the run's record."""
    return record_path.parent / f"{record_path.stem}.server{record_path.suffix}"


if __name__ == "__main__":
    main()
