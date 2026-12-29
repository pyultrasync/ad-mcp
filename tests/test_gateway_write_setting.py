"""The gateway's write setting: off by default, refusing every non-read-only catalog tool.

Hermetic: synthetic data and in-process fakes only, no network, no subprocess. The
environment is set only through monkeypatch.
"""

import dataclasses
import time
import uuid

import pytest

from ad_mcp import catalog, record, synthetic_tools
from ad_mcp.external_admission import ExternalServer
from ad_mcp.external_config import Secret
from ad_mcp.gateway import (
    Capability,
    Decision,
    Gateway,
    Refused,
    WriteRefusal,
    pep_write_setting,
)
from ad_mcp.settings import load_settings

KEY = "AD_MCP_WRITES_ENABLED"
TOOL = "ledger/list_invoices"
ARGS = {"customer_id": "c-001"}


def _write_catalog(effect_class: str = "idempotent_write"):
    cat = dict(catalog.build_catalog())
    cat[TOOL] = dataclasses.replace(cat[TOOL], effect_class=effect_class)
    return cat


def _capability(cat, effects, tools=(TOOL,)):
    return Capability(
        str(uuid.uuid4()),
        {tool: cat[TOOL].schema_sha256 for tool in tools},
        frozenset(effects),
        time.monotonic() + 10,
    )


def _never_called(*args, **kwargs):
    pytest.fail("the external server must not be called")


def _external() -> ExternalServer:
    return ExternalServer(
        listed={},
        read_only=frozenset(),
        call=_never_called,
        credential=Secret("synthetic-credential-w-0000"),
    )


def _gateway(cat, record_path, **kwargs) -> Gateway:
    return Gateway(cat, record_path, "session-1", "task-1", "local", **kwargs)


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, False),
        ({KEY: ""}, False),
        ({KEY: " "}, False),
        ({KEY: "0"}, False),
        ({KEY: "true"}, False),
        ({KEY: "yes"}, False),
        ({KEY: "1"}, True),
        ({KEY: " 1 "}, True),
    ],
)
def test_setting_parsing(env, expected):
    """Fails if the setting is on for anything but exactly 1 after strip."""
    assert load_settings(env).writes_enabled is expected


@pytest.mark.parametrize(
    "gateway_kwargs",
    [
        pytest.param({}, id="unbound"),
        pytest.param({"account_binding": "c-001"}, id="bound"),
        pytest.param({"external": _external()}, id="external"),
    ],
)
@pytest.mark.parametrize("effect_class", ["idempotent_write", "external_effect"])
def test_write_refused_when_off_at_every_entry(
    tmp_path, monkeypatch, gateway_kwargs, effect_class
):
    """Fails if a write reaches any path while the setting is off, whatever the caller allows."""
    monkeypatch.delenv(KEY, raising=False)
    cat = _write_catalog(effect_class)
    cap = _capability(cat, {"read_only", effect_class})
    backend_calls: list[tuple] = []

    def backend(name, args):
        backend_calls.append((name, args))
        return {}

    record_path = tmp_path / "record.jsonl"
    gw = _gateway(cat, record_path, tool_backend=backend, **gateway_kwargs)
    with pytest.raises(Refused) as excinfo:
        gw.call(cap, TOOL, dict(ARGS))
    assert excinfo.value.reason == WriteRefusal.WRITES_DISABLED.value
    assert backend_calls == []
    assert gw.calls == []
    events = record.read(record_path)
    assert len(events) == 1
    assert events[0]["kind"] == "refusal"
    assert events[0]["error_type"] == "writes_disabled"


def _kinds_and_outcomes(events):
    return [(e["kind"], e["outcome"]) for e in events]


def test_read_only_call_unchanged_when_off(tmp_path, monkeypatch):
    """Fails if the setting changes a read-only call, off or on."""
    expected = synthetic_tools.call("list_invoices", dict(ARGS))
    cat = catalog.build_catalog()

    monkeypatch.delenv(KEY, raising=False)
    off_path = tmp_path / "off.jsonl"
    off_result = _gateway(cat, off_path).call(_capability(cat, {"read_only"}), TOOL, dict(ARGS))
    assert off_result == expected
    off_events = record.read(off_path)
    assert _kinds_and_outcomes(off_events) == [("tool_call", "ok")]

    monkeypatch.setenv(KEY, "1")
    on_path = tmp_path / "on.jsonl"
    on_result = _gateway(cat, on_path).call(_capability(cat, {"read_only"}), TOOL, dict(ARGS))
    assert on_result == off_result
    assert _kinds_and_outcomes(record.read(on_path)) == _kinds_and_outcomes(off_events)


def test_write_decided_as_today_when_on(tmp_path, monkeypatch):
    """Fails if switching the setting on changes the existing decision for a write tool."""
    monkeypatch.setenv(KEY, "1")
    cat = _write_catalog()

    allowed_path = tmp_path / "allowed.jsonl"
    gw = _gateway(cat, allowed_path)
    gw.issue_consent_grant(TOOL, dict(ARGS), ttl_s=60.0)
    result = gw.call(_capability(cat, {"read_only", "idempotent_write"}), TOOL, dict(ARGS))
    assert result == synthetic_tools.call("list_invoices", dict(ARGS))
    assert _kinds_and_outcomes(record.read(allowed_path)) == [("tool_call", "ok")]

    refused_path = tmp_path / "refused.jsonl"
    with pytest.raises(Refused) as excinfo:
        _gateway(cat, refused_path).call(_capability(cat, {"read_only"}), TOOL, dict(ARGS))
    assert excinfo.value.reason == "effect_class_not_allowed"

    ungranted_path = tmp_path / "ungranted.jsonl"
    with pytest.raises(Refused) as excinfo:
        _gateway(cat, ungranted_path).call(
            _capability(cat, {"read_only", "idempotent_write"}), TOOL, dict(ARGS)
        )
    assert excinfo.value.reason == "consent_grant_missing"
    assert _kinds_and_outcomes(record.read(ungranted_path)) == [("refusal", "refused")]


def test_unknown_tool_keeps_its_existing_refusal_when_off(tmp_path, monkeypatch):
    """Fails if the write setting replaces the existing refusal of a tool not in the catalog."""
    monkeypatch.delenv(KEY, raising=False)
    cat = catalog.build_catalog()
    unknown = "ledger/not_a_tool"
    cap = _capability(cat, {"read_only"}, tools=(unknown,))
    with pytest.raises(Refused) as excinfo:
        _gateway(cat, tmp_path / "record.jsonl").call(cap, unknown, {})
    assert excinfo.value.reason == "tool_unknown_in_catalog"
    assert excinfo.value.reason != WriteRefusal.WRITES_DISABLED.value


def test_pep_write_setting_unit():
    """Fails if the decision is not: refuse a non-read-only catalog tool only while off."""
    write_cat = _write_catalog()
    assert pep_write_setting(TOOL, write_cat, False) == Decision(False, "writes_disabled")
    assert pep_write_setting(TOOL, write_cat, True).allowed
    assert pep_write_setting(TOOL, catalog.build_catalog(), False).allowed
    assert pep_write_setting("ledger/not_a_tool", write_cat, False).allowed
