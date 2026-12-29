"""The fixed cross-run ledger of model-written upstream calls: count, bound, reset, file form.

Hermetic: conftest points spend_ledger.ledger_path at tmp_path; nothing touches the real home.
"""

import inspect
import json
import stat
import threading
from pathlib import Path

from ad_mcp import erase_records, spend_ledger
from ad_mcp.spend_ledger import BoundRefusal, CountedCall, OperatorReset
from ad_mcp.spend_ledger import ledger_path as fixed_ledger_path


def _lines() -> list[dict]:
    text = spend_ledger.ledger_path().read_text()
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_fixed_path_takes_no_input(monkeypatch, tmp_path):
    assert inspect.signature(fixed_ledger_path).parameters == {}
    monkeypatch.setenv("HOME", str(tmp_path))
    path = fixed_ledger_path()
    assert path == tmp_path / "ad-mcp-spend" / "ledger.jsonl"
    assert not path.is_relative_to(erase_records.records_folder())


def test_count_carries_across_calls_and_drops_only_after_reset():
    for _ in range(3):
        assert spend_ledger.admit("alpha", 10) == CountedCall("alpha")
    assert spend_ledger.count("alpha") == 3
    for _ in range(2):
        spend_ledger.admit("alpha", 10)
    assert spend_ledger.count("alpha") == 5
    spend_ledger.append(OperatorReset("alpha"))
    assert spend_ledger.count("alpha") == 0


def test_reset_keeps_prior_events():
    for _ in range(3):
        spend_ledger.admit("alpha", 10)
    spend_ledger.append(OperatorReset("alpha"))
    kinds = [(e["kind"], e["upstream"]) for e in _lines()]
    assert kinds == [("call", "alpha")] * 3 + [("reset", "alpha")]


def test_reset_all_and_named_isolation():
    for _ in range(2):
        spend_ledger.admit("alpha", 10)
        spend_ledger.admit("beta", 10)
    spend_ledger.append(OperatorReset("beta"))
    assert (spend_ledger.count("alpha"), spend_ledger.count("beta")) == (2, 0)
    spend_ledger.admit("beta", 10)
    spend_ledger.append(OperatorReset(None))
    assert (spend_ledger.count("alpha"), spend_ledger.count("beta")) == (0, 0)


def test_no_time_window():
    path = spend_ledger.ledger_path()
    path.parent.mkdir(parents=True)
    lines = [
        {"kind": "call", "ts": "1970-01-01T00:00:00+00:00", "upstream": "alpha"},
        {"kind": "call", "ts": "2999-01-01T00:00:00+00:00", "upstream": "alpha"},
        {"kind": "call", "ts": "not a time", "upstream": "alpha"},
    ]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    assert spend_ledger.count("alpha") == 3


def test_bound_refusal_not_counted():
    assert spend_ledger.admit("alpha", 2) == CountedCall("alpha")
    assert spend_ledger.admit("alpha", 2) == CountedCall("alpha")
    assert spend_ledger.admit("alpha", 2) == BoundRefusal("alpha", bound=2, count=2)
    assert [e["kind"] for e in _lines()].count("refusal") == 1
    assert spend_ledger.count("alpha") == 2


def test_damaged_line_counts_conservatively_and_torn_tail_lands_on_its_own_line():
    path = spend_ledger.ledger_path()
    path.parent.mkdir(parents=True)
    path.write_bytes(b'[1]\n{"kind": "other"}\n{"kind": "call", "upst')
    # A list line, an unknown kind and the torn tail each count as one call, for any upstream.
    assert spend_ledger.count("alpha") == 3
    assert spend_ledger.count("beta") == 3
    spend_ledger.admit("alpha", 10)
    raw = path.read_bytes().split(b"\n")
    assert raw[2] == b'{"kind": "call", "upst'
    assert json.loads(raw[3])["kind"] == "call"
    assert spend_ledger.count("alpha") == 4
    spend_ledger.append(OperatorReset(None))
    assert spend_ledger.count("alpha") == 0


def test_ledger_not_erasable():
    spend_ledger.admit("alpha", 10)
    spend_ledger.append(OperatorReset("alpha"))
    assert erase_records.check(spend_ledger.ledger_path()) is erase_records.EraseRefusal.NOT_A_RECORD


def test_concurrent_admit():
    results: list = []
    lock = threading.Lock()

    def worker() -> None:
        entry = spend_ledger.admit("alpha", 5)
        with lock:
            results.append(entry)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(isinstance(e, CountedCall) for e in results) == 5
    assert sum(isinstance(e, BoundRefusal) for e in results) == 15
    assert spend_ledger.count("alpha") == 5


def test_file_mode_0600():
    spend_ledger.append(OperatorReset("alpha"))
    mode = stat.S_IMODE(Path(spend_ledger.ledger_path()).stat().st_mode)
    assert mode == 0o600


def test_missing_ledger_counts_zero():
    assert not spend_ledger.ledger_path().exists()
    assert spend_ledger.count("alpha") == 0
