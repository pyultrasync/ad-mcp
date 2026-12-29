"""``ad-mcp serve-http`` with a ``host_gateway`` entry: each tool call needs a claim the host signed,
and that claim's subject is the caller of every event of the call.

Hermetic: the face on 127.0.0.1, the stdio stub as the only upstream, every path under tmp_path.
Waits are on events, a barrier and bounded joins only. Synthetic data only.
"""

import json
import logging
import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx2
import jwt
import pytest
import test_http_face as face
import test_http_face_provider as provider_face
import test_kept_program_served_run as kept_run
import test_mcp_server_upstream_tools as served
from pydantic_monty import _binary
from test_kept_programs import _fetch_code

from ad_mcp import face_access, http_face, kept_programs, mcp_server, monty_executor, record
from ad_mcp.face_access import HostClaimRefusal

SECRET = "synthetic-host-secret-7d1f-" * 3
OTHER_KEY = "synthetic-other-secret-2b8e-" * 3
AUDIENCE = "synthetic-face-marker"
# Shaped like an address and like a host's own id: neither is masked, parsed or normalised.
ALICE = "Alice.Synthetic@example.com"
BOB = "host|synthetic bob"
MALLORY = "synthetic-mallory"
ARGUMENT = "synthetic-argument-marker"
ENTRY = {"audience": AUDIENCE, "secret": {"env": "SYN_HOST_SECRET"}}


def _set_top_level(tmp_path, **entries):
    """Rewrite the config as its servers plus only these top-level entries."""
    path = tmp_path / "external-server.json"
    path.write_text(json.dumps({"servers": json.loads(path.read_text())["servers"], **entries}))


@pytest.fixture(autouse=True)
def logs(tmp_path, monkeypatch):
    """One stdio upstream allowed for code runs, and the host entry; returns its calls log."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("SYN_HOST_SECRET", SECRET)
    for name in ("AD_MCP_TOOL_PIN_PATH", "AD_MCP_RECORD_PATH", "AD_MCP_WRITES_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    calls = served._configure(
        tmp_path, monkeypatch, {"alpha": {name: served._tool() for name in ("fetch", "other")}}
    )
    path = tmp_path / "external-server.json"
    config = json.loads(path.read_text())
    config["servers"]["alpha"]["code_runs_allowed"] = True
    path.write_text(json.dumps(config))
    _set_top_level(tmp_path, host_gateway=ENTRY)
    return calls["alpha"]


@pytest.fixture
def face_record(tmp_path):
    return tmp_path / "face.jsonl"


def _claim(subject=ALICE, *, key=SECRET, audience=AUDIENCE, lifetime_s=3600):
    fields = {"aud": audience, "exp": int(time.time()) + lifetime_s, "sub": subject}
    return jwt.encode(fields, key, algorithm="HS256")


def _header(claim):
    return {} if claim is None else {http_face.HOST_CLAIM_HEADER: claim}


def _post_call(line, claim, tool, arguments, meta=None, **headers):
    """The result of one tools/call, with no other request sent."""
    params = {"name": tool, "arguments": arguments}
    if meta is not None:
        params["_meta"] = meta
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    reply = provider_face._post(line["url"], line["token"], body, **_header(claim), **headers)
    assert reply.status_code == 200
    return reply.json()["result"]


def _read(path):
    return record.read(path) if path.exists() else []


def _callers(events):
    return {event["caller"] for event in events}


def _run_arguments(name):
    return {"name": name, "version": kept_programs.VERSION}


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_standard_client_lists_and_calls_as_its_subject(monkeypatch, face_record, mode):
    """Fails if a client in either mode needs a claim to list, cannot call with one, or any event
    names anyone but the claim's subject."""
    bearer = face._bearer

    async def calls(client):
        return await face._names(client), [
            await client.call_tool("alpha__fetch", {"n": 7}),
            await client.call_tool("alpha__fetch", {"n": "not a number"}),
            await client.call_tool("nope__x", {"n": 1}),
        ]

    with face._face(monkeypatch, face_record) as line:
        listed = face._connect(line, face._names, mode)
        assert _read(face_record) == []
        # The shared client helper takes its headers only from here.
        monkeypatch.setattr(face, "_bearer", lambda token: {**bearer(token), **_header(_claim())})
        names, results = face._connect(line, calls, mode)
    assert names == listed
    assert "alpha__fetch" in names
    assert [r.is_error is True for r in results] == [False, True, True]
    assert results[0].structured_content == {"n": 7}
    events = _read(face_record)
    assert [e["kind"] for e in events] == ["tool_call", "refusal", "refusal"]
    assert _callers(events) == {ALICE}


