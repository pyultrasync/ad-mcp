"""``ad-mcp serve-http``: the upstream tools over local MCP Streamable HTTP.

It serves the configured upstreams' admitted tools, the kept-program search and describe tools
and, when an upstream is declared allowed for code runs, the tool that runs one reviewed kept
program by name, over MCP Streamable HTTP on 127.0.0.1. Every upstream call and every kept run
takes the same path as ``serve-stdio``; a direct call's record session and task ids are
``mcp-http``. It lists no tool that takes or runs new model-written code.

The Host, credential and bind checks are shared with ``a2a_face``. The credential is minted per
start, printed once and never logged or recorded. It does not identify a caller (every holder is
``local``).

With an ``identity_provider`` entry in the config no credential is minted: every request to the
MCP path needs an access token that provider issued for this face (``face_access``), and the
protected resource metadata document is served without one. Every event of a call names the
token's subject as its caller (``mcp_server.build_upstream_server``); no decision reads it.

With a ``host_gateway`` entry in the config the start credential is still required, and each tool
call also needs a claim the host signed (``face_access.check_host_claim``). It is read from the
``HOST_CLAIM_HEADER`` header, unless the entry names another header, and also from the ``_meta``
place the entry names, if any; every claim present must pass. The claim field the entry names,
``sub`` by default, is the caller of that call's events; no decision reads it.
Importing this module binds nothing.
"""

from __future__ import annotations

import json
import socket
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import Any, TextIO

import uvicorn

from ad_mcp import a2a_face, external_config, face_access, mcp_server, record, upstream_startup
from ad_mcp.gateway import Refused

COMMAND = "serve-http"
MCP_PATH = "/mcp"
RUN_ID = "mcp-http"
# The request header holding the host gateway's signed claim.
HOST_CLAIM_HEADER = "Ad-Mcp-Host-Claim"
# The caller written on a claim refusal, when no subject is established.
HOST_CALLER = "host-gateway"
_STOP_GRACE_S = 5
_ABSENT = object()
_HTTP_SERVER = uvicorn.Server
# With any port, as the SDK allows on the MCP path; the metadata path needs the same check.
_LOCAL_ORIGINS = frozenset({"http://127.0.0.1", "http://localhost", "http://[::1]"})


class HttpFaceNotConfigured(Exception):
    """No external-server config is set, so there is no upstream to serve."""


class LocalGuard:
    """ASGI wrapper: each HTTP request passes a2a_face.check_local_request or is answered with
    its refusal; only then does the wrapped app see it. With ``token`` None (an identity provider
    is configured) it checks the Host and the Origin, and the wrapped app checks the token."""

    def __init__(self, app: Any, token: str | None, port: int) -> None:
        self._app = app
        self._token = token
        self._port = port

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        lowered = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if self._token is None:
            refused = a2a_face.check_local_host(lowered, port=self._port)
            origin = lowered.get("origin", "")
            if refused is None and origin and origin.rpartition(":")[0] not in _LOCAL_ORIGINS:
                refused = a2a_face.Reply(403, {"refusal": "origin_not_local"})
        else:
            refused = a2a_face.check_local_request(lowered, token=self._token, port=self._port)
        if refused is None:
            await self._app(scope, receive, send)
            return
        body = json.dumps(refused.payload).encode()
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ]
        await send({"type": "http.response.start", "status": refused.status, "headers": headers})
        await send({"type": "http.response.body", "body": body})


def _listen(host: str, port: int) -> socket.socket:
    return socket.create_server((host, port))


