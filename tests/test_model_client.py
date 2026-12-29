"""Hermetic tests for the domain-neutral model client and the ``model-step`` command.

The only fake of the model command is the ``transport`` constructor argument; the CLI path sets
it by patching ``CommandClient._run_command``. No test runs ``claude``, opens a socket or reads
a key. Every tool here is invented.
"""

from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ad_mcp import cli, model_client

SOURCE = Path(__file__).resolve().parents[1] / "src" / "ad_mcp" / "model_client.py"
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
TOOLS = [
    {"name": "alpha", "description": "synthetic alpha", "inputSchema": SCHEMA},
    {"name": "beta", "inputSchema": SCHEMA},
]
MODEL_ID = "model-x"
USAGE = {
    "input_tokens": 11,
    "cache_creation_input_tokens": 12,
    "cache_read_input_tokens": 13,
    "output_tokens": 14,
}
Outcome = model_client.ModelClientError.Outcome


def _envelope(result: Any, **over: Any) -> dict[str, Any]:
    envelope = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 1,
        "result": result,
        "usage": dict(USAGE),
    }
    envelope.update(over)
    return envelope


class FakeTransport:
    """Records each (argv, prompt, timeout) and returns or raises the scripted values."""

    def __init__(self, *scripted: Any) -> None:
        self._scripted = list(scripted)
        self.calls: list[tuple[list[str], str, float]] = []

    def __call__(self, argv: list[str], prompt: str, timeout_s: float) -> tuple[int, str]:
        self.calls.append((argv, prompt, timeout_s))
        item = self._scripted.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _ok(body: Any, **over: Any) -> tuple[int, str]:
    text = body if isinstance(body, str) else json.dumps(body)
    return (0, json.dumps(_envelope(text, **over)))


def _client(*scripted: Any) -> tuple[model_client.CommandClient, FakeTransport]:
    fake = FakeTransport(*scripted)
    return model_client.CommandClient(MODEL_ID, transport=fake), fake


def _forbid_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess must not be reached")

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)


def _tools_file(tmp_path: Path) -> Path:
    path = tmp_path / "tools.json"
    path.write_text(json.dumps(TOOLS), encoding="utf-8")
    return path


def test_module_imports_only_stdlib() -> None:
    """Fails if model_client imports anything outside the six standard-library modules, or
    names the customer-service domain anywhere in its text."""
    text = SOURCE.read_text(encoding="utf-8")
    names: set[str] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    assert names <= {"__future__", "json", "subprocess", "collections.abc", "enum", "typing"}
    assert "customer_service" not in text
    assert "customer-service" not in text