def test_one_claim_serves_two_different_calls(monkeypatch, face_record, logs):
    """Fails if a claim is bound to one call or spent by it."""
    claim = _claim()
    with face._face(monkeypatch, face_record) as line:
        for tool in ("alpha__fetch", "alpha__other"):
            assert _post_call(line, claim, tool, {"n": 1})["isError"] is False
    assert logs.read_text() == "fetch\nother\n"
    assert _callers(_read(face_record)) == {ALICE}


@pytest.mark.parametrize(
    "reason",
    [r for r in HostClaimRefusal if r is not HostClaimRefusal.DISAGREEMENT],
    ids=lambda reason: reason.value,
)
def test_bad_claim_refuses_every_tool(tmp_path, monkeypatch, face_record, logs, reason):
    """Fails if a bad claim lets any kind of tool run, or its refusal is not one empty event."""
    claim = {
        HostClaimRefusal.MISSING: lambda: None,
        HostClaimRefusal.FORGED: lambda: _claim(key=OTHER_KEY),
        HostClaimRefusal.EXPIRED: lambda: _claim(lifetime_s=-3600),
        HostClaimRefusal.OTHER_AUDIENCE: lambda: _claim(audience=f"{AUDIENCE}-other"),
        HostClaimRefusal.EMPTY_SUBJECT: lambda: _claim(""),
        HostClaimRefusal.LOCAL_SUBJECT: lambda: _claim("local"),
    }[reason]()
    kept_name = kept_run._seed(tmp_path, _fetch_code(1))
    calls = {
        "alpha__fetch": {"n": ARGUMENT},
        mcp_server.KEPT_RUN_TOOL: _run_arguments(kept_name),
        mcp_server.KEPT_SEARCH_TOOL: {"word": ARGUMENT},
    }
    with face._face(monkeypatch, face_record) as line:
        for number, (tool, arguments) in enumerate(calls.items(), start=1):
            result = _post_call(line, claim, tool, arguments)
            assert result["isError"] is True
            assert [part["text"] for part in result["content"]] == [reason.value]
            assert len(_read(face_record)) == number
    for event in _read(face_record):
        assert (event["kind"], event["outcome"]) == ("refusal", "refused")
        assert event["error_type"] == reason.value
        assert event["caller"] == http_face.HOST_CALLER
        assert event["tool"] is None
        assert event["detail"] == {}
    text = face_record.read_text(encoding="utf-8")
    absent = [ALICE, AUDIENCE, ARGUMENT, kept_name, "fetch", *calls]
    if claim is not None:
        absent += [claim, *claim.split(".")]
    assert [value for value in absent if value in text] == []
    assert not logs.exists()


def test_claim_does_not_replace_the_start_credential(monkeypatch, face_record, logs):
    """Fails if a valid claim lets in a request without this start's credential."""
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "alpha__fetch", "arguments": {"n": 1}},
    }
    with face._face(monkeypatch, face_record) as line:
        for token in (None, "wrong"):
            reply = provider_face._post(line["url"], token, body, **_header(_claim()))
            assert reply.status_code == 401
            assert reply.json() == {"refusal": "credential_missing_or_wrong"}
    assert _read(face_record) == []
    assert not logs.exists()


def test_unsigned_names_never_change_the_caller(monkeypatch, face_record):
    """Fails if a plain header or an argument names the caller, or stands in for a claim."""
    names = ("X-Forwarded-User", "X-Forwarded-Email", "Remote-User", "X-User-Id", "Caller", "Sub")
    unsigned = dict.fromkeys(names, MALLORY)
    arguments = {"n": 1, "caller": MALLORY, "sub": MALLORY}
    with face._face(monkeypatch, face_record) as line:
        accepted = _post_call(line, _claim(), "alpha__fetch", arguments, **unsigned)
        refused = _post_call(line, None, "alpha__fetch", arguments, **unsigned)
    assert accepted["isError"] is False
    assert refused["content"][0]["text"] == HostClaimRefusal.MISSING.value
    assert [(e["kind"], e["caller"]) for e in _read(face_record)] == [
        ("tool_call", ALICE),
        ("refusal", http_face.HOST_CALLER),
    ]
    assert MALLORY not in face_record.read_text(encoding="utf-8")


