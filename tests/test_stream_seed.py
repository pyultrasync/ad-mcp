"""The registered stream seed: determinism, the pinned formula and typed refusals."""

import hashlib

import pytest

from ad_mcp.stream_seed import SeedRefusal, SeedRefused, derive

D = hashlib.sha256(b"definition").hexdigest()
M = hashlib.sha256(b"materials").hexdigest()
OTHER = hashlib.sha256(b"other").hexdigest()


def test_derive_is_deterministic_and_64_bit():
    seed = derive(D, M)
    assert derive(D, M) == seed
    assert type(seed) is int
    assert 0 <= seed < 2**64


def test_derive_pins_the_formula():
    assert derive(D, M) == int.from_bytes(hashlib.sha256(f"{D}:{M}".encode()).digest()[:8], "big")


def test_each_argument_changes_the_seed():
    assert derive(OTHER, M) != derive(D, M)
    assert derive(D, OTHER) != derive(D, M)


def test_argument_order_matters():
    assert derive(M, D) != derive(D, M)


BAD = [
    ("", SeedRefusal.EMPTY),
    ("sha256:" + D, SeedRefusal.MALFORMED),
    (D.upper(), SeedRefusal.MALFORMED),
    (D[:-1], SeedRefusal.MALFORMED),
    (D + "0", SeedRefusal.MALFORMED),
    ("g" * 64, SeedRefusal.MALFORMED),
    (None, SeedRefusal.MALFORMED),
    (123, SeedRefusal.MALFORMED),
]


@pytest.mark.parametrize(("value", "reason"), BAD)
def test_bad_definition_refused(value, reason):
    with pytest.raises(SeedRefused) as exc:
        derive(value, M)
    assert exc.value.reason is reason
    assert exc.value.field == "definition_sha256"


@pytest.mark.parametrize(("value", "reason"), BAD)
def test_bad_materials_refused(value, reason):
    with pytest.raises(SeedRefused) as exc:
        derive(D, value)
    assert exc.value.reason is reason
    assert exc.value.field == "materials_sha256"


def test_definition_checked_first():
    with pytest.raises(SeedRefused) as exc:
        derive(D.upper(), "")
    assert exc.value.reason is SeedRefusal.MALFORMED
    assert exc.value.field == "definition_sha256"
    with pytest.raises(SeedRefused) as exc:
        derive("g" * 64, M)
    assert exc.value.field == "definition_sha256"
