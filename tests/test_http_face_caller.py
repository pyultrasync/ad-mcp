"""Every event of an ``ad-mcp serve-http`` call names that call's signed-in caller, the subject of
its access token; every other start keeps the fixed caller ``local``.

Hermetic: the face and the provider stub on 127.0.0.1, the stdio stub as the only upstream, every
path under tmp_path. Waits are on events and bounded joins only. Synthetic data only.
"""

import json
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import test_http_face as face
import test_http_face_provider as provider_face
import test_kept_program_served_run as kept_run
import test_mcp_server_upstream_tools as served
from mcp.server.auth.provider import AccessToken
from test_kept_programs import _fetch_code
from test_run_operation_named_upstreams import _repin

from ad_mcp import (
    cli,
    kept_programs,
    mcp_server,
    record,
    result_masking,
    spend_ledger,
    tool_pins,
)
from ad_mcp.gateway import MASKING_FAILED, Gateway

# Shaped like an address and like a provider's own id: neither is masked, parsed or normalised.
ALICE = "Alice.Synthetic@example.com"
BOB = "idp|synthetic bob"
LOCAL = "local"
RESULT_EMAIL = "jane.doe@example.com"
EVENT_KEYS = set(
    record.make_event(kind="refusal", session_id="s", task_id="t", caller="c", provenance_ref="p")
)


@pytest.fixture(autouse=True)
def logs(tmp_path, monkeypatch):
    """One stdio upstream, declared allowed for code runs; returns its calls log by name."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    for name in ("AD_MCP_TOOL_PIN_PATH", "AD_MCP_RECORD_PATH", "AD_MCP_WRITES_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    fetched = {
        "content": [{"type": "text", "text": RESULT_EMAIL}],
        "structuredContent": {"n": 1},
    }
    calls = served._configure(
        tmp_path,
        monkeypatch,
        {"alpha": {name: served._tool() for name in ("fetch", "other", "writer")}},
        read_only={"alpha": {"writer": False}},
        results={"alpha": {"fetch": fetched}},
    )
    path = tmp_path / "external-server.json"
    config = json.loads(path.read_text())
    config["servers"]["alpha"]["code_runs_allowed"] = True
    path.write_text(json.dumps(config))
    return calls


def _read(path):
    return record.read(path) if path.exists() else []


def _callers(events):
    return {event["caller"] for event in events}


def _kinds(events):
    return {event["kind"] for event in events}


def _post_call(url, token, tool, arguments):
    """The HTTP reply to one tools/call, with no other request sent."""
    params = {"name": tool, "arguments": arguments}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    return provider_face._post(url, token, body)


def _kept_arguments(name):
    return {"name": name, "version": kept_programs.VERSION}


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_every_event_names_its_own_caller(tmp_path, monkeypatch, mode):
    """Fails if any event of a direct call names anyone but that call's token subject."""
    monkeypatch.setenv("AD_MCP_WRITES_ENABLED", "1")
    face_record = tmp_path / "face.jsonl"

    async def scenario(client):
        return [
            await client.call_tool("alpha__fetch", {"n": 1}),
            await client.call_tool("alpha__writer", {"n": 1}),
            await client.call_tool("alpha__fetch", {"n": "not a number"}),
            await client.call_tool("nope__x", {"n": 1}),
        ]

    with provider_face.started(tmp_path, monkeypatch) as run:
        for subject in (ALICE, BOB, ALICE):
            before = len(_read(face_record))
            token = run.provider.token(run.url, sub=subject)
            results = face._connect({"url": run.url, "token": token}, scenario, mode)
            assert [r.is_error is True for r in results] == [False, False, True, True]
            assert results[0].content[0].text == "<EMAIL_ADDRESS>"
            events = _read(face_record)[before:]
            assert _callers(events) == {subject}
            assert _kinds(events) == {
                "tool_call",
                "result_masked",
                "upstream_write_forwarded",
                "refusal",
            }
            assert [e["error_type"] for e in events if e["kind"] == "refusal"] == [
                "upstream_invalid_args",
                "tool_not_in_capability",
            ]


