"""``ad-mcp serve-http`` with an ``identity_provider`` entry: only that provider's access tokens
are admitted, and a bad entry stops the face.

Hermetic: the face and the provider stub on 127.0.0.1, the stdio stub as the only upstream.
"""

import contextlib
import json
import secrets
import socket
from types import SimpleNamespace

import httpx2
import identity_provider_stub as idp
import pytest
import test_http_face as face
import test_mcp_server_upstream_tools as served
from mcp.server.auth.middleware.auth_context import get_access_token

from ad_mcp import a2a_face, cli, external_config, http_face, mcp_server, upstream_startup

ISSUER = "https://idp.example.invalid"
RESOURCE = "http://127.0.0.1:8931/mcp"
METADATA_PATH = "/.well-known/oauth-protected-resource/mcp"
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "synthetic", "version": "0"},
    },
}


@pytest.fixture(autouse=True)
def _upstream(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    for name in ("AD_MCP_TOOL_PIN_PATH", "AD_MCP_RECORD_PATH", "AD_MCP_WRITES_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    served._configure(tmp_path, monkeypatch, {"alpha": {"fetch": served._tool()}})


def _add_entry(tmp_path, entry):
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "identity_provider": entry}))


@contextlib.contextmanager
def started(tmp_path, monkeypatch):
    """The face on a real port, set up for the provider stub."""
    monkeypatch.setattr(a2a_face, "mint_token", lambda: pytest.fail("a credential was minted"))
    real_serve = http_face.serve
    with idp.running() as provider, socket.create_server(("127.0.0.1", 0)) as sock:
        port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}/mcp"
        monkeypatch.setattr(http_face, "_listen", lambda *_: sock)
        monkeypatch.setattr(
            http_face, "serve", lambda host, _, *args, **kw: real_serve(host, port, *args, **kw)
        )
        _add_entry(tmp_path, {"issuer": provider.issuer, "resource": url})
        with face._face(monkeypatch, tmp_path / "face.jsonl") as line:
            assert line == {"url": url, "authorization_server": provider.issuer}
            yield SimpleNamespace(
                provider=provider, url=url, metadata_url=url.removesuffix("/mcp") + METADATA_PATH
            )


@pytest.fixture
def running(tmp_path, monkeypatch):
    with started(tmp_path, monkeypatch) as face_run:
        yield face_run


def _post(url, token=None, body=LIST, **headers):
    headers = {"Accept": "application/json, text/event-stream", **headers}
    if token is not None:
        headers.update(face._bearer(token))
    return httpx2.post(url, json=body, headers=headers, timeout=face.WAIT_S)


def _get(url, **headers):
    return httpx2.get(url, headers=headers, timeout=face.WAIT_S)


def _assert_challenged(reply, running):
    assert reply.status_code == 401
    challenge = reply.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert challenge.split('resource_metadata="')[1].split('"')[0] == running.metadata_url
    assert _get(running.metadata_url).status_code == 200


def test_good_token_is_served_and_names_the_caller(running, monkeypatch):
    """Fails if a valid token cannot list and call, or its caller is not visible to the face."""
    callers = []
    real = mcp_server.ServedList.current

    def spied(self):
        callers.append(get_access_token())
        return real(self)

    monkeypatch.setattr(mcp_server.ServedList, "current", spied)

    async def scenario(client):
        return await face._names(client), await client.call_tool("alpha__fetch", {"n": 7})

    token = running.provider.token(running.url)
    names, result = face._connect({"url": running.url, "token": token}, scenario)
    assert "alpha__fetch" in names
    assert result.structured_content == {"n": 7}
    assert callers
    for caller in callers:
        assert (caller.subject, caller.client_id) == (idp.SUBJECT, idp.CLIENT)
        assert caller.claims == {"iss": running.provider.issuer}


def test_other_tokens_are_challenged_and_not_shown(running, capfd):
    """Fails if a bad token is admitted, gets no usable challenge or is shown anywhere."""
    provider = running.provider
    tokens = [
        provider.token(running.url, exp=1),
        provider.token("https://other.invalid"),
        provider.token(running.url, key=idp.new_key()),
        secrets.token_urlsafe(32),
    ]
    _assert_challenged(_post(running.url), running)
    shown = ""
    for token in tokens:
        reply = _post(running.url, token)
        _assert_challenged(reply, running)
        shown += reply.text + str(reply.headers)
    captured = capfd.readouterr()
    shown += captured.out + captured.err
    for token in tokens:
        assert token not in shown


def test_unreadable_provider_admits_nothing(running):
    """Fails if the face falls back to another credential when the provider cannot be read."""
    running.provider.metadata_path = "/nowhere"
    for token in (secrets.token_urlsafe(32), running.provider.token(running.url)):
        _assert_challenged(_post(running.url, token), running)


def test_every_request_needs_a_token(running):
    """Fails if one accepted request lets a later one in without a valid token."""
    good = running.provider.token(running.url)
    first = _post(running.url, good, INITIALIZE)
    assert first.status_code == 200
    session = {k: v for k, v in first.headers.items() if k.lower() == "mcp-session-id"}
    session["MCP-Protocol-Version"] = first.json()["result"]["protocolVersion"]
    assert _post(running.url, good, **session).status_code == 200
    for token in (None, running.provider.token(running.url, exp=1)):
        _assert_challenged(_post(running.url, token, **session), running)