def test_top_level_names_are_exactly_the_five() -> None:
    """Fails if model_client gains or loses a top-level def, class or assignment."""
    names: set[str] = set()
    for node in ast.parse(SOURCE.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    assert names == {
        "DRY_RUN_MODEL",
        "ModelClientError",
        "ModelClient",
        "CommandClient",
        "StubClient",
    }


def test_step_tool_call_request_shape() -> None:
    """Fails if a tool call reply is not returned exactly, the request sent differs from the
    stated shape, the command line or timeout changes, or the model id leaks into the reply."""
    client, fake = _client(_ok({"tool": "alpha", "arguments": {"n": 1}}))
    reply = client.step("do it", TOOLS, [])
    assert reply == {"kind": "tool_call", "tool": "alpha", "arguments": {"n": 1}, "usage": USAGE}
    (argv, prompt, timeout_s) = fake.calls[0]
    payload = json.loads(prompt)
    assert set(payload) == {"request", "user_request", "tools", "tool_results"}
    assert payload["request"] == "next_step"
    assert payload["user_request"] == "do it"
    assert payload["tool_results"] == []
    assert payload["tools"] == [
        {"name": "alpha", "description": "synthetic alpha", "input_schema": SCHEMA},
        {"name": "beta", "description": "", "input_schema": SCHEMA},
    ]
    assert argv == [
        "claude",
        "--print",
        "--output-format",
        "json",
        "--model",
        "model-x",
        "--tools",
        "",
        "--safe-mode",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--system-prompt",
        model_client.CommandClient.SYSTEM_PROMPT,
    ]
    assert timeout_s == 120.0
    assert client.invocations == 1
    assert MODEL_ID not in json.dumps(reply)


def test_step_answer() -> None:
    """Fails if an answer reply is not classified as kind answer with its value."""
    client, _ = _client(_ok({"answer": [1]}))
    reply = client.step("r", TOOLS, [])
    assert reply["kind"] == "answer"
    assert reply["answer"] == [1]


_GAMMA = json.dumps({"tool": "gamma", "arguments": {}})
_NO_ARGS = json.dumps({"tool": "alpha"})
_BOTH = json.dumps({"answer": 1, "tool": "alpha", "arguments": {}})
_FAILURES = [
    pytest.param(subprocess.TimeoutExpired(["claude"], 120.0), "timed_out", None, id="timeout"),
    pytest.param(OSError("no command"), "transport_failed", None, id="oserror"),
    pytest.param((0, "nope"), "transport_failed", None, id="stdout-not-json"),
    pytest.param((0, "[]"), "transport_failed", None, id="stdout-not-object"),
    pytest.param(
        (1, json.dumps(_envelope('{"answer": 1}'))), "transport_failed", None, id="nonzero-rc"
    ),
    pytest.param(_ok({"answer": 1}, subtype="error"), "transport_failed", None, id="subtype-error"),
    pytest.param(_ok({"answer": 1}, num_turns=2), "multi_request", None, id="two-turns"),
    pytest.param(
        _ok({"answer": 1}, usage={**USAGE, "iterations": [{}, {}]}),
        "multi_request",
        None,
        id="two-iterations",
    ),
    pytest.param(_ok({"answer": 1}, stop_reason="refusal"), "refused", None, id="refusal"),
    pytest.param((0, json.dumps(_envelope(5))), "malformed", None, id="result-not-text"),
    pytest.param(_ok("prose {}"), "malformed", "prose {}", id="prose"),
    pytest.param(_ok("[1]"), "malformed", "[1]", id="not-object"),
    pytest.param(_ok(_GAMMA), "malformed", _GAMMA, id="unoffered-tool"),
    pytest.param(_ok(_NO_ARGS), "malformed", _NO_ARGS, id="missing-arguments"),
    pytest.param(_ok(_BOTH), "malformed", _BOTH, id="answer-with-call"),
]


@pytest.mark.parametrize(("scripted", "outcome", "reply_text"), _FAILURES)
def test_failure_outcomes(scripted: Any, outcome: str, reply_text: str | None) -> None:
    """Fails if any failing reply is not raised as its one typed outcome, or the error keeps
    other reply text than the malformed result string (None when the result is not text)."""
    client, _ = _client(scripted)
    with pytest.raises(model_client.ModelClientError) as raised:
        client.step("r", TOOLS, [])
    assert raised.value.outcome is Outcome(outcome)
    assert str(raised.value) == outcome
    assert raised.value.reply_text == reply_text
    assert client.invocations == 1


def test_malformed_reply_text_kept() -> None:
    """Fails if a malformed reply text is not kept, or a non-text result keeps any."""
    client, _ = _client(_ok("prose {}"), (0, json.dumps(_envelope(5))))
    with pytest.raises(model_client.ModelClientError) as first:
        client.step("r", TOOLS, [])
    assert first.value.reply_text == "prose {}"
    with pytest.raises(model_client.ModelClientError) as second:
        client.step("r", TOOLS, [])
    assert second.value.outcome is Outcome.MALFORMED
    assert second.value.reply_text is None


def test_fenced_reply_accepted() -> None:
    """Fails if a reply wrapped in exactly one ```json fence is not parsed."""
    client, _ = _client(_ok('```json\n{"answer": 3}\n```'))
    reply = client.step("r", TOOLS, [])
    assert reply["kind"] == "answer"
    assert reply["answer"] == 3


def test_usage_counts() -> None:
    """Fails if int token counts are not kept, or a non-int or missing count is not None."""
    usage = {"input_tokens": 5, "cache_creation_input_tokens": "7", "output_tokens": 9}
    client, _ = _client(_ok({"answer": 1}, usage=usage))
    reply = client.step("r", TOOLS, [])
    assert reply["usage"] == {
        "input_tokens": 5,
        "cache_creation_input_tokens": None,
        "cache_read_input_tokens": None,
        "output_tokens": 9,
    }


def test_write_code() -> None:
    """Fails if a write_code request lacks its instructions or failure, a code reply is not
    kind code, or a non-text code or an answer is not malformed."""
    code = "def run(tools, args):\n    return []"
    client, fake = _client(_ok({"code": code}), _ok({"code": 1}), _ok({"answer": 1}))
    reply = client.write_code("r", TOOLS, "write run(tools, args)", failure="timeout")
    payload = json.loads(fake.calls[0][1])
    assert payload["request"] == "write_code"
    assert payload["code_instructions"] == "write run(tools, args)"
    assert payload["previous_run_failure"] == "timeout"
    assert payload["tool_results"] == []
    assert reply == {"kind": "code", "code": code, "usage": USAGE}
    for _ in range(2):
        with pytest.raises(model_client.ModelClientError) as raised:
            client.write_code("r", TOOLS, "write run(tools, args)")
        assert raised.value.outcome is Outcome.MALFORMED
    assert client.invocations == 3


def test_default_transport_is_the_command() -> None:
    """Fails if the default transport is anything but the one command seam."""
    client = model_client.CommandClient("model-x")
    assert client._transport is model_client.CommandClient._run_command


def _drive(
    client: model_client.ModelClient, request: str, tools: list[dict[str, Any]], upstream: Any
) -> tuple[list[str], Any]:
    results: list[dict[str, Any]] = []
    calls: list[str] = []
    while True:
        reply = client.step(request, tools, results)
        if reply["kind"] == "answer":
            return calls, reply
        calls.append(reply["tool"])
        results.append(
            {
                "call": {"tool": reply["tool"], "arguments": reply["arguments"]},
                "result": upstream[reply["tool"]](reply["arguments"]),
            }
        )


def test_stub_client_drives_stub_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the stub cannot drive a loop typed against ModelClient over an invented
    upstream, reports usage, or reaches a subprocess."""
    _forbid_subprocess(monkeypatch)
    upstream = {"alpha": lambda a: a["n"] + 1, "beta": lambda a: a["n"] + 1}
    stub = model_client.StubClient(
        [
            {"tool": "alpha", "arguments": {"n": 1}},
            {"tool": "beta", "arguments": {"n": 2}},
            {"answer": [2, 3]},
        ]
    )
    calls, final = _drive(stub, "r", TOOLS, upstream)
    assert calls == ["alpha", "beta"]
    assert final["answer"] == [2, 3]
    assert stub.invocations == 3
    assert all(v is None for v in final["usage"].values())


def test_stub_default_and_malformed() -> None:
    """Fails if an empty stub does not give its defaults, or a scripted unoffered tool is
    not malformed."""
    empty = model_client.StubClient()
    assert empty.step("r", TOOLS, [])["answer"] is None
    assert empty.write_code("r", TOOLS, "c")["code"] == ""
    bad = model_client.StubClient([{"tool": "gamma", "arguments": {}}])
    with pytest.raises(model_client.ModelClientError) as raised:
        bad.step("r", TOOLS, [])
    assert raised.value.outcome is Outcome.MALFORMED


def test_cli_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if model-step with dry-run does not print exactly the stub's default answer as
    one sorted JSON line, or reaches a subprocess."""
    _forbid_subprocess(monkeypatch)
    cli.main(
        [
            "model-step",
            "--model",
            "dry-run",
            "--tools",
            str(_tools_file(tmp_path)),
            "--request",
            "r",
        ]
    )
    out = capsys.readouterr().out
    expected = json.dumps(
        {
            "answer": None,
            "kind": "answer",
            "usage": dict.fromkeys(model_client.CommandClient.USAGE_KEYS),
        },
        sort_keys=True,
    )
    assert out.splitlines() == [expected]


def test_cli_real_choice_through_seam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if a real model choice does not go through the command seam, prints the model
    id, or --code-instructions does not ask for code."""
    fake = FakeTransport(
        _ok({"tool": "alpha", "arguments": {"n": 1}}), _ok({"code": "def run(t, a): ..."})
    )
    monkeypatch.setattr(model_client.CommandClient, "_run_command", staticmethod(fake))
    tools = str(_tools_file(tmp_path))
    cli.main(["model-step", "--model", MODEL_ID, "--tools", tools, "--request", "r"])
    out = capsys.readouterr().out
    assert json.loads(out)["kind"] == "tool_call"
    assert MODEL_ID not in out
    cli.main(
        [
            "model-step",
            "--model",
            MODEL_ID,
            "--tools",
            tools,
            "--request",
            "r",
            "--code-instructions",
            "write run",
        ]
    )
    out = capsys.readouterr().out
    assert json.loads(out)["kind"] == "code"
    assert len(fake.calls) == 2


def test_cli_failure_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if a refused reply does not exit 1 with the typed stderr line."""
    fake = FakeTransport(_ok({"answer": 1}, stop_reason="refusal"))
    monkeypatch.setattr(model_client.CommandClient, "_run_command", staticmethod(fake))
    with pytest.raises(SystemExit) as raised:
        cli.main(
            [
                "model-step",
                "--model",
                MODEL_ID,
                "--tools",
                str(_tools_file(tmp_path)),
                "--request",
                "r",
            ]
        )
    assert raised.value.code == 1
    assert capsys.readouterr().err.strip() == "ad-mcp: model-step: refused"


def test_cli_bad_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails if a model id outside the allowed characters is not refused with exit 2 and
    model_choice_unknown before any transport call."""
    fake = FakeTransport()
    monkeypatch.setattr(model_client.CommandClient, "_run_command", staticmethod(fake))
    with pytest.raises(SystemExit) as raised:
        cli.main(
            [
                "model-step",
                "--model",
                "bad id",
                "--tools",
                str(_tools_file(tmp_path)),
                "--request",
                "r",
            ]
        )
    assert raised.value.code == 2
    assert capsys.readouterr().err.strip() == "ad-mcp: model-step: model_choice_unknown"
    assert fake.calls == []


@pytest.mark.parametrize("content", [None, "{}", '[{"name": "a"}]'], ids=["missing", "obj", "bad"])
def test_cli_bad_tools_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    content: str | None,
) -> None:
    """Fails if a missing or ill-shaped tools file is not refused with exit 2 and
    bad_tools_file."""
    _forbid_subprocess(monkeypatch)
    path = tmp_path / "tools.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(SystemExit) as raised:
        cli.main(["model-step", "--model", "dry-run", "--tools", str(path), "--request", "r"])
    assert raised.value.code == 2
    assert capsys.readouterr().err.strip() == "ad-mcp: model-step: bad_tools_file"


def test_model_step_takes_no_binding() -> None:
    """Fails if model-step becomes a command that takes an account binding."""
    assert "model-step" not in cli._BINDING_COMMANDS
