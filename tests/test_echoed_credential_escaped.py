"""Hermetic checks that a credential echoed back in JSON-escaped form is still caught.

A credential holding a double quote or a backslash is written differently once JSON escapes
it; these tests plant such credentials and check that results and error details carrying
them are refused or excluded, reusing the stubs and helpers of tests/test_run_operation.py
and tests/test_sandbox_never_sees_echoed_credential.py.
"""

import json
import socket
from typing import Any

import pytest
import test_run_operation as base
import test_sandbox_never_sees_echoed_credential as echo

from ad_mcp import error_detail, external_admission, monty_executor
from ad_mcp.external_config import ErrorDetailLocations, Secret

_QUOTE = 'planted-cred"quote-7c1a'
_BACKSLASH = 'planted-cred\\back-8d2b'
_NON_ASCII = 'planted-créd-9e3c'
_ESCAPING = [_QUOTE, _BACKSLASH]


def _escaped(secret: str) -> str:
    return json.dumps(secret)[1:-1]


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch):
    attempts: list[str] = []

    def _refuse(name: str):
        def refuse(*args: Any, **kwargs: Any) -> None:
            attempts.append(name)
            raise AssertionError(f"hermetic test attempted {name}")

        return refuse

    monkeypatch.setattr(socket.socket, "connect", _refuse("socket.connect"))
    monkeypatch.setattr(socket, "create_connection", _refuse("socket.create_connection"))
    yield
    assert attempts == []


@pytest.mark.parametrize("secret", [_QUOTE, _BACKSLASH, _NON_ASCII])
def test_credential_in_matches_raw_and_escaped_forms(secret):
    for value in (
        {"echo": secret},
        {"echo": f"x={secret};"},
        {"echo": json.dumps(secret, ensure_ascii=False)[1:-1]},
        {"echo": json.dumps(secret)[1:-1]},
        [secret],
    ):
        assert external_admission.credential_in(Secret(secret), value) is True
    unrelated = {"echo": "unrelated", "value": 7}
    assert external_admission.credential_in(Secret(secret), unrelated) is False


@pytest.mark.parametrize("secret", _ESCAPING)
def test_error_detail_excludes_escaping_credential(secret):
    found = error_detail.extract(
        {"error": {"code": secret, "status": 429, "retryable": True}},
        ErrorDetailLocations(
            code=("error", "code"), status=("error", "status"), retryable=("error", "retryable")
        ),
        Secret(secret),
    )
    assert found["excluded"] == {"code": "error_detail_contains_credential"}
    assert secret not in json.dumps(found)
    assert _escaped(secret) not in json.dumps(found)


@pytest.mark.parametrize("secret", _ESCAPING)
def test_sandbox_never_sees_escaping_credential_in_result(tmp_path, monkeypatch, capsys, secret):
    monkeypatch.setattr(base, "_SECRET", secret)
    stub = echo._EchoStub("refused")
    base._configure(monkeypatch, tmp_path, {"lookup": True}, stub)
    executed: list[Any] = []
    original = monty_executor.run

    def spy(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        executed.append(result)
        return result

    monkeypatch.setattr(monty_executor, "run", spy)
    op_path = base._write_op(
        tmp_path,
        code=echo._CODE,
        outputs={"type": "object"},
        examples=[{"args": {"key": "k-1"}, "expected": {"seen": []}}],
    )
    assert base._exit_code(base._argv(op_path, tmp_path / "r.jsonl", '--arg=key="k-1"')) == 1
    capsys.readouterr()

    # Positive controls: the stub received the credential and really echoed it.
    assert stub.echoed == [f"Bearer {secret}"]
    assert stub.calls == ["lookup"]

    assert len(executed) == 1
    result = executed[0]
    assert result.outcome == "ok"
    seen = result.value["seen"]
    assert len(seen) == 1
    assert seen[0]["message"] == "tool_refused: result_contains_credential"
    record_text = (tmp_path / "r.jsonl").read_text()
    for text in (json.dumps(result.value), repr(result), record_text):
        assert secret not in text
        assert _escaped(secret) not in text


@pytest.mark.parametrize("secret", _ESCAPING)
def test_run_operation_excludes_escaping_credential_in_error_detail(
    tmp_path, monkeypatch, capsys, secret
):
    monkeypatch.setattr(base, "_SECRET", secret)
    captured, record_path = base._run_marked(
        tmp_path,
        monkeypatch,
        capsys,
        base._detail_text({**base._DETAIL_ERROR, "code": secret}),
        True,
    )
    prefix = "ad-mcp: run-operation: error_detail: "
    lines = [line for line in captured.err.splitlines() if line.startswith(prefix)]
    assert len(lines) == 1
    from_stderr = json.loads(lines[0][len(prefix) :])
    (event,) = base._events(record_path, "tool_call")
    from_record = event["detail"]["error_detail"]
    for carried in (from_stderr, from_record):
        assert carried["excluded"]["code"] == "error_detail_contains_credential"
        assert "code" not in carried["values"]
    output = captured.err + captured.out
    record_text = record_path.read_text()
    for text in (output, record_text):
        assert secret not in text
        assert _escaped(secret) not in text