def test_metadata_document_is_public_and_local_only(running):
    """Fails if the document is wrong or needs a token, or a foreign Host or Origin is served."""
    document = _get(running.metadata_url).json()
    assert document["resource"] == running.url
    assert document["authorization_servers"] == [running.provider.issuer]
    good = running.provider.token(running.url)
    for headers, refusal in (
        ({"Host": "attacker.example"}, "host_not_local"),
        ({"Origin": "http://attacker.example"}, "origin_not_local"),
    ):
        for reply in (_get(running.metadata_url, **headers), _post(running.url, good, **headers)):
            assert reply.status_code == 403
            assert reply.json() == {"refusal": refusal}
    local = {"Origin": running.url.removesuffix("/mcp")}
    assert _get(running.metadata_url, **local).status_code == 200
    assert _post(running.url, good, **local).status_code == 200


def _refused_start(tmp_path, monkeypatch, capsys, *options):
    """The reason text of a start refused before any upstream is opened."""
    opened = []
    monkeypatch.setattr(upstream_startup, "open_all", lambda *a, **k: opened.append(a))
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve-http", *options, "--record", str(tmp_path / "face.jsonl")])
    assert exc.value.code == 2
    assert opened == []
    captured = capsys.readouterr()
    assert captured.out == ""
    (line,) = captured.err.splitlines()
    prefix = "ad-mcp: serve-http: invalid_config: "
    assert line.startswith(prefix)
    return line.removeprefix(prefix)


INVALID = "invalid_identity_provider: identity_provider"


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        (None, INVALID),
        ("", INVALID),
        ({}, "missing_field: identity_provider.issuer"),
        ({"issuer": ISSUER}, "missing_field: identity_provider.resource"),
        (
            {"issuer": ISSUER, "resource": RESOURCE, "enabled": False},
            "unknown_field: identity_provider.enabled",
        ),
        ({"issuer": "", "resource": RESOURCE}, f"{INVALID}.issuer"),
        ({"issuer": " ", "resource": RESOURCE}, f"{INVALID}.issuer"),
        ({"issuer": None, "resource": RESOURCE}, f"{INVALID}.issuer"),
        ({"issuer": "http://idp.example.invalid", "resource": RESOURCE}, f"{INVALID}.issuer"),
        ({"issuer": ISSUER + "?a=b", "resource": RESOURCE}, f"{INVALID}.issuer"),
        ({"issuer": "https://IDP.example.invalid", "resource": RESOURCE}, f"{INVALID}.issuer"),
        ({"issuer": ISSUER, "resource": ""}, f"{INVALID}.resource"),
        (
            {"issuer": ISSUER, "resource": "http://127.0.0.1:8932/mcp"},
            "resource_not_this_face: identity_provider.resource",
        ),
    ],
)
def test_bad_entry_stops_the_face(tmp_path, monkeypatch, capsys, entry, reason):
    """Fails if a bad entry starts the face, on the start credential or otherwise."""
    _add_entry(tmp_path, entry)
    assert _refused_start(tmp_path, monkeypatch, capsys, "--port", "8931") == reason


def test_provider_needs_a_fixed_port(tmp_path, monkeypatch, capsys):
    """Fails if the face starts on a port its resource cannot name."""
    _add_entry(tmp_path, {"issuer": ISSUER, "resource": "http://127.0.0.1:0/mcp"})
    assert _refused_start(tmp_path, monkeypatch, capsys) == (
        "resource_not_this_face: identity_provider.resource"
    )


def test_repeated_entry_is_refused(tmp_path):
    """Fails if the last of two entries silently wins."""
    entry = json.dumps({"issuer": ISSUER, "resource": RESOURCE})
    path = tmp_path / "external-server.json"
    path.write_text(f'{{"identity_provider": {entry}, "identity_provider": {entry}}}')
    with pytest.raises(external_config.ConfigError) as exc:
        external_config.load_identity_provider()
    assert exc.value.reason is external_config.ConfigErrorReason.INVALID_IDENTITY_PROVIDER


def test_without_an_entry_the_start_credential_is_unchanged(tmp_path, monkeypatch):
    """Fails if the default face prints, admits or refuses anything differently."""
    with face._face(monkeypatch, tmp_path / "face.jsonl") as line:
        assert set(line) == {"url", "token"}
        assert _post(line["url"], line["token"]).status_code == 200
        wrong = _post(line["url"], "wrong")
        assert wrong.status_code == 401
        assert wrong.json() == {"refusal": "credential_missing_or_wrong"}
        assert "www-authenticate" not in wrong.headers
        metadata_url = line["url"].removesuffix("/mcp") + METADATA_PATH
        assert _get(metadata_url).status_code == 401
        assert _get(metadata_url, **face._bearer(line["token"])).status_code == 404


def test_single_server_file_takes_the_entry(tmp_path):
    """Fails if the entry changes the single upstream, or is not read beside its fields."""
    path = tmp_path / "external-server.json"
    config = {
        "endpoint": "https://upstream.example.invalid/mcp",
        "tools": {"fetch": {"read_only": True}},
        "error_marker": "SYNTHETIC_ERROR",
        "credential": {"env": "SYN_SERVE_TOKEN"},
    }
    path.write_text(json.dumps(config))
    before = external_config.load()
    assert external_config.load_identity_provider() is None
    _add_entry(tmp_path, {"issuer": ISSUER, "resource": RESOURCE})
    assert external_config.load() == before
    assert external_config.load_identity_provider() == external_config.IdentityProvider(
        ISSUER, RESOURCE
    )


def test_serve_stdio_ignores_the_entry(tmp_path, monkeypatch):
    """Fails if the entry, even a bad one, changes what serve-stdio lists."""
    before = served._listed_names(tmp_path, monkeypatch)
    assert before == ["alpha__fetch", *mcp_server.KEPT_TOOLS]
    for entry in ({"issuer": ISSUER, "resource": RESOURCE}, None):
        _add_entry(tmp_path, entry)
        assert served._listed_names(tmp_path, monkeypatch) == before
