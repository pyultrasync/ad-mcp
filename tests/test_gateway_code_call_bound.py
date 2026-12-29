"""The cross-run bound on model-written calls to a configured upstream, held in Gateway.

Hermetic: an in-memory fake upstream session, every path under tmp_path (the ledger by the
conftest pin), no network and no subprocess.
"""

import json
from pathlib import Path

import pytest

from ad_mcp import catalog, record, spend_ledger, tool_pins
from ad_mcp.external_config import (
    CONFIG_ENV,
    ConfigError,
    ConfigErrorReason,
    load_upstreams,
)
from ad_mcp.gateway import Capability, Gateway, Refused
from ad_mcp.http_transport import ListedTool, RawCallResult

_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
CAP = Capability("e1", {"alpha/look": ""}, frozenset({"read_only"}), float("inf"))


class _FakeSession:
    def __init__(self) -> None:
        self.received = 0

    def list_tools(self):
        return (
            ListedTool(
                "look",
                _SCHEMA,
                "unused",
                read_only_hint=True,
                annotations={"readOnlyHint": True},
            ),
        )

    def call(self, name, args):
        self.received += 1
        return RawCallResult([], None, False)


@pytest.fixture
def session():
    return _FakeSession()


@pytest.fixture
def pins(tmp_path, session) -> Path:
    path = tmp_path / "pins.json"
    tool_pins.write_pins(path, "alpha", tool_pins.pins_of(session.list_tools()))
    return path


def _gateway(record_path: Path, session, pins: Path, **kw) -> Gateway:
    return Gateway(
        catalog.build_catalog(),
        record_path,
        "s",
        "t",
        "local",
        discovered_sessions={"alpha": session},
        discovered_overrides={"alpha": {"look": True}},
        tool_pin_path=pins,
        **kw,
    )


def _cap(execution_id: str) -> Capability:
    return Capability(execution_id, {"alpha/look": ""}, frozenset({"read_only"}), float("inf"))


def _ledger_kinds() -> list[str]:
    path = spend_ledger.ledger_path()
    if not path.exists():
        return []
    return [json.loads(line)["kind"] for line in path.read_text().splitlines() if line]


def _prefill(n: int) -> None:
    path = spend_ledger.ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"kind": "call", "ts": "2026-01-01T00:00:00+00:00", "upstream": "alpha"})
    path.write_text((line + "\n") * n)


def test_bound_holds_across_two_runs(tmp_path, session, pins):
    a = _gateway(tmp_path / "a.jsonl", session, pins, code_call_bounds={"alpha": 3})
    a.begin_operation_code("e1", code_origin="model_written")
    for n in range(2):
        a.call(_cap("e1"), "alpha/look", {"n": n})
    b_record = tmp_path / "b.jsonl"
    b = _gateway(b_record, session, pins, code_call_bounds={"alpha": 3})
    b.begin_operation_code("e2", code_origin="model_written")
    b.call(_cap("e2"), "alpha/look", {"n": 3})
    with pytest.raises(Refused) as exc:
        b.call(_cap("e2"), "alpha/look", {"n": 4})
    assert exc.value.reason == "code_call_bound_reached"
    assert session.received == 3
    assert _ledger_kinds().count("refusal") == 1
    assert spend_ledger.count("alpha") == 3
    refusals = [e for e in record.read(b_record) if e["kind"] == "refusal"]
    assert len(refusals) == 1
    assert refusals[0]["error_type"] == "code_call_bound_reached"
    assert refusals[0]["detail"]["pep"] == "code_call_bound"
    assert refusals[0]["detail"]["bound"] == 3
    assert refusals[0]["detail"]["count"] == 3
    assert refusals[0]["detail"]["upstream"] == "alpha"
    a.close()
    b.close()


def test_deleting_or_truncating_run_record_keeps_count(tmp_path, session, pins):
    a_record, b_record = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    for path, execution in ((a_record, "e1"), (b_record, "e2")):
        gateway = _gateway(path, session, pins)
        gateway.begin_operation_code(execution, code_origin="model_written")
        gateway.call(_cap(execution), "alpha/look", {"n": 1})
        gateway.close()
    assert spend_ledger.count("alpha") == 2
    a_record.unlink()
    b_record.write_bytes(b"")
    assert spend_ledger.count("alpha") == 2