def test_code_mode_events_name_the_caller(tmp_path, monkeypatch):
    """Fails if any event of a kept run, finished or refused, names anyone but its caller."""
    face_record = tmp_path / "face.jsonl"
    unreviewed = kept_run._seed(tmp_path, _fetch_code(1), reviewed=False)
    unverified = kept_run._seed(tmp_path, _fetch_code(2))
    # Last: each signing trusts a new key, which leaves the approval above unverified.
    good = kept_run._seed(tmp_path, kept_run._TEXT_CODE)
    absent = f"{kept_programs.NAME_PREFIX}absent"
    ran = {"demand", "attempt", "tool_call", "result", "reuse_hit"}

    def broken(value):
        raise RuntimeError("synthetic masking failure")

    cases = [
        (good, None, None, ran | {"result_masked"}),
        (unreviewed, None, "kept_not_reviewed", {"refusal"}),
        (unverified, None, "signature_invalid", {"refusal"}),
        (absent, None, "kept_not_found", {"refusal"}),
        (good, (result_masking, "mask_value", broken), MASKING_FAILED, ran | {"refusal"}),
        (good, (spend_ledger, "DEFAULT_BOUND", 0), spend_ledger.REFUSAL_REASON, {"result"}),
        (
            good,
            (tool_pins, "identity_changed", lambda *a, **k: True),
            "discovered_identity_changed",
            {"result"},
        ),
    ]
    with provider_face.started(tmp_path, monkeypatch) as run:
        for subject in (ALICE, BOB):
            token = run.provider.token(run.url, sub=subject)
            for name, patch, reason, kinds in cases:
                before = len(_read(face_record))
                with monkeypatch.context() as patched:
                    if patch is not None:
                        patched.setattr(*patch)
                    reply = _post_call(
                        run.url, token, mcp_server.KEPT_RUN_TOOL, _kept_arguments(name)
                    )
                result = reply.json()["result"]
                assert result["isError"] is (reason is not None)
                if reason is not None:
                    assert result["content"][0]["text"] == reason
                events = _read(face_record)[before:]
                assert (_kinds(events), _callers(events)) == (kinds, {subject})


def test_overlapping_calls_keep_their_own_caller(tmp_path, monkeypatch):
    """Fails if a call in progress takes the caller of one that arrived after it."""
    both_arrived = threading.Event()
    arrived = []
    real_access, real_call = mcp_server.get_access_token, Gateway.call_direct

    def access():
        found = real_access()
        arrived.append(found.subject)
        if len(arrived) == 2:
            both_arrived.set()
        return found

    def call_direct(self, *args, **kwargs):
        assert both_arrived.wait(face.WAIT_S), "the second request did not arrive"
        return real_call(self, *args, **kwargs)

    monkeypatch.setattr(mcp_server, "get_access_token", access)
    monkeypatch.setattr(Gateway, "call_direct", call_direct)
    face_record = tmp_path / "face.jsonl"
    wanted = {"fetch": ALICE, "other": BOB}
    with provider_face.started(tmp_path, monkeypatch) as run, ThreadPoolExecutor(2) as pool:
        replies = [
            pool.submit(
                _post_call,
                run.url,
                run.provider.token(run.url, sub=subject),
                f"alpha__{tool}",
                {"n": 1},
            )
            for tool, subject in wanted.items()
        ]
        for reply in replies:
            assert reply.result(face.WAIT_S).json()["result"]["isError"] is False
    assert sorted(arrived) == sorted(wanted.values())
    assert {(e["tool"], e["caller"]) for e in _read(face_record)} == {
        (f"alpha/{tool}", subject) for tool, subject in wanted.items()
    }


