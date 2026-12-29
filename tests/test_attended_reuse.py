"""Unit tests for the per-invocation attended reuse cache (src/ad_mcp/attended_reuse.py)."""

from __future__ import annotations

import inspect

from ad_mcp import attended_reuse, http_transport, tool_pins
from ad_mcp.attended_reuse import AttendedReuseCache, MissReason

_SCHEMA = {"type": "object", "properties": {}}
_IDENTITY = "a" * 64
_CODE = "return await tools.alpha.fetch()"
_DERIVED = ("alpha/fetch",)


def _tool(description: str = "Fetch a value.", name: str = "fetch") -> http_transport.ListedTool:
    return http_transport.ListedTool(
        name=name,
        input_schema=_SCHEMA,
        input_schema_sha256="0" * 64,
        description=description,
        read_only_hint=True,
        annotations={"readOnlyHint": True},
    )


def _state(description: str = "Fetch a value.", identity: str | None = _IDENTITY):
    tool = _tool(description)
    listed = {"alpha": {"fetch": tool}}
    recorded = {"alpha": tool_pins.pins_of([tool])}
    identities = {"alpha": identity}
    return listed, recorded, identities


def _recorded_cache(identity: str | None = _IDENTITY) -> AttendedReuseCache:
    _, recorded, identities = _state(identity=identity)
    cache = AttendedReuseCache()
    assert cache.record("need", _CODE, _DERIVED, recorded, identities) is True
    return cache


def test_unchanged_state_hits():
    """Fails if an identical need with unchanged listing, pins and identity does not hit."""
    cache = _recorded_cache()
    found = cache.lookup("need", *_state())
    assert found.code == _CODE
    assert found.miss is None
    assert found.derived == _DERIVED


def test_listing_description_drift_misses():
    """Fails if a changed listed description does not miss as listing_drifted."""
    cache = _recorded_cache()
    listed, _, _ = _state(description="Fetch something else.")
    _, recorded, identities = _state()
    found = cache.lookup("need", listed, recorded, identities)
    assert found == attended_reuse.Lookup(None, (), MissReason.LISTING_DRIFTED)


def test_tool_absent_from_listing_misses():
    """Fails if a derived tool missing from the listing does not miss as listing_drifted."""
    cache = _recorded_cache()
    _, recorded, identities = _state()
    for listed in ({"alpha": {}}, {}):
        found = cache.lookup("need", listed, recorded, identities)
        assert found.miss is MissReason.LISTING_DRIFTED
        assert found.code is None


def test_rewritten_recorded_pin_misses():
    """Fails if a rewritten recorded pin does not miss as pin_rewritten."""
    cache = _recorded_cache()
    listed, _, identities = _state()
    _, rewritten, _ = _state(description="Fetch something else.")
    found = cache.lookup("need", listed, rewritten, identities)
    assert found == attended_reuse.Lookup(None, (), MissReason.PIN_REWRITTEN)


def test_changed_identity_misses():
    """Fails if a changed, removed or newly recorded identity does not miss as identity_changed."""
    listed, recorded, _ = _state()
    cache = _recorded_cache()
    for identities in ({"alpha": "b" * 64}, {"alpha": None}, {}):
        found = cache.lookup("need", listed, recorded, identities)
        assert found.miss is MissReason.IDENTITY_CHANGED
    none_cache = _recorded_cache(identity=None)
    found = none_cache.lookup("need", listed, recorded, {"alpha": _IDENTITY})
    assert found == attended_reuse.Lookup(None, (), MissReason.IDENTITY_CHANGED)
    assert none_cache.lookup("need", listed, recorded, {"alpha": None}).code == _CODE


def test_different_need_text_not_recorded():
    """Fails if a need text that is not exactly equal is treated as recorded."""
    cache = _recorded_cache()
    for other in ("need ", "Need", " need"):
        found = cache.lookup(other, *_state())
        assert found == attended_reuse.Lookup(None, (), MissReason.NOT_RECORDED)
        assert cache.derived_of(other) == ()


def test_record_without_pin_stores_nothing():
    """Fails if record stores an entry when a derived tool has no recorded pin."""
    listed, recorded, identities = _state()
    cache = AttendedReuseCache()
    derived = ("alpha/fetch", "alpha/missing")
    assert cache.record("need", _CODE, derived, recorded, identities) is False
    assert cache.lookup("need", listed, recorded, identities).miss is MissReason.NOT_RECORDED
    assert cache.derived_of("need") == ()
    assert cache.record("need", _CODE, ("beta/fetch",), recorded, {"beta": None}) is False
    assert cache.lookup("need", listed, recorded, identities).miss is MissReason.NOT_RECORDED


def test_fresh_cache_is_empty():
    """Fails if a fresh cache returns anything but not_recorded and no derived tools."""
    cache = AttendedReuseCache()
    assert cache.lookup("need", *_state()) == attended_reuse.Lookup(
        None, (), MissReason.NOT_RECORDED
    )
    assert cache.derived_of("need") == ()


def test_no_persistence():
    """Fails if the cache grows a persistence method or the module source touches files."""
    public = {
        name
        for name, _ in inspect.getmembers(AttendedReuseCache, inspect.isfunction)
        if not name.startswith("_")
    }
    assert public == {"record", "lookup", "derived_of"}
    source = inspect.getsource(attended_reuse)
    for banned in ("open(", "write", "Path", "os."):
        assert banned not in source


def test_record_deep_copies_pins():
    """Fails if mutating the caller's pins after record changes the lookup outcome."""
    listed, recorded, identities = _state()
    cache = AttendedReuseCache()
    assert cache.record("need", _CODE, _DERIVED, recorded, identities) is True
    recorded["alpha"]["fetch"][tool_pins.DESCRIPTION] = "f" * 64
    _, fresh, _ = _state()
    found = cache.lookup("need", listed, fresh, identities)
    assert found.code == _CODE
    assert found.miss is None