def test_direct_calls_not_counted_or_bounded(tmp_path, session, pins):
    _prefill(3)
    gateway = _gateway(tmp_path / "r.jsonl", session, pins, code_call_bounds={"alpha": 3})
    before = spend_ledger.ledger_path().read_bytes()
    gateway.call(CAP, "alpha/look", {"n": 1})
    assert session.received == 1
    assert spend_ledger.ledger_path().read_bytes() == before
    gateway.close()


def test_operator_operation_not_counted(tmp_path, session, pins):
    _prefill(3)
    gateway = _gateway(tmp_path / "r.jsonl", session, pins, code_call_bounds={"alpha": 3})
    gateway.begin_operation_code("op")
    before = spend_ledger.ledger_path().read_bytes()
    gateway.call(_cap("op"), "alpha/look", {"n": 1})
    assert session.received == 1
    assert spend_ledger.ledger_path().read_bytes() == before
    gateway.close()


def test_default_bound_500(tmp_path, session, pins):
    _prefill(499)
    record_path = tmp_path / "r.jsonl"
    gateway = _gateway(record_path, session, pins)
    gateway.begin_operation_code("e1", code_origin="model_written")
    gateway.call(_cap("e1"), "alpha/look", {"n": 1})
    with pytest.raises(Refused) as exc:
        gateway.call(_cap("e1"), "alpha/look", {"n": 2})
    assert exc.value.reason == spend_ledger.REFUSAL_REASON
    assert session.received == 1
    last = record.read(record_path)[-1]
    assert (last["kind"], last["detail"]["bound"], last["detail"]["count"]) == (
        "refusal",
        500,
        500,
    )
    gateway.close()


def test_configured_none_uses_default(tmp_path, session, pins):
    _prefill(500)
    gateway = _gateway(tmp_path / "r.jsonl", session, pins, code_call_bounds={"alpha": None})
    gateway.begin_operation_code("e1", code_origin="model_written")
    with pytest.raises(Refused):
        gateway.call(_cap("e1"), "alpha/look", {"n": 1})
    assert session.received == 0
    gateway.close()


def test_bounds_for_unknown_upstream_rejected(tmp_path, session, pins):
    with pytest.raises(ValueError):
        _gateway(tmp_path / "r.jsonl", session, pins, code_call_bounds={"beta": 3})


def _load(tmp_path: Path, extra: dict):
    entry = {"transport": "stdio", "command": "synthetic-server", **extra}
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": {"alpha": entry}}))
    return load_upstreams(env={CONFIG_ENV: str(path)}, repo_root=tmp_path / "repo")


def test_config_bound_is_read(tmp_path):
    assert _load(tmp_path, {"code_call_bound": 7})["alpha"].code_call_bound == 7
    assert _load(tmp_path, {})["alpha"].code_call_bound is None


@pytest.mark.parametrize("value", [True, 0, -1, "5", 1.5, None])
def test_config_bound_invalid_is_refused(tmp_path, value):
    with pytest.raises(ConfigError) as exc:
        _load(tmp_path, {"code_call_bound": value})
    assert exc.value.reason is ConfigErrorReason.INVALID_CODE_CALL_BOUND
    assert exc.value.field == "alpha.code_call_bound"


def test_config_bound_duplicate_key_is_refused(tmp_path):
    path = tmp_path / "external-server.json"
    path.write_text(
        '{"servers": {"alpha": {"transport": "stdio", "command": "c", '
        '"code_call_bound": 3, "code_call_bound": 4}}}'
    )
    with pytest.raises(ConfigError) as exc:
        load_upstreams(env={CONFIG_ENV: str(path)}, repo_root=tmp_path / "repo")
    assert exc.value.reason is ConfigErrorReason.INVALID_CODE_CALL_BOUND
