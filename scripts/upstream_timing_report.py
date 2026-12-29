"""Run: uv run python scripts/upstream_timing_report.py

Reports how long each phase of the upstream-serving path takes: server start-up, each
upstream's opening, listing, pin check and admission, and each step of one forwarded call.

Hermetic: it starts two invented stdio upstreams ``alpha`` and ``beta`` from
tests/fixtures/budget_upstream_stub.py with ``sys.executable -I``, needs no network and no
environment variable, writes only to a temporary directory, and prints a report on stdout
only. It asserts no duration: it runs the path once plain and once timed, and reports whether
the two runs' results and masked records are identical.
"""

import json
import os
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest import mock

from mcp import Client

from ad_mcp import (
    cli,
    discovered_admission,
    external_config,
    gateway,
    list_upstream_tools,
    mcp_server,
    record,
    tool_pins,
    upstream_session,
)

STUB = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "budget_upstream_stub.py"
UPSTREAMS = ("alpha", "beta")
STARTUP_PHASES = ("opening", "listing", "pin_check", "admission")
CALL_STEPS = ("relisting", "pin_read", "admission", "argument_check", "forwarding", "recording")
CALL_TOOL = "alpha__count_widgets"
CALL_ARGS = {"n": 3}


def measure(workdir: Path, timed: bool) -> tuple[dict[str, float], dict[str, str]]:
    workdir.mkdir(parents=True)
    cfg = workdir / "external-server.json"
    servers = {
        n: {
            "transport": "stdio",
            "command": sys.executable,
            "args": ["-I", str(STUB), str(workdir / f"{n}.log")],
            "tools": {"count_widgets": {"read_only": True}, "find_widget": {"read_only": True}},
            "error_marker": "SYNTHETIC_ERROR",
        }
        for n in UPSTREAMS
    }
    cfg.write_text(json.dumps({"servers": servers}))
    durations: dict[str, float] = {}
    lock = threading.Lock()
    state = {"phase": "startup"}
    names: dict[int, str] = {}
    out: dict[str, str] = {}

    def add(label, elapsed):
        if label is not None:
            with lock:
                durations[label] = durations.get(label, 0.0) + elapsed

    def timing(original, label_of):
        def wrapper(*a, **k):
            label = label_of(a)
            start = time.perf_counter()
            try:
                return original(*a, **k)
            finally:
                add(label, time.perf_counter() - start)

        return wrapper

    def by_phase(**labels):
        return lambda a: labels[state["phase"]](a) if state["phase"] in labels else None

    original_open_spec = list_upstream_tools.open_spec

    @contextmanager
    def open_spec(spec):
        manager = original_open_spec(spec)
        name = Path(spec.args[-1]).stem
        start = time.perf_counter()
        session = manager.__enter__()
        if state["phase"] == "startup":
            add(f"upstream.{name}.opening", time.perf_counter() - start)
        names[id(session)] = name
        try:
            yield session
        except BaseException:
            if not manager.__exit__(*sys.exc_info()):
                raise
        else:
            manager.__exit__(None, None, None)

    async def run(server):
        if timed:
            durations["server_startup"] = time.perf_counter() - t0
        state["phase"] = "serving"
        async with Client(server) as client:
            await client.list_tools()
            state["phase"] = "call"
            result = await client.call_tool(CALL_TOOL, CALL_ARGS)
            state["phase"] = "done"
            out["result"] = result.model_dump_json()

    with ExitStack() as stack:
        env = {
            external_config.CONFIG_ENV: str(cfg),
            "AD_MCP_TOOL_PIN_PATH": str(workdir / "pins.json"),
        }
        stack.enter_context(mock.patch.dict(os.environ, env))
        stack.enter_context(mock.patch.object(mcp_server, "_run_stdio", run))
        if timed:
            wrappers = [
                (list_upstream_tools, "open_spec", open_spec),
                (
                    upstream_session.StdioUpstreamSession,
                    "list_tools",
                    timing(
                        upstream_session.StdioUpstreamSession.list_tools,
                        by_phase(
                            startup=lambda a: f"upstream.{names[id(a[0])]}.listing",
                            call=lambda a: "call.relisting",
                        ),
                    ),
                ),
                (
                    tool_pins,
                    "check_listing",
                    timing(
                        tool_pins.check_listing,
                        by_phase(startup=lambda a: f"upstream.{a[0]}.pin_check"),
                    ),
                ),
                (
                    tool_pins,
                    "read_pins",
                    timing(tool_pins.read_pins, by_phase(call=lambda a: "call.pin_read")),
                ),
                (
                    discovered_admission,
                    "decide_all",
                    timing(
                        discovered_admission.decide_all,
                        by_phase(
                            startup=lambda a: f"upstream.{a[0]}.admission",
                            call=lambda a: "call.admission",
                        ),
                    ),
                ),
                (
                    discovered_admission,
                    "check_args",
                    timing(
                        discovered_admission.check_args,
                        by_phase(call=lambda a: "call.argument_check"),
                    ),
                ),
                (
                    gateway,
                    "_call_within_deadline",
                    timing(
                        gateway._call_within_deadline,
                        by_phase(call=lambda a: "call.forwarding"),
                    ),
                ),
                (record, "append", timing(record.append, by_phase(call=lambda a: "call.recording"))),
            ]
            for target, attribute, wrapper in wrappers:
                stack.enter_context(mock.patch.object(target, attribute, wrapper))
        t0 = time.perf_counter()
        cli.main(["serve-stdio", "--record", str(workdir / "record.jsonl")])

    events = []
    for line in (workdir / "record.jsonl").read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        for field in ("event_id", "ts", "provenance_ref", "latency_ms"):
            if event.get(field) is not None:
                event[field] = "*"
        detail = event.get("detail")
        if isinstance(detail, dict) and "execution_id" in detail:
            detail["execution_id"] = "*"
        events.append(json.dumps(event, sort_keys=True))
    record_text = "\n".join(events).replace(str(workdir), "<workdir>")
    return durations, {"result": out["result"], "record": record_text}


def main(argv: list[str] | None = None) -> int:
    with tempfile.TemporaryDirectory() as d:
        _, plain = measure(Path(d) / "plain", False)
        durations, timed = measure(Path(d) / "timed", True)
    labels = (
        ["server_startup"]
        + [f"upstream.{u}.{p}" for u in UPSTREAMS for p in STARTUP_PHASES]
        + [f"call.{s}" for s in CALL_STEPS]
    )
    missing = False
    for label in labels:
        if label in durations:
            print(f"{label} {durations[label]:.6f}")
        else:
            print(f"missing {label}")
            missing = True
    identical = plain == timed
    print("identical true" if identical else "identical false")
    return 0 if not missing and identical else 1


if __name__ == "__main__":
    raise SystemExit(main())
