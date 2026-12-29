"""Hermetic check of what operation code inside Monty receives when the server echoes the
planted credential.

Reuses the one transport seam (``pin_entries._default_transport``) and ``_Stub``,
``_configure``, ``_write_op``, ``_argv``, ``_exit_code`` and ``_SECRET`` from
tests/test_run_operation.py, and observes what the operation code catches and returns.
"""

import json
import socket
from typing import Any

import pytest
import test_run_operation as base
from mcp.types import CallToolResult, TextContent

from ad_mcp import cli, monty_executor

_CODE = (
    "def run(tools, args):\n"
    "    seen = []\n"
    "    try:\n"
    '        seen.append({"result": tools.call("external/lookup", {"key": args["key"]})})\n'
    "    except Exception as error:\n"
    '        seen.append({"type": type(error).__name__, "message": str(error), '
    '"repr": repr(error)})\n'
    '    return {"seen": seen}\n'
)
# The exact Authorization header value the stub receives.
_TOKEN = f"Bearer {base._SECRET}"
# Case id -> (kind, expected sandbox message; None where the call returns a result).
_CASES: dict[str, tuple[str, str | None]] = {
    "forwarded": ("echo", None),
    "refused": ("echo", "tool_refused: result_contains_credential"),
    "flagged": ("echo", "server_flagged_error"),
    "marked": ("echo", "error_marker_present"),
    "transport_http_500": ("http_500", "transport_http_error"),
    "transport_not_json": ("not_json", "transport_unparseable_response"),
    "transport_app_raises": ("app_raises", "transport_connection_closed"),
}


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


class _EchoStub(base._Stub):
    """The base stub, answering a call with the Authorization header value it received."""

    def __init__(self, shape: str) -> None:
        super().__init__()
        self.shape = shape
        self.echoed: list[str] = []

    async def _on_call_tool(self, ctx: Any, params: Any) -> CallToolResult:
        self.calls.append(params.name)
        token = self.seen[-1]["authorization"]
        self.echoed.append(token)
        marked = json.dumps({"SYNTHETIC_ERROR": token, "value": 7})
        # shape -> (text content, structured content, is_error)
        text, structured, is_error = {
            "forwarded": (token, {"value": 7}, False),
            "refused": ("x", {"echo": token}, False),
            "flagged": (token, None, True),
            "marked": (marked, None, False),
        }[self.shape]
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=structured,
            is_error=is_error,
        )


@pytest.mark.parametrize("case", list(_CASES), ids=list(_CASES))
def test_sandbox_never_sees_echoed_credential(tmp_path, monkeypatch, capsys, case):
    """Fails if operation code in the Monty sandbox receives nothing, or receives the planted
    credential in a result, a refusal reason or a caught error, when the stub server echoes
    it."""
    kind, expected = _CASES[case]
    if kind == "echo":
        stub = _EchoStub(case)
    else:
        # base._Stub reads this global at call time for its failure body and exception.
        monkeypatch.setattr(base, "_FAILURE_SENTINEL", _TOKEN)
        stub = base._Stub(transport_failure=kind)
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
        code=_CODE,
        outputs={"type": "object"},
        examples=[{"args": {"key": "k-1"}, "expected": {"seen": []}}],
    )
    argv = base._argv(op_path, tmp_path / "r.jsonl", '--arg=key="k-1"')
    if case == "refused":
        assert base._exit_code(argv) == 1
    else:
        assert cli.main(argv) is None
    capsys.readouterr()

    # Positive controls: the stub received the credential and really echoed it.
    assert stub.seen
    assert all(headers["authorization"] == _TOKEN for headers in stub.seen)
    if kind == "echo":
        assert stub.calls == ["lookup"]
        assert stub.echoed == [_TOKEN]
    else:
        assert base._SECRET in base._FAILURE_SENTINEL

    # The sandbox received exactly one thing.
    assert len(executed) == 1
    result = executed[0]
    assert result.outcome == "ok"
    seen = result.value["seen"]
    assert len(seen) == 1
    (entry,) = seen
    if expected is None:
        assert entry == {"result": {"value": 7}}
    else:
        assert set(entry) == {"type", "message", "repr"}
        assert entry["message"] == expected

    # None of it holds the credential (repr covers the error message and refusal reason).
    for value in entry.values():
        assert base._SECRET not in str(value)
    assert base._SECRET not in json.dumps(result.value)
    assert base._SECRET not in repr(result)
