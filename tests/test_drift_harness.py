"""The drift harness table is held to the product's own reason enums and to their outcomes."""

import drift_harness as h
import pytest

from ad_mcp import external_config, tool_pins
from ad_mcp.attended_reuse import AttendedReuseCache, MissReason
from ad_mcp.tool_pins import ChangeReason


def test_table_keys_are_the_product_reasons_exactly():
    """Fails if a product reason is neither driven nor excluded, is both, or a key is a string."""
    assert set(h.MUTATORS) | set(h.EXCLUDED) == set(ChangeReason) | set(MissReason)
    assert set(h.MUTATORS) & set(h.EXCLUDED) == set()
    assert len(h.MUTATORS) == 7
    assert all(isinstance(k, (ChangeReason, MissReason)) for k in [*h.MUTATORS, *h.EXCLUDED])


def test_baseline_pin_is_unchanged(tmp_path, monkeypatch):
    """Fails if the baseline already drifts, so no mutator case would prove anything."""
    h.baseline(tmp_path, monkeypatch)
    pins = h.pins_path(tmp_path)
    listed = h.listing()
    assert tool_pins.diff(tool_pins.read_pins(pins, h.UPSTREAM), listed[h.UPSTREAM].values()) == ()
    spec = external_config.load_upstreams()[h.UPSTREAM]
    assert tool_pins.identity_changed(pins, h.UPSTREAM, spec) is False
    cache = AttendedReuseCache()
    recorded, ids = h.snapshot(pins)
    assert cache.record("need", "code", h.DERIVED, recorded, ids)
    assert cache.lookup("need", listed, recorded, ids).miss is None


@pytest.mark.parametrize("reason", list(h.MUTATORS), ids=lambda r: r.value)
def test_mutator_reports_its_reason(reason, tmp_path, monkeypatch):
    """Fails if a mutator does not produce exactly its own reason, or the cache still reuses."""
    root = h.baseline(tmp_path, monkeypatch)
    pins = h.pins_path(tmp_path)
    cache = AttendedReuseCache()
    recorded, ids = h.snapshot(pins)
    assert cache.record("need", "code", h.DERIVED, recorded, ids)
    assert cache.lookup("need", h.listing(), recorded, ids).miss is None
    h.MUTATORS[reason](root, pins)
    recorded2, ids2 = h.snapshot(pins)
    listed2 = h.listing()
    assert cache.lookup("need", listed2, recorded2, ids2).miss is h.expected_miss(reason)
    if isinstance(reason, ChangeReason):
        assert tool_pins.diff(
            tool_pins.read_pins(pins, h.UPSTREAM), listed2[h.UPSTREAM].values()
        ) == (tool_pins.PinChange(h.TOOL, (reason,)),)
    if reason is MissReason.IDENTITY_CHANGED:
        spec = external_config.load_upstreams()[h.UPSTREAM]
        assert tool_pins.identity_changed(pins, h.UPSTREAM, spec) is True