def test_overlapping_calls_keep_their_own_subject(monkeypatch, face_record):
    """Fails if a call in progress takes the subject of one checked beside it."""
    both_checked = threading.Barrier(2, timeout=face.WAIT_S)
    real = face_access.check_host_claim

    def check(*args):
        checked = real(*args)
        both_checked.wait()
        return checked

    monkeypatch.setattr(face_access, "check_host_claim", check)
    wanted = {"fetch": ALICE, "other": BOB}
    with face._face(monkeypatch, face_record) as line, ThreadPoolExecutor(2) as pool:
        replies = [
            pool.submit(_post_call, line, _claim(subject), f"alpha__{tool}", {"n": 1})
            for tool, subject in wanted.items()
        ]
        for reply in replies:
            assert reply.result(face.WAIT_S)["isError"] is False
    assert {(e["tool"], e["caller"]) for e in _read(face_record)} == {
        (f"alpha/{tool}", subject) for tool, subject in wanted.items()
    }


def test_kept_run_names_the_subject_and_never_holds_the_secret(
    tmp_path, monkeypatch, caplog, capfd, face_record
):
    """Fails if an event of a kept run, finished or refused, names anyone but the subject, or the
    secret or a claim reaches the record, a log, output, a reply or the sandbox."""
    caplog.set_level(logging.DEBUG)
    unreviewed = kept_run._seed(tmp_path, _fetch_code(1), reviewed=False)
    reviewed = kept_run._seed(tmp_path, _fetch_code(2))
    child_env = tmp_path / "monty-env.txt"
    wrapper = tmp_path / "monty-wrapper"
    # The probe variable shows that the child's environment really was written out.
    wrapper.write_text(
        "#!/bin/sh\n"
        f"SYN_PROBE=ran /usr/bin/env >> {shlex.quote(str(child_env))}\n"
        f'exec {shlex.quote(_binary.find_monty_binary())} "$@"\n'
    )
    wrapper.chmod(0o700)
    monkeypatch.setenv("MONTY_BIN", str(wrapper))
    sandbox_inputs = []
    real_run = monty_executor.run

    def run(*args, **kwargs):
        sandbox_inputs.append(repr((args, kwargs)))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(monty_executor, "run", run)
    claims = {ALICE: _claim(ALICE), BOB: _claim(BOB)}
    replies = []
    with face._face(monkeypatch, face_record) as line:
        for subject, name in ((ALICE, reviewed), (BOB, unreviewed)):
            replies.append(
                _post_call(line, claims[subject], mcp_server.KEPT_RUN_TOOL, _run_arguments(name))
            )
    ran, refused = replies
    assert ran["isError"] is False
    assert refused["content"][0]["text"] == "kept_not_reviewed"
    events = _read(face_record)
    assert _callers(events) == {ALICE, BOB}
    assert [e["kind"] for e in events if e["caller"] == BOB] == ["refusal"]
    assert {e["kind"] for e in events if e["caller"] == ALICE} == {
        "demand",
        "attempt",
        "tool_call",
        "result",
        "reuse_hit",
    }
    assert len(sandbox_inputs) == 1
    environment = child_env.read_text(encoding="utf-8")
    assert "SYN_PROBE=ran" in environment
    captured = capfd.readouterr()
    shown = {
        "record": face_record.read_text(encoding="utf-8"),
        "logs": caplog.text,
        "output": captured.out + captured.err,
        "replies": json.dumps(replies),
        "sandbox inputs": sandbox_inputs[0],
        "sandbox environment": environment,
    }
    for place, text in shown.items():
        for hidden in (SECRET, *claims.values()):
            assert hidden not in text, place


def test_unresolved_secret_stops_the_start(tmp_path, monkeypatch, capsys):
    """Fails if the face starts without the secret it must check claims with."""
    monkeypatch.delenv("SYN_HOST_SECRET")
    reason = provider_face._refused_start(tmp_path, monkeypatch, capsys)
    assert reason == "credential_unresolved: host_gateway.secret"


