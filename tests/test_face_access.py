"""The check of provider-issued access tokens. Hermetic: a loopback provider stub only."""

import asyncio
import logging
import time

import identity_provider_stub as idp
import jwt
import pytest

from ad_mcp import face_access
from ad_mcp.external_config import ConfigError, ConfigErrorReason, IdentityProvider

RESOURCE = "http://127.0.0.1:8931/mcp"
SECRET = "synthetic-shared-secret-of-enough-length"


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


@pytest.fixture
def provider():
    with idp.running() as stub:
        yield stub


def _verifier(stub):
    return face_access.ProviderTokenVerifier(IdentityProvider(stub.issuer, RESOURCE))


def _check(verifier, token):
    return asyncio.run(verifier.verify_token(token))


@pytest.mark.parametrize("audience", [RESOURCE, ["https://other.invalid", RESOURCE]])
def test_good_token_yields_the_caller_and_not_the_token(provider, audience):
    """Fails if a valid token is refused, or the credential is kept with the identity."""
    access = _check(_verifier(provider), provider.token(audience))
    assert (access.subject, access.client_id) == (idp.SUBJECT, idp.CLIENT)
    assert access.claims == {"iss": provider.issuer}
    assert access.resource == RESOURCE
    assert access.token == ""


@pytest.mark.parametrize(
    "changes",
    [
        {"exp": 1},
        {"exp": None},
        {"aud": "https://other.invalid"},
        {"aud": RESOURCE + "/"},
        {"aud": None},
        {"iss": "https://other.invalid"},
        {"iss": None},
        {"sub": None},
        {"sub": ""},
        {"nbf": int(time.time()) + 86400},
    ],
    ids=lambda changes: "-".join(f"{k}={str(v)[:8]}" for k, v in changes.items() if k != "nbf")
    or "nbf",
)
def test_wrong_claims_are_refused(provider, changes):
    """Fails if a signed token with a missing or wrong claim is accepted."""
    verifier = _verifier(provider)
    audience = changes.get("aud", RESOURCE)
    others = {k: v for k, v in changes.items() if k != "aud"}
    assert _check(verifier, provider.token(audience, **others)) is None
    assert _check(verifier, provider.token(RESOURCE)) is not None


def test_unsigned_or_wrongly_signed_tokens_are_refused(provider):
    """Fails if anything but the published key's signature is accepted."""
    verifier = _verifier(provider)
    for token in (
        "",
        "not-a-token",
        provider.token(RESOURCE, key=idp.new_key()),
        provider.token(RESOURCE, key="", algorithm="none"),
        provider.token(RESOURCE, key=SECRET, algorithm="HS256"),
    ):
        assert _check(verifier, token) is None
    assert _check(verifier, provider.token(RESOURCE)) is not None


@pytest.mark.parametrize(
    ("name", "broken"),
    [
        ("metadata_path", "/nowhere"),
        ("keys_status", 500),
        ("metadata", {"issuer": "https://other.invalid", "jwks_uri": "https://other.invalid/keys"}),
        ("metadata", []),
    ],
)
def test_provider_failure_refuses_until_it_recovers(provider, name, broken):
    """Fails if a token is accepted without the provider's keys, or a failure is remembered."""
    verifier, token = _verifier(provider), provider.token(RESOURCE)
    working = getattr(provider, name)
    setattr(provider, name, broken)
    assert _check(verifier, token) is None
    setattr(provider, name, working)
    assert _check(verifier, token) is not None


def test_plain_http_key_address_is_refused(provider):
    """Fails if keys would be fetched over plain http from a host that is not loopback."""
    verifier = _verifier(provider)
    provider.metadata["jwks_uri"] = "http://keys.invalid/keys"
    assert _check(verifier, provider.token(RESOURCE)) is None
    assert verifier._keys is None


def test_stopped_provider_refuses():
    """Fails if an unreachable provider lets a token through."""
    with idp.running() as stub:
        token = stub.token(RESOURCE)
    assert _check(_verifier(stub), token) is None


@pytest.mark.parametrize(
    "metadata_path",
    [
        "/.well-known/oauth-authorization-server/tenant",
        "/.well-known/openid-configuration/tenant",
        "/tenant/.well-known/openid-configuration",
    ],
)
def test_each_metadata_location_is_found(metadata_path):
    """Fails if a provider publishing at one of the standard locations is not found."""
    with idp.running("/tenant") as stub:
        stub.metadata_path = metadata_path
        assert _check(_verifier(stub), stub.token(RESOURCE)) is not None


def test_rotated_key_is_fetched(provider, monkeypatch):
    """Fails if a newly published key needs a restart."""
    monkeypatch.setattr(face_access.ProviderTokenVerifier, "KEY_REFETCH_COOLDOWN_S", 0.0)
    verifier = _verifier(provider)
    assert _check(verifier, provider.token(RESOURCE)) is not None
    provider.signing.clear()
    provider.publish("k2")
    assert _check(verifier, provider.token(RESOURCE, kid="k2")) is not None


def test_unknown_key_ids_do_not_refetch(provider):
    """Fails if a caller can make the face fetch the keys once per made-up key id."""
    verifier, key = _verifier(provider), idp.new_key()
    for n in range(5):
        assert _check(verifier, provider.token(RESOURCE, kid=f"unknown-{n}", key=key)) is None
    assert provider.requests.count("/keys") == 1


def test_no_part_of_a_token_is_logged(provider, caplog):
    """Fails if a log line holds any part of a presented token."""
    caplog.set_level(logging.DEBUG)
    verifier = _verifier(provider)
    tokens = [provider.token(RESOURCE), provider.token(RESOURCE, exp=1), "junkhead.junkbody.junksig"]
    assert [_check(verifier, token) is not None for token in tokens] == [True, False, False]
    assert "access token refused: ExpiredSignatureError" in caplog.text
    for token in tokens:
        for part in token.split("."):
            assert part not in caplog.text


@pytest.mark.parametrize(
    ("issuer", "resource"),
    [
        ("https://IDP.example.invalid", RESOURCE),
        ("https://idp.example.invalid:443", RESOURCE),
        ("https://idp.example.invalid", "http://127.0.0.1:80/mcp"),
    ],
)
def test_address_published_differently_is_refused(issuer, resource):
    """Fails if the published address could differ from the one compared with the token."""
    with pytest.raises(ConfigError) as exc:
        face_access.resource_server_auth(IdentityProvider(issuer, resource))
    assert exc.value.reason is ConfigErrorReason.INVALID_IDENTITY_PROVIDER


def test_algorithms_are_asymmetric_and_available():
    """Fails if a shared-secret or unsigned algorithm is allowed, or one is not installed."""
    available = jwt.algorithms.get_default_algorithms()
    assert set(face_access.ALGORITHMS) <= set(available)
    assert "none" not in face_access.ALGORITHMS
    assert not any(
        isinstance(available[name], jwt.algorithms.HMACAlgorithm)
        for name in face_access.ALGORITHMS
    )
