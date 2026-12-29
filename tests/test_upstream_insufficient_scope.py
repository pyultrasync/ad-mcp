"""Hermetic checks that an HTTP 403 whose WWW-Authenticate challenge carries
``error="insufficient_scope"`` gives the typed reason ``credential_insufficient_scope``, that
other 403 challenges and a 401 keep their reasons, and that no challenge text, response body
or credential reaches the failure line or the record.
"""

from pathlib import Path

import pytest
import test_external_credential_rejected as rej
import test_run_operation as base
from test_external_credential_rejected import _no_socket  # noqa: F401

from ad_mcp import external_admission, http_transport, record
from ad_mcp.external_config import Secret

_REALM = "realm-sentinel-7c1f"
_SCOPE = "scope-sentinel-7c1f"
_DESC = "desc-sentinel-7c1f"
_CHALLENGE = (
    f'Bearer realm="{_REALM}", error="insufficient_scope", '
    f'scope="{_SCOPE}", error_description="{_DESC}"'
)
_REASON = "credential_insufficient_scope"


def _run(monkeypatch, directory: Path, status: int, method: str, challenges: tuple[str, ...]):
    stub = base._configure(
        monkeypatch, directory, {"lookup": True}, rej._RejectingStub(status, method, challenges)
    )
    record_path = directory / "record.jsonl"
    argv = base._argv(base._write_op(directory), record_path, '--arg=key="k-1"')
    assert base._exit_code(argv) == 1
    return stub, record_path


def _assert_no_leak(*texts: str) -> None:
    for text in texts:
        assert external_admission.credential_in(Secret(base._SECRET), text) is False
        for sentinel in (_REALM, _SCOPE, _DESC, rej._BODY_SENTINEL):
            assert sentinel not in text


def test_kind_value():
    """Fails if the insufficient-scope kind's value or its error text changes."""
    kind = external_admission.TransportKind.INSUFFICIENT_SCOPE
    assert kind.value == _REASON
    assert str(external_admission.ExternalCallError(kind)) == _REASON


@pytest.mark.parametrize("method", ["initialize", "tools/list", "tools/call"])
def test_run_operation_403_insufficient_scope(tmp_path, monkeypatch, capsys, method):
    """Fails if a 403 insufficient_scope challenge is not typed in the line and the record."""
    stub, record_path = _run(monkeypatch, tmp_path, 403, method, (_CHALLENGE,))
    captured = capsys.readouterr()
    rej._assert_rejected(stub, method)
    assert captured.out == ""
    events = record.read(record_path)
    if method == "tools/call":
        assert captured.err == f"ad-mcp: run-operation failed: {_REASON}\n"
        assert [e["kind"] for e in events] == ["demand", "tool_call", "attempt", "result"]
        for event in events:
            if event["kind"] in ("tool_call", "attempt", "result"):
                assert event["error_type"] == _REASON
    else:
        assert captured.err == f"ad-mcp: run-operation: transport_failed: {_REASON}\n"
        assert len(events) == 1
        (event,) = events
        assert event["kind"] == "result"
        assert event["error_type"] == _REASON
        assert event["detail"] == {}
    rej._assert_authorized(stub)
    _assert_no_leak(captured.err, captured.out, record_path.read_text())


@pytest.mark.parametrize("method", ["initialize", "tools/list"])
def test_pin_entries_403_insufficient_scope(tmp_path, monkeypatch, capsys, method):
    """Fails if pin-entries does not print the typed kind, writes a file, or leaks text."""
    stub = base._configure(
        monkeypatch, tmp_path, {"lookup": True}, rej._RejectingStub(403, method, (_CHALLENGE,))
    )
    before = rej._snapshot(tmp_path)
    assert base._exit_code(["pin-entries"]) == 1
    captured = capsys.readouterr()
    rej._assert_rejected(stub, method)
    assert captured.out == ""
    assert captured.err == f"ad-mcp: pin-entries: transport_failed: {_REASON}\n"
    assert rej._snapshot(tmp_path) == before
    rej._assert_authorized(stub)
    _assert_no_leak(captured.err, captured.out)


@pytest.mark.parametrize(
    "challenge",
    [
        'Bearer error="invalid_token"',
        'Bearer error_description="insufficient_scope"',
        'Bearer error="insufficient_scope_x"',
    ],
)
@pytest.mark.parametrize("method", list(rej._NON_401))
def test_other_403_challenges_keep_reasons(tmp_path, monkeypatch, capsys, method, challenge):
    """Fails if a 403 challenge other than error=insufficient_scope changes today's reason."""
    stub, record_path = _run(monkeypatch, tmp_path, 403, method, (challenge,))
    captured = capsys.readouterr()
    rej._assert_rejected(stub, method)
    assert _REASON not in captured.err
    results = base._events(record_path, "result")
    assert [e["error_type"] for e in results] == [rej._NON_401[method][0]]
    if method == "tools/call":
        assert captured.err == rej._NON_401["tools/call"][1]


@pytest.mark.parametrize("method", ["initialize", "tools/list", "tools/call"])
def test_401_with_insufficient_scope_challenge_stays_credential_rejected(
    tmp_path, monkeypatch, capsys, method
):
    """Fails if an insufficient_scope challenge on a 401 overrides credential_rejected."""
    stub, record_path = _run(monkeypatch, tmp_path, 401, method, (_CHALLENGE,))
    captured = capsys.readouterr()
    rej._assert_rejected(stub, method)
    results = base._events(record_path, "result")
    assert [e["error_type"] for e in results] == ["credential_rejected"]
    assert _REASON not in captured.err
    assert "credential_rejected" in captured.err


def test_insufficient_scope_parser():
    """Fails if the challenge parser accepts anything but an exact error=insufficient_scope."""
    accepted = [
        ['Bearer error="insufficient_scope"'],
        ["bearer ERROR=insufficient_scope"],
        ['Basic realm="x", Bearer error="insufficient_scope", scope="a b"'],
        ['Basic realm="x"', 'Bearer error="insufficient_scope"'],
    ]
    refused = [
        [],
        [""],
        ["Bearer"],
        ['Bearer error="invalid_token"'],
        ['Bearer my_error="insufficient_scope"'],
        [r'Bearer error="invalid_token", error_description="x error=\"insufficient_scope\""'],
        ['Bearer error="Insufficient_Scope"'],
    ]
    for challenges in accepted:
        assert http_transport._insufficient_scope(challenges) is True, challenges
    for challenges in refused:
        assert http_transport._insufficient_scope(challenges) is False, challenges