def _provider_auth(port: int) -> dict[str, Any]:
    """The SDK arguments that check provider tokens, or none when no provider is configured.

    The resource must be this face's own address, so ``port`` must be the fixed one it names."""
    provider = external_config.load_identity_provider()
    if provider is None:
        return {}
    own = {f"http://{name}:{port}{MCP_PATH}" for name in ("127.0.0.1", "localhost")}
    if port == 0 or provider.resource not in own:
        raise external_config.ConfigError(
            external_config.ConfigErrorReason.RESOURCE_NOT_THIS_FACE, "identity_provider.resource"
        )
    return {
        "auth": face_access.resource_server_auth(provider),
        "token_verifier": face_access.ProviderTokenVerifier(provider),
    }


def _host_caller(record_path: Path) -> Callable[[Any, Mapping[str, Any]], str] | None:
    """What names a tool call's caller from its headers and ``_meta``, or None without a
    ``host_gateway``."""
    host = external_config.load_host_gateway()
    if host is None:
        return None

    def caller(headers: Any, meta: Mapping[str, Any]) -> str:
        copies = headers.getlist(host.claim_header or HOST_CLAIM_HEADER)
        # A repeated header is one claim that fails: the joined copies are no signed claim.
        claims = [", ".join(copies)] if copies else []
        if host.claim_meta:
            value: Any = meta
            for key in host.claim_meta:
                value = value[key] if isinstance(value, dict) and key in value else _ABSENT
            if value is not _ABSENT:
                # A value that is not text is a claim that fails, never a missing one.
                claims.append(value if isinstance(value, str) else "not text")
        now = time.time()
        results = [
            face_access.check_host_claim(claim, host.secret, host.audience, now, host.caller_field)
            for claim in claims or [None]
        ]
        checked = next((r for r in results if not isinstance(r, str)), results[0])
        if isinstance(checked, str):
            if results.count(checked) == len(results):
                return checked
            checked = face_access.HostClaimRefusal.DISAGREEMENT
        # Nothing of the claim or the call goes in the event.
        record.append(
            record_path,
            record.make_event(
                kind="refusal",
                session_id=RUN_ID,
                task_id=RUN_ID,
                caller=HOST_CALLER,
                provenance_ref=f"execution:{uuid.uuid4()}",
                outcome="refused",
                error_type=checked.value,
            ),
        )
        raise Refused(checked.value)

    return caller


def serve(host: str, port: int, record_path: Path, *, out: TextIO | None = None) -> None:
    a2a_face.check_bind_host(host)
    specs = external_config.load_upstreams()
    if isinstance(specs, external_config.NotConfigured):
        raise HttpFaceNotConfigured
    host_caller = _host_caller(record_path)
    provider_auth = _provider_auth(port)
    with ExitStack() as stack:
        connected = upstream_startup.open_all(specs, stack, prefix=f"ad-mcp: {COMMAND}")
        gateway, served = mcp_server.open_upstream_gateway(
            record_path, specs, connected, command=COMMAND, run_id=RUN_ID
        )
        stack.callback(gateway.close)
        server = mcp_server.build_upstream_server(
            gateway,
            served,
            mcp_server.DEFAULT_LIFETIME_S,
            time.monotonic,
            specs=specs,
            record_path=record_path,
            kept_lookup=True,
            host_caller=host_caller,
        )
        sock = stack.enter_context(_listen(host, port))
        bound = sock.getsockname()[1]
        token = None if provider_auth else a2a_face.mint_token()
        app = server.streamable_http_app(
            streamable_http_path=MCP_PATH,
            json_response=True,
            stateless_http=True,
            host=host,
            **provider_auth,
        )
        web = _HTTP_SERVER(
            uvicorn.Config(
                LocalGuard(app, token, bound),
                log_level="warning",
                access_log=False,
                lifespan="on",
                ws="none",
                timeout_graceful_shutdown=_STOP_GRACE_S,
            )
        )
        line = {"url": f"http://127.0.0.1:{bound}{MCP_PATH}"}
        if token is None:
            line["authorization_server"] = str(provider_auth["auth"].issuer_url)
        else:
            line["token"] = token
        print(json.dumps(line), file=out or sys.stdout, flush=True)
        web.run(sockets=[sock])
