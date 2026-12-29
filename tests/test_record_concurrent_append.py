"""Concurrent appends to the execution record land as whole lines.

Red before: against the pre-change ``record.append`` (a buffered text write of
the body, then a separate write of ``"\\n"``), WRITERS=6 spawn processes x
EVENTS=40 events with a 64 KiB pad gave 40 to 49 unparseable lines out of 240
expected events in 3 of 3 runs on macOS, about 0.45 s each. The separate
newline write and the multi-chunk writes let another process's bytes land
inside a line. The locked whole-line write keeps every line intact.
"""

import json
import multiprocessing
import os
import stat
from pathlib import Path

import pytest

from ad_mcp import record

WRITERS = 6
EVENTS = 40
PAD = 65536


def _event(writer, seq):
    return record.make_event(
        kind="demand",
        session_id="s",
        task_id="t",
        caller="local",
        provenance_ref="p",
        intent_key={"family": "f", "parameters": {}},
        detail={"writer": writer, "seq": seq, "pad": "x" * PAD},
    )


def _writer(path_str, writer, start):
    start.wait(timeout=30)
    for seq in range(EVENTS):
        record.append(Path(path_str), _event(writer, seq))


def test_concurrent_process_appends_land_as_whole_lines(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    path = tmp_path / "events.jsonl"
    old = os.umask(0o000)
    try:
        procs = [ctx.Process(target=_writer, args=(str(path), w, start)) for w in range(WRITERS)]
        for proc in procs:
            proc.start()
        start.set()
        for proc in procs:
            proc.join(timeout=60)
        assert [proc.exitcode for proc in procs] == [0] * WRITERS
    finally:
        os.umask(old)

    parts = path.read_bytes().split(b"\n")
    assert parts[-1] == b""
    events = []
    failures = []
    for index, part in enumerate(parts[:-1]):
        try:
            events.append(json.loads(part))
        except ValueError:
            failures.append(index)
    assert failures == []
    assert len(events) == WRITERS * EVENTS
    assert sorted((e["detail"]["writer"], e["detail"]["seq"]) for e in events) == sorted(
        (w, s) for w in range(WRITERS) for s in range(EVENTS)
    )
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_short_writes_are_finished(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    ev = _event(0, 0)
    real = os.write

    def fake(fd, data):
        n = max(1, len(data) // 3)
        return real(fd, bytes(data)[:n])

    with monkeypatch.context() as m:
        m.setattr(record.os, "write", fake)
        record.append(path, ev)

    assert record.read(path) == [ev]
    assert path.read_bytes().endswith(b"\n")


def test_zero_progress_write_raises(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"

    def fake(fd, data):
        return 0

    with monkeypatch.context() as m:
        m.setattr(record.os, "write", fake)
        with pytest.raises(OSError):
            record.append(path, _event(0, 0))

    assert path.read_bytes() == b""
