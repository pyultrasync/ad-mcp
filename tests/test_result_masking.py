"""Personal data is masked in every direct result from a configured upstream.

Hermetic: the upstream is the stdio stub with scripted results, served through
``cli serve-stdio``; no network, no language model, every path under tmp_path. Every value here
is invented or a published test number.
"""

from __future__ import annotations

import json
import socket
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest
import tldextract
from presidio_analyzer import pattern_recognizer
from test_mcp_server_upstream_tools import (
    _configure,
    _events,
    _no_settings,  # noqa: F401 - an autouse fixture, active in this module once imported
    _through_cli,
    _tool,
)

from ad_mcp import (
    cli,
    direct_arm,
    external_config,
    list_upstream_tools,
    record,
    result_masking,
    tool_pins,
    upstream_startup,
)
from ad_mcp.gateway import Capability

ROOT = Path(__file__).resolve().parents[1]
EMAIL = "jane.doe@example.com"
CARD = "4111 1111 1111 1111"
VALUES = {
    "EMAIL_ADDRESS": EMAIL,
    "PHONE_NUMBER": "(212) 555-0123",
    "CREDIT_CARD": CARD,
    "IBAN_CODE": "GB82 WEST 1234 5698 7654 32",
    "US_SSN": "536-90-4399",
}
MASKED = {kind: f"<{kind}>" for kind in VALUES}
PARTS = ("jane.doe", "555-0123", "536-90", "1111 1111", "WEST 1234")
# Valid base64 that is also a valid card number, so an analysed payload would come back masked.
PAYLOAD = "4111111111111111"
UNCHANGED = (
    "2026-12-23",
    "2026-12-23T10:15:30+02:00",
    "12/23/2026 10:15",
    "23.12.2026",
    "https://example.com/o/2125550123",
    "2125550123",
    "1234567890",
    "1798020930",
    "3388.75",
    "41074817.13",
    "1,234,567.89",
)


def _text(text: str) -> dict[str, str]:
    return {"type": "text", "text": text}


def _scripted(*content: dict[str, Any], structured: Any = None, error: bool = False) -> dict:
    return {"content": list(content), "structuredContent": structured, "isError": error}


def _call(tmp_path, monkeypatch, scripted: dict[str, Any]) -> Any:
    """The client's result of one served call of alpha/fetch answering ``scripted``."""
    _configure(
        tmp_path,
        monkeypatch,
        {"alpha": {"fetch": _tool(output=None)}},
        results={"alpha": {"fetch": scripted}},
    )

    async def scenario(client):
        return await client.call_tool("alpha__fetch", {})

    (result,) = _through_cli(tmp_path, monkeypatch, scenario)
    return result


def _masked_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in events if e["kind"] == "result_masked"]


def _assert_no_value(text: str) -> None:
    for value in VALUES.values():
        assert value not in text


def test_every_kind_is_masked_in_text_structured_and_resource(tmp_path, monkeypatch):
    """Fails if one of the five values reaches the client from any of the three places."""
    resource = {"uri": "file:///note.txt", "mimeType": "text/plain", "text": json.dumps(VALUES)}
    result = _call(
        tmp_path,
        monkeypatch,
        _scripted(
            _text(json.dumps(VALUES)),
            {"type": "resource", "resource": resource},
            structured={"rows": [{"contact": VALUES}, list(VALUES.values())]},
        ),
    )
    assert not result.is_error
    assert json.loads(result.content[0].text) == MASKED
    assert json.loads(result.content[1].resource.text) == MASKED
    assert result.structured_content == {
        "rows": [{"contact": MASKED}, list(MASKED.values())]
    }
    _assert_no_value(result.model_dump_json())


def test_server_flagged_error_text_is_masked(tmp_path, monkeypatch):
    """Fails if an error text is passed through unmasked or stops being an error."""
    result = _call(tmp_path, monkeypatch, _scripted(_text(f"no user {EMAIL}"), error=True))
    assert result.is_error is True
    assert result.content[0].text == "no user <EMAIL_ADDRESS>"


def test_one_value_free_event_per_kind(tmp_path, monkeypatch):
    """Fails if a kind is recorded per value, or an event or the record holds a value."""
    _call(
        tmp_path,
        monkeypatch,
        _scripted(
            _text(json.dumps(VALUES)), structured={"other": "john.roe@example.com", **VALUES}
        ),
    )
    masked = _masked_events(_events(tmp_path))
    assert [e["detail"] for e in masked] == [{"masked_kind": kind} for kind in sorted(VALUES)]
    assert [e["tool"] for e in masked] == ["alpha/fetch"] * len(VALUES)
    for event in masked:
        held = json.dumps([event["tool"], event["detail"]])
        _assert_no_value(held)
        for part in (*PARTS, "john.roe"):
            assert part not in held
    text = (tmp_path / "r.jsonl").read_text(encoding="utf-8")
    _assert_no_value(text)
    assert "john.roe@example.com" not in text


