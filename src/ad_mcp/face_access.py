"""Provider-issued access tokens for ``ad-mcp serve-http``.

``ProviderTokenVerifier`` decides whether a bearer token was signed by the configured identity
provider for this face; ``resource_server_auth`` gives the MCP SDK the settings from which it
builds the protected resource metadata document and the 401 challenge naming it. Every address
comes from the operator's config or the provider's own metadata, never from a token. Importing
this module opens no connection. ``check_host_claim`` checks the signed claim by which a host
gateway names the caller.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from enum import Enum
from typing import Any

import httpx2
import jwt
from mcp.client.auth.utils import build_oauth_authorization_server_metadata_discovery_urls
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings

from ad_mcp.external_config import (
    ConfigError,
    ConfigErrorReason,
    IdentityProvider,
    Secret,
    _endpoint,
)

# Asymmetric only, fixed here: a token's own header never widens it.
ALGORITHMS = (
    "RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"
)  # fmt: skip

# The one algorithm a host claim may be signed with; the claim's own header never widens it.
HOST_CLAIM_ALGORITHM = "HS256"
# The subject no host claim may name: the caller recorded when nobody is named.
LOCAL_SUBJECT = "local"

logger = logging.getLogger(__name__)


class HostClaimRefusal(Enum):
    """Why a host claim was refused. Not a str, so it is never taken for a subject."""

    MISSING = "host_claim_missing"
    FORGED = "host_claim_forged"
    EXPIRED = "host_claim_expired"
    OTHER_AUDIENCE = "host_claim_other_audience"
    EMPTY_SUBJECT = "host_claim_empty_subject"
    LOCAL_SUBJECT = "host_claim_local_subject"
    # Two valid claims of one call name different callers; never returned by check_host_claim,
    # which sees one claim.
    DISAGREEMENT = "host_claim_disagreement"


def check_host_claim(
    claim: str | None, secret: Secret, audience: str, now: float, caller_field: str = "sub"
) -> str | HostClaimRefusal:
    """The caller the claim names in ``caller_field``, or why it is refused; never raises."""
    if not claim:
        return HostClaimRefusal.MISSING
    try:
        # Signature only: PyJWT's other checks read the machine clock and accept lists.
        fields = jwt.decode(
            claim,
            secret.reveal(),
            algorithms=[HOST_CLAIM_ALGORITHM],
            options={
                f"verify_{name}": False
                for name in ("exp", "nbf", "iat", "aud", "iss", "sub", "jti")
            },
        )
    except Exception:  # noqa: BLE001 - fail closed; the error may quote the claim
        return HostClaimRefusal.FORGED
    expiry = fields.get("exp")
    if type(expiry) is not int or now >= expiry:
        return HostClaimRefusal.EXPIRED
    if fields.get("aud") != audience:
        return HostClaimRefusal.OTHER_AUDIENCE
    subject = fields.get(caller_field)
    if type(subject) is not str or subject == "":
        return HostClaimRefusal.EMPTY_SUBJECT
    if subject == LOCAL_SUBJECT:
        return HostClaimRefusal.LOCAL_SUBJECT
    return subject


def resource_server_auth(provider: IdentityProvider) -> AuthSettings:
    """The SDK settings for this face; refuses an address the SDK would publish differently from
    the one compared with the token."""
    try:
        auth = AuthSettings(
            issuer_url=provider.issuer,
            resource_server_url=provider.resource,
            # ProviderTokenVerifier checks the audience itself.
            validate_token_resource=False,
        )
    except ValueError:
        raise ConfigError(
            ConfigErrorReason.INVALID_IDENTITY_PROVIDER, "identity_provider"
        ) from None
    for name, published, configured in (
        ("issuer", auth.issuer_url, provider.issuer),
        ("resource", auth.resource_server_url, provider.resource),
    ):
        if str(published) != configured:
            raise ConfigError(
                ConfigErrorReason.INVALID_IDENTITY_PROVIDER, f"identity_provider.{name}"
            )
    return auth


class ProviderTokenVerifier(TokenVerifier):
    """Accepts a token only when the provider's published key signed it, it names this issuer and
    this resource, and it has not expired. Any failure, the provider's included, refuses it."""

    FETCH_TIMEOUT_S = 5.0
    # At most one key fetch per this many seconds for unknown key ids.
    KEY_REFETCH_COOLDOWN_S = 30.0

    def __init__(self, provider: IdentityProvider) -> None:
        self._provider = provider
        self._lock = threading.Lock()
        self._keys: jwt.PyJWKClient | None = None

    async def verify_token(self, token: str) -> AccessToken | None:
        # Off the event loop: the first check and a key refresh fetch from the provider.
        try:
            return await asyncio.to_thread(self._verify, token)
        except Exception as error:  # noqa: BLE001 - fail closed; the kind only, never the token
            logger.warning("access token refused: %s", type(error).__name__)
            return None

    def _verify(self, token: str) -> AccessToken:
        header = jwt.get_unverified_header(token)
        if header.get("alg") not in ALGORITHMS:
            raise jwt.InvalidAlgorithmError
        key = self._key_client().get_signing_key(header.get("kid"))
        claims = jwt.decode(
            token,
            key,
            algorithms=ALGORITHMS,
            audience=self._provider.resource,
            issuer=self._provider.issuer,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
        subject = claims["sub"]
        if subject == "":
            raise jwt.InvalidSubjectError
        client = claims.get("client_id", claims.get("azp"))
        return AccessToken(
            token="",  # the identity is kept, the credential is not
            client_id=client if type(client) is str and client != "" else subject,
            scopes=[],
            expires_at=int(claims["exp"]),
            resource=self._provider.resource,
            subject=subject,
            claims={"iss": claims["iss"]},
        )

    def _key_client(self) -> jwt.PyJWKClient:
        with self._lock:
            if self._keys is None:
                metadata = self._metadata()
                if metadata["issuer"] != self._provider.issuer:
                    raise jwt.InvalidIssuerError
                self._keys = jwt.PyJWKClient(
                    _endpoint(metadata["jwks_uri"]),
                    timeout=self.FETCH_TIMEOUT_S,
                    cooldown_duration=self.KEY_REFETCH_COOLDOWN_S,
                )
            return self._keys

    def _metadata(self) -> dict[str, Any]:
        """The provider's metadata, from the first location that does not answer 4xx."""
        with httpx2.Client(timeout=self.FETCH_TIMEOUT_S) as http:
            for url in build_oauth_authorization_server_metadata_discovery_urls(
                self._provider.issuer, self._provider.resource
            ):
                reply = http.get(url)
                if not reply.is_client_error:
                    break
            return reply.raise_for_status().json()
