# ContextForge 1.1.4 identity claims, captured verbatim

Source: ContextForge (`mcp-contextforge-gateway`) version 1.1.4, Apache-2.0.

Captured on 2026-12-26 on loopback: one ContextForge host in front of `ad-mcp serve-http`, with a
pass-through tap between them recording each `tools/call` exactly as the host sent it. The file
holds the host's `x-forwarded-user-*` headers and the call's `params._meta`, unchanged, for one
call by each of two callers.

Everything here is invented under hard rule 8:
- `alice@example.com` and `bob@example.com` are invented demo users;
- the team id and the audience are random ids from a throwaway local install;
- `throwaway_secret_hex` was generated for this capture only and signs nothing else. It is not a
  credential: it exists so a test can verify the captured signatures.

What the capture shows:
- the signed claim is an HS256 JWT with `iss` `mcpgateway-identity-propagation`, `aud` the host's
  gateway id, a 60 second lifetime, a `jti`, and the user in `id` and `email`; it has no `sub`;
- it arrives twice per call, in the header `x-forwarded-user-claims-signature` and in
  `params._meta.user.claims_signature`, as two separately signed tokens naming the same user;
- the host names the header `<prefix>-Claims-Signature`, where only the prefix is a setting.

The host's own code (`mcpgateway/services/upstream_session_registry.py`, 1.1.4) strips the header
from a reused upstream session and keeps only the `_meta` claim. No reused session occurred during
this capture, so that case is the captured `_meta` with no header, not a separate capture.

`captured_iat` and `captured_exp` are the claim's times, so a test can check expiry at a fixed
moment.
