"""The pinned identity of an upstream's configured address, checked before each call.

Hermetic: an in-memory fake upstream session, UpstreamSpec built directly with no credential,
every path under tmp_path, no network and no subprocess (upstream_startup's open_spec is
monkeypatched to yield the fake).
"""

import dataclasses
import json
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest

from ad_mcp import catalog, list_upstream_tools, record, tool_pins, upstream_startup
from ad_mcp.external_config import CredentialRef, Transport, UpstreamSpec
from ad_mcp.gateway import Capability, Gateway, Refused
from ad_mcp.http_transport import ListedTool, RawCallResult

_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
CAP = Capability("e1", {"alpha/look": ""}, frozenset({"read_only"}), float("inf"))


class _FakeSession:
    def __init__(self) -> None:
        self.received = 0
        self.listed = 0

    def list_tools(self):
        self.listed += 1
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


def _spec(**changes) -> UpstreamSpec:
    base = UpstreamSpec(
        name="alpha",
        transport=Transport.STDIO,
        url=None,
        command="/usr/bin/invented-server",
        args=("--mode", "one"),
        tools=None,
        error_marker=None,
        credential_ref=None,
        credential=None,
    )
    return dataclasses.replace(base, **changes)


@pytest.fixture
def session():
    return _FakeSession()


@pytest.fixture
def pin_path(tmp_path) -> Path:
    return tmp_path / "pins.json"


def _pins(session) -> dict:
    pins = tool_pins.pins_of(session.list_tools())
    session.listed = 0
    return pins


def _gateway(record_path: Path, session, pins: Path, identity: str | None) -> Gateway:
    identities = {} if identity is None else {"alpha": identity}
    return Gateway(
        catalog.build_catalog(),
        record_path,
        "s",
        "t",
        "local",
        discovered_sessions={"alpha": session},
        discovered_overrides={"alpha": {"look": True}},
        tool_pin_path=pins,
        discovered_identities=identities,
    )


@pytest.fixture
def fake_open(monkeypatch, session):
    @contextmanager
    def _open(spec):
        yield session

    monkeypatch.setattr(list_upstream_tools, "open_spec", _open)


def test_identity_digest_stable_and_address_bound():
    digest = tool_pins.identity_digest(_spec())
    assert digest == tool_pins.identity_digest(_spec())
    assert digest != tool_pins.identity_digest(_spec(command="/usr/bin/other-server"))
    assert digest != tool_pins.identity_digest(_spec(args=("--mode", "two")))
    assert digest != tool_pins.identity_digest(
        _spec(transport=Transport.STREAMABLE_HTTP, url="http://127.0.0.1:1/mcp", command=None)
    )
    http = _spec(transport=Transport.STREAMABLE_HTTP, url="http://127.0.0.1:1/mcp", command=None)
    assert tool_pins.identity_digest(http) != tool_pins.identity_digest(
        dataclasses.replace(http, url="http://127.0.0.1:2/mcp")
    )
    assert digest == tool_pins.identity_digest(_spec(env=("INVENTED_VAR",)))
    assert digest == tool_pins.identity_digest(
        _spec(credential_ref=CredentialRef("env", "INVENTED_TOKEN"))
    )


def test_write_and_read_identity(pin_path, session):
    pins = _pins(session)
    tool_pins.write_pins(pin_path, "alpha", pins, identity="d" * 64)
    assert tool_pins.read_identity(pin_path, "alpha") == "d" * 64
    assert tool_pins.read_pins(pin_path, "alpha") == pins


def test_legacy_file_has_no_identity(pin_path, session):
    pins = _pins(session)
    pin_path.write_text(json.dumps({"format_version": 1, "upstreams": {"alpha": pins}}))
    assert tool_pins.read_identity(pin_path, "alpha") is None
    assert tool_pins.read_pins(pin_path, "alpha") == pins


@pytest.mark.parametrize("identities", [["d" * 64], {"alpha": 1}])
def test_malformed_identities_refused(pin_path, session, identities):
    document = {"format_version": 1, "upstreams": {"alpha": _pins(session)}}
    document["identities"] = identities
    pin_path.write_text(json.dumps(document))
    for read in (tool_pins.read_identity, tool_pins.read_pins):
        with pytest.raises(tool_pins.PinStoreError) as exc:
            read(pin_path, "alpha")
        assert exc.value.reason is tool_pins.PinRefusal.MALFORMED


def test_write_without_identity_keeps_stored_identity(pin_path, session):
    pins = _pins(session)
    tool_pins.write_pins(pin_path, "alpha", pins, identity="d" * 64)
    tool_pins.write_pins(pin_path, "alpha", pins)
    assert tool_pins.read_identity(pin_path, "alpha") == "d" * 64