def test_entry_beside_identity_provider_stops_the_start(tmp_path, monkeypatch, capsys):
    """Fails if the face starts with two ways of naming the caller."""
    provider = {"issuer": provider_face.ISSUER, "resource": provider_face.RESOURCE}
    _set_top_level(tmp_path, host_gateway=ENTRY, identity_provider=provider)
    reason = provider_face._refused_start(tmp_path, monkeypatch, capsys, "--port", "8931")
    assert reason == "host_gateway_with_identity_provider: host_gateway"


def test_without_the_entry_a_claim_changes_nothing(tmp_path, monkeypatch, face_record):
    """Fails if a claim is read, or refuses a call, when no host gateway is configured."""
    _set_top_level(tmp_path)
    with face._face(monkeypatch, face_record) as line:
        results = [
            _post_call(line, claim, "alpha__fetch", {"n": 1})
            for claim in (None, _claim(), _claim(lifetime_s=-3600))
        ]
    assert results[0]["isError"] is False
    assert results == [results[0]] * 3
    events = _read(face_record)
    assert [e["kind"] for e in events] == ["tool_call"] * 3
    assert _callers(events) == {"local"}


# Two calls exactly as one ContextForge 1.1.4 host sent them; see the README beside the file.
CAPTURE = json.loads(
    (face.REPO / "tests/fixtures/contextforge/1.1.4/identity_claims.json").read_text("utf-8")
)
CAPTURED = {call["caller"]: call for call in CAPTURE["calls"]}
CF_ALICE, CF_BOB = CAPTURED
CF_HEADER = "X-Forwarded-User-Claims-Signature"
CF_NAMES = {
    "claim_header": CF_HEADER,
    "claim_meta": "/user/claims_signature",
    "caller_field": "id",
}
CF_EXP = CAPTURED[CF_ALICE]["captured_exp"]
CF_NOW = CAPTURED[CF_ALICE]["captured_iat"] + 1


def _signed(*, key=CAPTURE["throwaway_secret_hex"], **changes):
    """A claim for the captured audience, valid at CF_NOW unless changed."""
    return jwt.encode({"aud": CAPTURE["audience"], "exp": CF_EXP, **changes}, key, "HS256")


def _in_meta(value):
    return {"user": {"claims_signature": value}}


def _set_clock(monkeypatch, moment):
    """Fix the face's clock only; the process clock is left alone."""
    clock = SimpleNamespace(time=lambda: moment, monotonic=time.monotonic)
    monkeypatch.setattr(http_face, "time", clock)


def _set_names(tmp_path, **names):
    entry = {**ENTRY, "audience": CAPTURE["audience"], **names}
    _set_top_level(tmp_path, host_gateway=entry)


@pytest.fixture
def contextforge(tmp_path, monkeypatch, logs):
    """The captured host's secret, audience and names, at a moment its claims are valid."""
    # The key is the hex text itself, not the bytes it spells.
    monkeypatch.setenv("SYN_HOST_SECRET", CAPTURE["throwaway_secret_hex"])
    _set_names(tmp_path, **CF_NAMES)
    _set_clock(monkeypatch, CF_NOW)


def _fetch(line, headers, meta=None):
    return _post_call(line, None, "alpha__fetch", {"n": 1}, meta, **headers)


def _texts(value):
    """Every string held in nested headers or metadata."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return [text for item in value for text in _texts(item)]
    return [value] if isinstance(value, str) else []


def _assert_refused(result, reason, record_path, logs, *sent):
    """One refusal event that holds nothing of what was sent, and no upstream call."""
    assert result["isError"] is True
    assert [part["text"] for part in result["content"]] == [reason.value]
    (event,) = _read(record_path)
    assert (event["kind"], event["error_type"]) == ("refusal", reason.value)
    assert (event["caller"], event["detail"]) == (http_face.HOST_CALLER, {})
    # Shorter values ("false", "mcp") are ordinary record text and would prove nothing.
    absent = [text for text in _texts(list(sent)) if len(text) > 5]
    absent += [part for text in absent if text.startswith("eyJ") for part in text.split(".")]
    absent += [CF_ALICE, CF_BOB, ALICE, MALLORY]
    text = record_path.read_text(encoding="utf-8")
    assert [value for value in absent if value in text] == []
    assert not logs.exists()


def _assert_accepted(result, caller, record_path, logs):
    """The last event is the call, under ``caller``, and the upstream was called once."""
    assert result["isError"] is False
    event = _read(record_path)[-1]
    assert (event["kind"], event["caller"]) == ("tool_call", caller)
    assert logs.read_text() == "fetch\n"


@pytest.mark.parametrize("places", ["header", "meta", "both"])
@pytest.mark.parametrize("caller", CAPTURED)
def test_captured_call_is_recorded_under_its_caller(
    monkeypatch, face_record, logs, contextforge, caller, places
):
    """Fails if a real host's claim is not read from either place, or names anyone else."""
    call = CAPTURED[caller]
    headers = {} if places == "meta" else call["identity_headers"]
    meta = None if places == "header" else call["params_meta"]
    with face._face(monkeypatch, face_record) as line:
        result = _fetch(line, headers, meta)
    _assert_accepted(result, caller, face_record, logs)
    assert len(_read(face_record)) == 1