@pytest.mark.parametrize(
    "wrong",
    [
        {"detail": {"masked_kind": "US_SSN", "value": "x"}},
        {"detail": {"masked_kind": "PERSON"}},
        {"tool": None},
    ],
)
def test_schema_refuses_a_malformed_masking_event(wrong):
    """Fails if a masking event may carry another key, another kind or no tool."""
    event = record.make_event(
        kind="result_masked",
        session_id="s",
        task_id="t",
        caller="local",
        provenance_ref="execution:x",
        tool="alpha/fetch",
        detail={"masked_kind": "US_SSN"},
    )
    record.validate_event(event)
    with pytest.raises(record.EventValidationError):
        record.validate_event({**event, **wrong})


@pytest.mark.parametrize("place", ["text", "structured"])
@pytest.mark.parametrize("value", UNCHANGED)
def test_dates_ids_and_amounts_are_unchanged(tmp_path, monkeypatch, value, place):
    """Fails if an ordinary date, link, id or amount is changed or recorded as masked."""
    text, structured = (value, None) if place == "text" else ("ok", {"v": [value]})
    result = _call(tmp_path, monkeypatch, _scripted(_text(text), structured=structured))
    assert not result.is_error
    assert result.content[0].text == text
    assert result.structured_content == structured
    assert _masked_events(_events(tmp_path)) == []


def test_json_numbers_are_unchanged(tmp_path, monkeypatch):
    """Fails if a JSON number is changed, turned into text or recorded as masked."""
    numbers = {"id": 2125550123, "long": 4111111111111111, "amount": 3388.75}
    result = _call(tmp_path, monkeypatch, _scripted(_text("ok"), structured=numbers))
    assert not result.is_error
    assert result.structured_content == numbers
    assert {k: type(v) for k, v in result.structured_content.items()} == {
        "id": int,
        "long": int,
        "amount": float,
    }
    assert _masked_events(_events(tmp_path)) == []


def test_every_configured_upstream_is_masked(tmp_path, monkeypatch):
    """Fails if masking depends on which upstream answered."""
    scripted = _scripted(_text(EMAIL))
    _configure(
        tmp_path,
        monkeypatch,
        {name: {"fetch": _tool(output=None)} for name in ("alpha", "beta")},
        results={name: {"fetch": scripted} for name in ("alpha", "beta")},
    )

    async def scenario(client):
        return [await client.call_tool(f"{name}__fetch", {}) for name in ("alpha", "beta")]

    (results,) = _through_cli(tmp_path, monkeypatch, scenario)
    assert [r.content[0].text for r in results] == ["<EMAIL_ADDRESS>"] * 2
    assert [e["tool"] for e in _masked_events(_events(tmp_path))] == ["alpha/fetch", "beta/fetch"]


def test_a_masking_failure_returns_no_result(tmp_path, monkeypatch):
    """Fails if a failure returns the result, or the exception's text leaves the gateway."""

    def fail(result):
        raise RuntimeError(f"could not mask {EMAIL}")

    monkeypatch.setattr(result_masking, "mask_result", fail)
    result = _call(tmp_path, monkeypatch, _scripted(_text(EMAIL), structured={"v": EMAIL}))
    assert result.is_error is True
    assert [c.text for c in result.content] == ["result_masking_failed"]
    refusals = [e for e in _events(tmp_path) if e["kind"] == "refusal"]
    assert [e["error_type"] for e in refusals] == ["result_masking_failed"]
    assert EMAIL not in result.model_dump_json()
    assert EMAIL not in (tmp_path / "r.jsonl").read_text(encoding="utf-8")


def test_a_skipped_pattern_is_a_failure(monkeypatch):
    """Fails if text is returned when Presidio timed out on a pattern and skipped it."""
    result_masking._analyzer()
    monkeypatch.setattr(pattern_recognizer, "REGEX_TIMEOUT_SECONDS", 1e-9)
    with pytest.raises(result_masking.DetectionIncomplete):
        result_masking._mask_text("a-" * 20000, set())


@pytest.fixture
def _fresh_analyzer():
    """Build the analyzer anew in the test, and again after it: the build is what replaces the
    fetching extractor, and monkeypatch puts the earlier extractor back."""
    result_masking._analyzer.cache_clear()
    yield
    result_masking._analyzer.cache_clear()


def test_masking_makes_no_network_attempt(tmp_path, monkeypatch, _fresh_analyzer):
    """Fails if building the analyzer or masking an email looks up or connects to a host."""
    monkeypatch.setattr(
        tldextract.tldextract, "TLD_EXTRACTOR", tldextract.TLDExtract(cache_dir=None)
    )
    attempts: list[Any] = []
    loopback = ("127.0.0.1", "::1", "localhost", None)
    real_lookup = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        if host not in loopback:
            attempts.append(host)
            raise OSError("refused by the test")
        return real_lookup(host, *args, **kwargs)

    def guarded(real):
        def connect(self, address):
            if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in loopback:
                attempts.append(address)
                raise OSError("refused by the test")
            return real(self, address)

        return connect

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", guarded(socket.socket.connect))
    monkeypatch.setattr(socket.socket, "connect_ex", guarded(socket.socket.connect_ex))
    result = _call(tmp_path, monkeypatch, _scripted(_text(EMAIL)))
    assert not result.is_error
    assert result.content[0].text == "<EMAIL_ADDRESS>"
    assert attempts == []


