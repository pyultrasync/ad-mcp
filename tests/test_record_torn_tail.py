"""An append after a torn last line lands on its own line.

Red before: against the pre-change ``record.append``, a log ending in a torn
fragment with no newline had the next event joined onto the fragment, so the
new event's line did not parse and the event was lost to every reader.
"""

import json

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


def _line(event):
    return (json.dumps(event, sort_keys=True) + "\n").encode("utf-8")


def test_append_after_torn_tail_lands_on_its_own_line(tmp_path):
    path = tmp_path / "events.jsonl"
    event_a = _event()
    event_b = _event()
    whole = json.dumps(event_a, sort_keys=True).encode()
    fragment = whole[: len(whole) // 2]
    path.write_bytes(fragment)

    record.append(path, event_b)

    data = path.read_bytes()
    assert data.startswith(fragment + b"\n")
    assert data.endswith(b"\n")
    assert json.loads(data.split(b"\n")[-2]) == event_b
    assert record.read_skipping_damaged(path) == ([event_b], 1)


def test_append_to_terminated_file_adds_no_blank_line(tmp_path):
    path = tmp_path / "events.jsonl"
    event_a = _event()
    event_b = _event()
    record.append(path, event_a)
    before = path.read_bytes()

    record.append(path, event_b)

    assert path.read_bytes() == before + _line(event_b)


def test_append_to_missing_file_writes_exactly_one_line(tmp_path):
    path = tmp_path / "events.jsonl"
    event = _event()

    record.append(path, event)

    assert path.read_bytes() == _line(event)


def test_append_to_empty_file_writes_exactly_one_line(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_bytes(b"")
    event = _event()

    record.append(path, event)

    assert path.read_bytes() == _line(event)
