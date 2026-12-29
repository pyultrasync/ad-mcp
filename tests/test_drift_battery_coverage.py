"""Drift battery coverage guard: every product pin-change reason has a case on every reuse path.

Every product pin-change reason (tool_pins.ChangeReason | attended_reuse.MissReason) has a
drift battery case on every reuse path in drift_harness.PATHS, unless drift_harness.EXCLUDED
records why not.
"""

from enum import Enum

import drift_harness as h
import test_drift_battery_cli_rerun as cli_rerun
import test_drift_battery_kept_rerun as kept_rerun
import test_drift_battery_session_cache as session_cache

from ad_mcp.attended_reuse import MissReason
from ad_mcp.tool_pins import ChangeReason

BATTERIES = (cli_rerun, session_cache, kept_rerun)


def product_reasons() -> frozenset:
    return frozenset(ChangeReason) | frozenset(MissReason)


def battery_cases(batteries) -> frozenset:
    return frozenset((r, b.DRIFT_PATH) for b in batteries for r in b.REASONS)


def missing_pairs(reasons, excluded, cases, paths) -> list:
    return [
        (r, p)
        for r in sorted(reasons, key=lambda r: r.value)
        for p in paths
        if r not in excluded and (r, p) not in cases
    ]


def test_every_reason_has_a_case_on_every_path():
    """Fails if a product reason lacks a battery case on a reuse path and is not excluded."""
    missing = missing_pairs(product_reasons(), h.EXCLUDED, battery_cases(BATTERIES), h.PATHS)
    assert missing == [], "missing drift cases: " + ", ".join(
        f"({r.value}, {p})" for r, p in missing
    )


def test_batteries_are_the_reuse_paths():
    """Fails if the guarded battery modules do not match drift_harness.PATHS in order."""
    assert tuple(b.DRIFT_PATH for b in BATTERIES) == h.PATHS


def test_guard_reports_an_injected_reason():
    """Fails if a new reason with no battery case is not reported on every path."""

    class FakeReason(str, Enum):
        FAKE = "fake_reason"

    missing = missing_pairs(
        product_reasons() | {FakeReason.FAKE}, h.EXCLUDED, battery_cases(BATTERIES), h.PATHS
    )
    assert missing == [
        (FakeReason.FAKE, "cli_rerun"),
        (FakeReason.FAKE, "session_cache"),
        (FakeReason.FAKE, "kept_rerun"),
    ]


def test_guard_reports_a_dropped_case():
    """Fails if a battery dropping one reason on one path is not reported by name."""
    cases = battery_cases(BATTERIES) - {(ChangeReason.TOOL_REMOVED, "session_cache")}
    missing = missing_pairs(product_reasons(), h.EXCLUDED, cases, h.PATHS)
    assert missing == [(ChangeReason.TOOL_REMOVED, "session_cache")]


def test_guard_reports_a_missing_path():
    """Fails if a reuse path with no battery is not reported for every covered reason."""
    cases = battery_cases((cli_rerun,))
    missing = missing_pairs(product_reasons(), h.EXCLUDED, cases, h.PATHS)
    assert missing == [
        (r, p)
        for r in sorted(h.MUTATORS, key=lambda r: r.value)
        for p in ("session_cache", "kept_rerun")
    ]


def test_guard_reports_a_dropped_kept_rerun_case():
    """Fails if the kept-rerun battery dropping one reason is not reported by name."""
    cases = battery_cases(BATTERIES) - {(MissReason.PIN_REWRITTEN, "kept_rerun")}
    missing = missing_pairs(product_reasons(), h.EXCLUDED, cases, h.PATHS)
    assert missing == [(MissReason.PIN_REWRITTEN, "kept_rerun")]