def test_unchanged_config_call_allowed(tmp_path, pin_path, session):
    digest = tool_pins.identity_digest(_spec())
    tool_pins.write_pins(pin_path, "alpha", _pins(session), identity=digest)
    gateway = _gateway(tmp_path / "r.jsonl", session, pin_path, digest)
    gateway.call(CAP, "alpha/look", {"n": 1})
    assert session.received == 1
    gateway.close()


def test_changed_config_call_refused_without_contact(tmp_path, pin_path, session):
    tool_pins.write_pins(
        pin_path, "alpha", _pins(session), identity=tool_pins.identity_digest(_spec())
    )
    record_path = tmp_path / "r.jsonl"
    changed = tool_pins.identity_digest(_spec(command="/usr/bin/other-server"))
    gateway = _gateway(record_path, session, pin_path, changed)
    with pytest.raises(Refused) as exc:
        gateway.call(CAP, "alpha/look", {"n": 1})
    assert exc.value.reason == "discovered_identity_changed"
    assert session.listed == 0
    assert session.received == 0
    refusals = [e for e in record.read(record_path) if e["kind"] == "refusal"]
    assert [e["error_type"] for e in refusals] == ["discovered_identity_changed"]
    gateway.close()


def test_legacy_record_call_allowed_after_config_change(tmp_path, pin_path, session):
    tool_pins.write_pins(pin_path, "alpha", _pins(session))
    changed = tool_pins.identity_digest(_spec(command="/usr/bin/other-server"))
    gateway = _gateway(tmp_path / "r.jsonl", session, pin_path, changed)
    gateway.call(CAP, "alpha/look", {"n": 1})
    assert session.received == 1
    gateway.close()


def test_repin_records_identity_then_enforces(tmp_path, pin_path, session, fake_open):
    tool_pins.write_pins(pin_path, "alpha", _pins(session))
    spec1, spec2 = _spec(), _spec(args=("--mode", "two"))
    upstream_startup.repin({"alpha": spec1}, "alpha", pin_path)
    assert tool_pins.read_identity(pin_path, "alpha") == tool_pins.identity_digest(spec1)
    session.listed = 0
    gateway = _gateway(tmp_path / "r.jsonl", session, pin_path, tool_pins.identity_digest(spec2))
    with pytest.raises(Refused) as exc:
        gateway.call(CAP, "alpha/look", {"n": 1})
    assert exc.value.reason == "discovered_identity_changed"
    assert session.listed == 0
    assert session.received == 0
    gateway.close()


def test_repin_after_refusal_restores_calls(tmp_path, pin_path, session, fake_open):
    spec1, spec2 = _spec(), _spec(args=("--mode", "two"))
    tool_pins.write_pins(
        pin_path, "alpha", _pins(session), identity=tool_pins.identity_digest(spec1)
    )
    digest2 = tool_pins.identity_digest(spec2)
    refused = _gateway(tmp_path / "a.jsonl", session, pin_path, digest2)
    with pytest.raises(Refused):
        refused.call(CAP, "alpha/look", {"n": 1})
    refused.close()
    upstream_startup.repin({"alpha": spec2}, "alpha", pin_path)
    gateway = _gateway(tmp_path / "b.jsonl", session, pin_path, digest2)
    gateway.call(CAP, "alpha/look", {"n": 1})
    assert session.received == 1
    gateway.close()


def test_open_all_first_pin_records_identity_and_keeps_legacy(
    tmp_path, pin_path, session, fake_open
):
    spec = _spec()
    env = {"AD_MCP_TOOL_PIN_PATH": str(pin_path)}
    with ExitStack() as stack:
        connected = upstream_startup.open_all({"alpha": spec}, stack, env)
    assert [c.name for c in connected] == ["alpha"]
    assert tool_pins.read_identity(pin_path, "alpha") == tool_pins.identity_digest(spec)

    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"format_version": 1, "upstreams": {"alpha": _pins(session)}}))
    with ExitStack() as stack:
        connected = upstream_startup.open_all(
            {"alpha": spec}, stack, {"AD_MCP_TOOL_PIN_PATH": str(legacy)}
        )
    assert [c.name for c in connected] == ["alpha"]
    assert tool_pins.read_identity(legacy, "alpha") is None


def test_identities_for_unknown_upstream_rejected(tmp_path, pin_path, session):
    with pytest.raises(ValueError):
        Gateway(
            catalog.build_catalog(),
            tmp_path / "r.jsonl",
            "s",
            "t",
            "local",
            discovered_sessions={"alpha": session},
            discovered_overrides={"alpha": {"look": True}},
            tool_pin_path=pin_path,
            discovered_identities={"nope": "x"},
        )