def test_two_valid_claims_must_name_one_caller(monkeypatch, face_record, logs, contextforge):
    """Fails if either of two disagreeing claims wins."""
    headers = CAPTURED[CF_ALICE]["identity_headers"]
    meta = CAPTURED[CF_BOB]["params_meta"]
    with face._face(monkeypatch, face_record) as line:
        result = _fetch(line, headers, meta)
    _assert_refused(result, HostClaimRefusal.DISAGREEMENT, face_record, logs, headers, meta)


CF_VALID = _signed(id=CF_ALICE)
CF_FORGED = _signed(id=CF_ALICE, key=OTHER_KEY)
CF_EXPIRED = _signed(id=CF_ALICE, exp=CF_NOW - 1)


@pytest.mark.parametrize(
    ("header", "meta", "reason"),
    [
        (CF_FORGED, CF_VALID, HostClaimRefusal.FORGED),
        (CF_VALID, CF_FORGED, HostClaimRefusal.FORGED),
        (CF_EXPIRED, CF_VALID, HostClaimRefusal.EXPIRED),
        (CF_VALID, CF_EXPIRED, HostClaimRefusal.EXPIRED),
        (CF_FORGED, CF_EXPIRED, HostClaimRefusal.FORGED),
        (CF_EXPIRED, CF_FORGED, HostClaimRefusal.EXPIRED),
        # A value that is not text is a claim that fails, not a missing one.
        (CF_VALID, 7, HostClaimRefusal.FORGED),
        (CF_VALID, None, HostClaimRefusal.FORGED),
        (CF_VALID, {}, HostClaimRefusal.FORGED),
    ],
    ids=[
        "forged_header",
        "forged_meta",
        "expired_header",
        "expired_meta",
        "forged_then_expired",
        "expired_then_forged",
        "meta_int",
        "meta_null",
        "meta_object",
    ],
)
def test_every_claim_present_must_pass(
    monkeypatch, face_record, logs, contextforge, header, meta, reason
):
    """Fails if a valid claim excuses a bad one, or the header's reason is not the first."""
    headers, meta = {CF_HEADER: header}, _in_meta(meta)
    with face._face(monkeypatch, face_record) as line:
        result = _fetch(line, headers, meta)
    _assert_refused(result, reason, face_record, logs, headers, meta)


@pytest.mark.parametrize("place", ["header", "meta"])
@pytest.mark.parametrize(
    "reason",
    [HostClaimRefusal.FORGED, HostClaimRefusal.EXPIRED, HostClaimRefusal.MISSING],
    ids=lambda reason: reason.value,
)
def test_bad_claim_in_one_place_is_refused(
    monkeypatch, face_record, logs, contextforge, place, reason
):
    """Fails if a named place accepts a bad claim, or the unsigned values beside it stand in."""
    call = CAPTURED[CF_ALICE]
    headers = dict(call["identity_headers"]) if place == "header" else {}
    user = dict(call["params_meta"]["user"]) if place == "meta" else {}
    holder, name = (headers, CF_HEADER.lower()) if place == "header" else (user, "claims_signature")
    if reason is HostClaimRefusal.FORGED:
        holder[name] = CF_FORGED
    elif reason is HostClaimRefusal.MISSING:
        del holder[name]
    else:
        _set_clock(monkeypatch, CF_EXP)
    meta = {**call["params_meta"], "user": user} if place == "meta" else None
    with face._face(monkeypatch, face_record) as line:
        result = _fetch(line, headers, meta)
    _assert_refused(result, reason, face_record, logs, headers, meta)


