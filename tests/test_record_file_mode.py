"""The execution record file is owner-only: mode 0600.

``record.append`` creates the log with mode 0600 whatever the process umask,
and sets 0600 on every write, so a record that already exists with wider
permissions is narrowed without losing the lines it already holds.
"""

import os
import stat

from ad_mcp import record


def _event():
    return record.make_event(
        kind="demand",
        session_id="s",
        task_id="t",
        caller="local",
        provenance_ref="p",
        intent_key={"family": "f", "parameters": {}},
    )


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_new_record_is_created_owner_only_under_a_permissive_umask(tmp_path):
    path = tmp_path / "events.jsonl"
    old = os.umask(0o000)
    try:
        record.append(path, _event())
    finally:
        os.umask(old)
    assert _mode(path) == 0o600


def test_existing_wider_record_is_narrowed_on_write(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("")
    os.chmod(path, 0o644)
    record.append(path, _event())
    assert _mode(path) == 0o600


def test_narrowing_keeps_existing_lines(tmp_path):
    path = tmp_path / "events.jsonl"
    first = _event()
    record.append(path, first)
    os.chmod(path, 0o666)
    second = _event()
    record.append(path, second)
    assert [e["event_id"] for e in record.read(path)] == [
        first["event_id"],
        second["event_id"],
    ]
    assert _mode(path) == 0o600