def test_binary_payloads_are_kept_and_colliding_keys_keep_both_items(tmp_path, monkeypatch):
    """Fails if a base64 payload is analysed, or one of two masked keys is lost."""
    blob = {"uri": "file:///x.bin", "mimeType": "application/octet-stream", "blob": PAYLOAD}
    result = _call(
        tmp_path,
        monkeypatch,
        _scripted(
            {"type": "image", "data": PAYLOAD, "mimeType": "image/png"},
            {"type": "audio", "data": PAYLOAD, "mimeType": "audio/wav"},
            {"type": "resource", "resource": blob},
            structured={EMAIL: 1, "john.roe@example.com": 2},
        ),
    )
    assert not result.is_error
    image, audio, resource = result.content
    assert [image.data, audio.data, resource.resource.blob] == [PAYLOAD] * 3
    assert result.structured_content == {"<EMAIL_ADDRESS>": 1, "<EMAIL_ADDRESS>#2": 2}


# The second is a card number and, with its plus sign, also matches as a phone number.
@pytest.mark.parametrize("card", [CARD, "+4915123456787"])
def test_an_overlap_gives_one_placeholder(tmp_path, monkeypatch, card):
    """Fails if a card number is masked in pieces or under a second kind."""
    result = _call(tmp_path, monkeypatch, _scripted(_text(f"card {card} on file")))
    assert result.content[0].text == "card <CREDIT_CARD> on file"
    assert [e["detail"] for e in _masked_events(_events(tmp_path))] == [
        {"masked_kind": "CREDIT_CARD"}
    ]


def _arm(out: Path, **parts: Any) -> direct_arm.DirectArmRun:
    """A DirectArmRun over no task whose model client is never used."""
    fields = {"specs": {}, "sessions": {}, "listed": {}, "recorded": {}, "pin_path": None}
    return direct_arm.DirectArmRun(
        client=None, cap=1, out=out, tasks=[], limits=cli.run_limits(), **{**fields, **parts}
    )


def test_direct_arm_returns_what_call_direct_returns(tmp_path):
    """Fails if the direct arm reaches a tool by any gateway method but call_direct."""
    masked = {"content": [_text("<EMAIL_ADDRESS>")], "structuredContent": None}
    called = []

    class StubGateway:
        def call_direct(self, capability, tool, args):
            called.append((tool, args))
            return masked

        def release_execution(self, execution_id):
            pass

    call = {"tool": "fetch", "arguments": {"n": 1}}
    assert _arm(tmp_path / "out")._call(StubGateway(), "alpha", [], call) is masked
    assert called == [("alpha/fetch", {"n": 1})]


def test_gateway_call_stays_unmasked(tmp_path, monkeypatch):
    """Fails if Gateway.call, the path of operation code, masks a result or records masking."""
    scripted = _scripted(_text(EMAIL), structured={"v": EMAIL})
    _configure(
        tmp_path,
        monkeypatch,
        {"alpha": {"fetch": _tool(output=None)}},
        results={"alpha": {"fetch": scripted}},
    )
    specs = external_config.load_upstreams()
    pins = tmp_path / "pins.json"
    upstream_startup.repin(specs, "alpha", pins)
    out = tmp_path / "out"
    with list_upstream_tools.open_spec(specs["alpha"]) as session:
        listed = session.list_tools()
        arm = _arm(
            out,
            specs=specs,
            sessions={"alpha": session},
            listed={"alpha": listed},
            recorded=tool_pins.recorded_pins(str(pins), ["alpha"]),
            pin_path=pins,
        )
        gateway = arm._gateway(1, "alpha")
        try:
            capability = Capability(
                execution_id="x",
                allowed_tools={f"alpha/{t.name}": t.input_schema_sha256 for t in listed},
                allowed_effects=frozenset({"read_only"}),
                deadline=time.monotonic() + 30.0,
            )
            result = gateway.call(capability, "alpha/fetch", {})
        finally:
            gateway.close()
    assert result == {"content": [_text(EMAIL)], "structuredContent": {"v": EMAIL}}
    assert [e["kind"] for e in record.read(out / "record.jsonl")] == ["tool_call"]


def test_the_analyzer_is_built_once():
    """Fails if each call builds a new analyzer."""
    assert result_masking._analyzer() is result_masking._analyzer()


def test_the_dependencies_are_pinned_and_locked():
    """Fails if a masking dependency leaves pyproject.toml or uv.lock, or its pin moves."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert {"presidio-analyzer==2.2.366", "tldextract==5.4.0"} <= set(project["dependencies"])
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    entry = next(p for p in lock["package"] if p["name"] == "ad-mcp")
    assert {"presidio-analyzer", "tldextract"} <= {d["name"] for d in entry["dependencies"]}