@pytest.mark.parametrize("fields", [{}, {"id": ""}, {"id": 7}], ids=["absent", "empty", "int"])
def test_caller_field_never_falls_back_to_sub(
    monkeypatch, face_record, logs, contextforge, fields
):
    """Fails if a claim without a usable caller field is read by its ``sub``."""
    headers = {CF_HEADER: _signed(sub=ALICE, **fields)}
    with face._face(monkeypatch, face_record) as line:
        result = _fetch(line, headers)
    _assert_refused(result, HostClaimRefusal.EMPTY_SUBJECT, face_record, logs, headers)


def test_repeated_header_is_refused(monkeypatch, face_record, logs, contextforge):
    """Fails if one copy of a header sent twice is read alone."""
    params = {"name": "alpha__fetch", "arguments": {"n": 1}}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    with face._face(monkeypatch, face_record) as line:
        headers = [
            *face._bearer(line["token"]).items(),
            ("Accept", "application/json, text/event-stream"),
            (CF_HEADER, CF_VALID),
            (CF_HEADER, CF_VALID),
        ]
        reply = httpx2.post(line["url"], headers=headers, json=body, timeout=face.WAIT_S)
    assert reply.status_code == 200
    result = reply.json()["result"]
    _assert_refused(result, HostClaimRefusal.FORGED, face_record, logs, CF_VALID)


def test_places_not_named_are_not_read(tmp_path, monkeypatch, face_record, logs, contextforge):
    """Fails if a host's own places are read without the entry naming them."""
    _set_names(tmp_path)
    call = CAPTURED[CF_ALICE]
    headers, meta = call["identity_headers"], call["params_meta"]
    with face._face(monkeypatch, face_record) as line:
        refused = _fetch(line, headers, meta)
        _assert_refused(refused, HostClaimRefusal.MISSING, face_record, logs, headers, meta)
        accepted = _fetch(line, {**headers, **_header(_signed(sub=BOB))}, meta)
    _assert_accepted(accepted, BOB, face_record, logs)


def test_naming_only_the_meta_place_keeps_the_default_header(
    tmp_path, monkeypatch, face_record, logs, contextforge
):
    """Fails if naming a metadata place stops the default header from being read."""
    _set_names(tmp_path, claim_meta=CF_NAMES["claim_meta"])
    headers, meta = _header(_signed(sub=BOB)), _in_meta(_signed(sub=ALICE))
    with face._face(monkeypatch, face_record) as line:
        refused = _fetch(line, headers, meta)
        _assert_refused(refused, HostClaimRefusal.DISAGREEMENT, face_record, logs, headers, meta)
        accepted = _fetch(line, headers)
    _assert_accepted(accepted, BOB, face_record, logs)


def test_unsigned_host_values_never_name_the_caller(monkeypatch, face_record, logs, contextforge):
    """Fails if an unsigned header or metadata field beside the claim is read as the caller."""
    call = CAPTURED[CF_ALICE]
    headers = dict.fromkeys(call["identity_headers"], MALLORY)
    user = dict.fromkeys(call["params_meta"]["user"], MALLORY)
    del headers[CF_HEADER.lower()], user["claims_signature"]
    with face._face(monkeypatch, face_record) as line:
        refused = _fetch(line, headers, {"user": user})
        _assert_refused(refused, HostClaimRefusal.MISSING, face_record, logs, headers, user)
        signed = {**user, "claims_signature": CF_VALID}
        accepted = _fetch(line, {**headers, CF_HEADER: CF_VALID}, {"user": signed})
    _assert_accepted(accepted, CF_ALICE, face_record, logs)
    assert MALLORY not in face_record.read_text(encoding="utf-8")


def test_setup_doc_names_the_entry_and_every_reason():
    """Fails if docs/SETUP.md stops stating how a host names the caller, or what is refused."""
    text = (face.REPO / "docs" / "SETUP.md").read_text(encoding="utf-8")
    heading = "### Naming the caller behind a host gateway\n"
    assert text.count(heading) == 1
    section = text.split(heading)[1].split("\n## ")[0].split("\n### ")[0]
    for phrase in (
        '"host_gateway"',
        f"`{http_face.HOST_CLAIM_HEADER}`",
        f"`{http_face.HOST_CALLER}`",
        *(f"`{reason.value}`" for reason in HostClaimRefusal),
        "can be replayed until it expires",
    ):
        assert phrase in section