def test_record_holds_no_token_and_no_other_claim(tmp_path, monkeypatch):
    """Fails if the record keeps the token, a part of it, or any claim but the subject."""
    claims = {
        "client_id": "sentinel-client",
        "azp": "sentinel-azp",
        "email": "sentinel-email@example.com",
        "name": "sentinel-name",
        "scope": "sentinel-scope",
        "jti": "sentinel-jti",
    }
    face_record = tmp_path / "face.jsonl"
    with provider_face.started(tmp_path, monkeypatch) as run:
        token = run.provider.token(run.url, sub=ALICE, **claims)
        for tool in ("alpha__fetch", "nope__x"):
            assert _post_call(run.url, token, tool, {"n": 1}).status_code == 200
    text = face_record.read_text(encoding="utf-8")
    assert _callers(_read(face_record)) == {ALICE}
    for absent in (token, *token.split("."), *claims.values(), run.provider.issuer, run.url):
        assert absent not in text


def test_token_without_a_subject_is_never_recorded_as_local(tmp_path, monkeypatch, logs):
    """Fails if a call whose caller has no identifier is sent on, or recorded under any name."""
    face_record = tmp_path / "face.jsonl"
    with provider_face.started(tmp_path, monkeypatch) as run:
        for subject in (None, ""):
            token = run.provider.token(run.url, sub=subject)
            assert _post_call(run.url, token, "alpha__fetch", {"n": 1}).status_code == 401
        good = run.provider.token(run.url)
        for subject in (None, ""):
            access = AccessToken(token="", client_id="synthetic", scopes=[], subject=subject)
            monkeypatch.setattr(mcp_server, "get_access_token", lambda access=access: access)
            reply = _post_call(run.url, good, "alpha__fetch", {"n": 1}).json()
            assert "error" in reply
            assert "result" not in reply
    assert _read(face_record) == []
    assert not logs["alpha"].exists()


@pytest.mark.parametrize("start", ["stdio", "stdio_with_provider_entry", "start_credential"])
def test_stdio_and_the_start_credential_keep_the_fixed_caller(tmp_path, monkeypatch, start):
    """Fails if a call with no signed-in caller is not ``local``, or an event's keys change."""
    good = kept_run._seed(tmp_path, kept_run._TEXT_CODE)

    async def scenario(client):
        return [
            await client.call_tool("alpha__fetch", {"n": 1}),
            await client.call_tool("nope__x", {"n": 1}),
            await client.call_tool(mcp_server.KEPT_RUN_TOOL, _kept_arguments(good)),
        ]

    record_path = tmp_path / "r.jsonl"
    if start == "start_credential":
        with face._face(monkeypatch, record_path) as line:
            results = face._connect(line, scenario)
    else:
        if start == "stdio_with_provider_entry":
            entry = {"issuer": provider_face.ISSUER, "resource": provider_face.RESOURCE}
            provider_face._add_entry(tmp_path, entry)
        (results,) = served._through_cli(tmp_path, monkeypatch, scenario)
    assert [r.is_error is True for r in results] == [False, True, False]
    events = _read(record_path)
    assert _callers(events) == {LOCAL}
    assert {"tool_call", "result_masked", "refusal", "reuse_hit", "result"} <= _kinds(events)
    assert len(EVENT_KEYS) == 19
    for event in events:
        assert set(event) == EVENT_KEYS


def test_commands_keep_the_fixed_caller(tmp_path, monkeypatch):
    """Fails if a command line run records any caller but ``local``."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    _repin(tmp_path, "alpha")
    good = kept_run._seed(tmp_path, kept_run._TEXT_CODE)
    kept_record, example_record = tmp_path / "kept.jsonl", tmp_path / "example.jsonl"
    kept_argv = ["run-attended-code", "--kept", good, kept_programs.VERSION]
    cli.main([*kept_argv, "--record", str(kept_record)])
    cli.main(["run-example", "--record", str(example_record)])
    assert "reuse_hit" in _kinds(_read(kept_record))
    for path in (kept_record, example_record):
        events = _read(path)
        assert {"tool_call", "result"} <= _kinds(events)
        assert _callers(events) == {LOCAL}
