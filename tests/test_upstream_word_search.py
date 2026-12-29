"""The model-free word search over admitted upstream tools (ad_mcp.upstream_word_search).

Hermetic: the upstream listing is a monkeypatched ``list_upstream_tools.open_spec`` returning
invented tools; no network, no subprocess; every path is under tmp_path.
"""

import contextlib
import inspect
import json
import sys
from pathlib import Path

import pytest

from ad_mcp import (
    external_config,
    http_transport,
    list_upstream_tools,
    mcp_server,
    tool_pins,
    upstream_word_search,
)
from ad_mcp.upstream_word_search import (
    UpstreamFailureReason,
    UpstreamSearchRefusal,
    UpstreamSearchRefused,
)

_SCHEMA = {"type": "object", "properties": {}}
_FAIL = object()


def _tool(name: str, description: str | None) -> http_transport.ListedTool:
    return http_transport.ListedTool(name, dict(_SCHEMA), "x", description=description)


def _specs(tmp_path: Path, servers: dict[str, dict[str, bool]]):
    """Each upstream maps to its configured {tool: read_only}."""
    config = {
        name: {
            "transport": "stdio",
            "command": sys.executable,
            "args": [],
            "tools": {t: {"read_only": ro} for t, ro in flags.items()},
            "error_marker": "SYNTHETIC_ERROR",
            "credential": {"env": "SYN_LIST_TOKEN"},
        }
        for name, flags in servers.items()
    }
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": config}))
    return external_config.load_upstreams(
        {external_config.CONFIG_ENV: str(path), "SYN_LIST_TOKEN": "synthetic-token"}
    )


class _Fake:
    def __init__(self, listings: dict):
        self.listings = listings
        self.calls = 0

    @contextlib.contextmanager
    def open_spec(self, spec):
        self.calls += 1
        listed = self.listings[spec.name]
        if listed is _FAIL:
            raise http_transport.HttpTransportError("synthetic_start_failed")
        yield _Session(listed)


class _Session:
    def __init__(self, listed):
        self._listed = listed

    def list_tools(self):
        return list(self._listed)


@pytest.fixture
def fake(monkeypatch):
    def install(listings: dict) -> _Fake:
        f = _Fake(listings)
        monkeypatch.setattr(list_upstream_tools, "open_spec", f.open_spec)
        return f

    return install


def _pin(pin_path: Path, name: str, listed) -> None:
    tool_pins.write_pins(pin_path, name, tool_pins.pins_of(listed))


def _pairs(result) -> set[tuple[str, str]]:
    return {(m.upstream, m.tool) for m in result.matches}


def test_returns_matching_admitted_tools_in_order(tmp_path, fake):
    alpha = [
        _tool("find_invoice", "look up an invoice"),  # name 2 + description 1 = 3
        _tool("list_items", "every invoice item"),  # description 1
        _tool("unrelated", "nothing to see"),  # no word
    ]
    beta = [
        _tool("lookup", "an invoice summary"),  # description 1
        _tool("invoice_total", None),  # name 2
    ]
    specs = _specs(
        tmp_path,
        {
            "alpha": {"find_invoice": True, "list_items": True, "unrelated": True},
            "beta": {"lookup": True, "invoice_total": True},
        },
    )
    pin_path = tmp_path / "pins.json"
    _pin(pin_path, "alpha", alpha)
    _pin(pin_path, "beta", beta)
    fake({"alpha": alpha, "beta": beta})

    first = upstream_word_search.search("Invoice", specs, pin_path, False)
    second = upstream_word_search.search("Invoice", specs, pin_path, False)

    assert first == second
    assert first.failures == ()
    assert [(m.upstream, m.tool, m.score) for m in first.matches] == [
        ("alpha", "find_invoice", 3),
        ("beta", "invoice_total", 2),
        ("alpha", "list_items", 1),
        ("beta", "lookup", 1),
    ]
    assert first.matches[-1].description == "an invoice summary"
    assert first.matches[1].description == ""


@pytest.mark.parametrize("writes_enabled", [False, True])
def test_only_admitted_tools_are_returned(tmp_path, fake, writes_enabled):
    listed = [
        _tool("ro_pinned", "ledger report"),
        _tool("ro_unpinned", "ledger report"),
        _tool("w_pinned", "ledger report"),
        _tool("w_unpinned", "ledger report"),
    ]
    specs = _specs(
        tmp_path,
        {
            "gamma": {
                "ro_pinned": True,
                "ro_unpinned": True,
                "w_pinned": False,
                "w_unpinned": False,
            }
        },
    )
    pin_path = tmp_path / "pins.json"
    _pin(pin_path, "gamma", [t for t in listed if t.name.endswith("_pinned")])
    fake({"gamma": listed})

    result = upstream_word_search.search("ledger", specs, pin_path, writes_enabled)
    admitted = mcp_server._admitted_pairs(
        [("gamma", tuple(listed))], specs, pin_path, writes_enabled
    )

    found = _pairs(result)
    assert found <= set(admitted)
    assert ("gamma", "ro_unpinned") not in found
    assert ("gamma", "w_unpinned") not in found
    assert ("gamma", "ro_pinned") in found
    if writes_enabled:
        assert (("gamma", "w_pinned") in found) == (("gamma", "w_pinned") in admitted)
    else:
        assert found == {("gamma", "ro_pinned")}


@pytest.mark.parametrize("query", ["", "   ", "\t\n"])
def test_empty_query_refused_before_any_open(tmp_path, fake, query):
    specs = _specs(tmp_path, {"alpha": {"a": True}})
    f = fake({"alpha": [_tool("a", "a")]})

    with pytest.raises(UpstreamSearchRefused) as caught:
        upstream_word_search.search(query, specs, None, False)

    assert caught.value.reason is UpstreamSearchRefusal.QUERY_EMPTY
    assert f.calls == 0


def test_failing_upstream_reported_others_still_match(tmp_path, fake):
    good = [_tool("ledger_read", "read the ledger")]
    specs = _specs(tmp_path, {"broken": {"x": True}, "good": {"ledger_read": True}})
    pin_path = tmp_path / "pins.json"
    _pin(pin_path, "good", good)
    fake({"broken": _FAIL, "good": good})

    result = upstream_word_search.search("ledger", specs, pin_path, False)

    assert [(f.upstream, f.reason, f.kind) for f in result.failures] == [
        ("broken", UpstreamFailureReason.TRANSPORT_FAILED, "synthetic_start_failed")
    ]
    assert _pairs(result) == {("good", "ledger_read")}


def test_search_writes_no_pin(tmp_path, fake):
    listed = [_tool("ledger_read", "read the ledger"), _tool("ledger_new", "new ledger")]
    specs = _specs(tmp_path, {"alpha": {"ledger_read": True, "ledger_new": True}})
    pin_path = tmp_path / "pins.json"
    _pin(pin_path, "alpha", listed[:1])
    fake({"alpha": listed})
    before = pin_path.read_bytes()

    upstream_word_search.search("ledger", specs, pin_path, False)
    assert pin_path.read_bytes() == before

    missing = tmp_path / "absent-pins.json"
    result = upstream_word_search.search("ledger", specs, missing, False)
    assert not missing.exists()
    assert result.matches == ()


def test_module_reads_no_process_variable_setting_or_model():
    source = inspect.getsource(upstream_word_search)
    for forbidden in ("environ", "getenv", "load_settings", "cs_model_client"):
        assert forbidden not in source
