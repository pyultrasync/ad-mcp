"""Hermetic tests for blocking SendMessage and GetTask (src/ad_mcp/a2a_tasks.py).

Nothing here binds a port, touches the network or starts a subprocess: requests go
straight to ``a2a_face.handle_request`` with a ``TaskService``, the real entry runs the
example operation on in-process Monty against the synthetic tools, and the HTTP server
class is replaced through the ``_HTTP_SERVER`` seam. Task states, field names and error
codes are parsed from the committed A2A v1.0.1 fixtures, never hand-written.
"""

from __future__ import annotations

import copy
import io
import itertools
import json
import re
import threading
from pathlib import Path

import pytest

from ad_mcp import a2a_face, a2a_tasks, cli, contract, record

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests/fixtures/a2a/v1.0.1"
EXCERPT = FIX / "specification-excerpt-methods-and-errors.md"
PROTO_TEXT = (FIX / "a2a.proto").read_text(encoding="utf-8")
EXAMPLE = ROOT / "examples" / "operations" / "invoices.sum_open_amount_by_customer.json"
FIXED_NOW = "2025-11-09T10:30:00.000Z"

TOKEN = "t0k"
PORT = 4321
GOOD = {"Host": f"127.0.0.1:{PORT}", "Authorization": f"Bearer {TOKEN}", "A2A-Version": "1.0"}

_ARGS = {"customer_id": "c-001"}
_EXPECTED = {"customer_id": "c-001", "open_amount_cents": 134999}


# --- committed-fixture parsers (copied from tests/test_a2a_face.py) -----------------------


def _section(start: str, end: str) -> list[str]:
    lines = EXCERPT.read_text(encoding="utf-8").splitlines()
    begin = next(i for i, line in enumerate(lines) if line.startswith(start))
    stop = next(i for i, line in enumerate(lines) if i > begin and line.startswith(end))
    return lines[begin + 1 : stop]


def _table_cells(lines: list[str]) -> list[list[str]]:
    """Body rows of the markdown tables in ``lines``, header and separator rows skipped."""
    rows = []
    for line in lines:
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if cells[0].startswith(":") or not any(cell.startswith("`") for cell in cells):
            continue
        rows.append(cells)
    return rows


def _unquote(cell: str) -> str:
    return cell.strip("`")


def _error_codes() -> dict[str, int]:
    codes = {
        _unquote(cells[0]): int(_unquote(cells[1]))
        for cells in _table_cells(_section("### 5.4", "**Custom Binding"))
    }
    standard = _section("### 9.5", "**A2A-Specific Error Codes")
    for cells in _table_cells(standard):
        codes[_unquote(cells[1])] = int(_unquote(cells[0]))
    return codes


CODES = _error_codes()
TASK_STATES = frozenset(re.findall(r"TASK_STATE_[A-Z_]+(?= = \d+;)", PROTO_TEXT))


def _fixture(name: str) -> dict:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


# --- shape checks ----------------------------------------------------------------------


def _field_names(value):
    """Keys of ``value``, recursively, without descending into Value/Struct fields."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            if key not in ("data", "metadata"):
                yield from _field_names(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _field_names(inner)


def _check_task(task: dict) -> None:
    for key in _field_names(task):
        snake = re.sub("([A-Z])", r"_\1", key).lower()
        assert re.search(rf"\b{snake} = \d+", PROTO_TEXT), key
    assert task["status"]["state"] in TASK_STATES


def _check_error(payload: dict, error_type: str) -> dict:
    error = payload["error"]
    assert error["code"] == CODES[error_type]
    return error


# --- builders ----------------------------------------------------------------------------


def _operation(code: str | None = None, **overrides) -> dict:
    operation = json.loads(EXAMPLE.read_text())
    operation["trust_tier"] = "primitive"
    operation["visibility"] = "session:s1"
    operation["provenance"]["session_id"] = "s1"
    if code is not None:
        operation["code"] = code
    operation.update(overrides)
    operation["code_sha256"] = contract.code_sha256(operation["code"])
    return operation


def _op_part(op: dict, args: dict) -> dict:
    return {"data": {"operation": op, "arguments": args}, "mediaType": "application/json"}


def _params(part: dict) -> dict:
    params = _fixture("rest-send-message-request.json")
    params["message"]["parts"] = [part]
    return params


def _valid() -> dict:
    return _params(_op_part(_operation(), dict(_ARGS)))


def _counter():
    numbers = itertools.count()
    return lambda: f"id-{next(numbers)}"


def _service(run, *, switch=True, tmp_path=None, **kw) -> a2a_tasks.TaskService:
    record_path = (tmp_path or Path("unused")) / "record.jsonl"
    return a2a_tasks.TaskService(
        run=run,
        record_path=record_path,
        monty_runs_generated_unreviewed=switch,
        new_id=kw.pop("new_id", _counter()),
        now=kw.pop("now", lambda: FIXED_NOW),
        **kw,
    )


class _Spy:
    """A run entry that must never be called."""

    def __init__(self):
        self.calls = 0

    def __call__(self, *_args, **_kwargs):
        self.calls += 1
        raise AssertionError("run must not be called")


def _completed(*_args, **_kwargs):
    return cli.SubmittedOutcome("completed", value={"ok": True})


def _rpc(svc, method, params, request_id=1, **kw):
    body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    return a2a_face.handle_request(
        "POST", "/", GOOD, json.dumps(body).encode(), token=TOKEN, port=PORT, **kw
    )


def _send(svc, params):
    return _rpc(svc, "SendMessage", params, tasks=svc)


def _get(svc, task_id):
    return _rpc(svc, "GetTask", {"id": task_id}, tasks=svc)


def _real(tmp_path, switch=True):
    return _service(cli.run_submitted_operation, switch=switch, tmp_path=tmp_path)


# --- 1-4: outcome to task ------------------------------------------------------------------


def test_completed_operation_gives_completed_task(tmp_path):
    """Fails if a valid send through the real entry does not give a completed task shaped
    like the committed SendMessage response example."""
    reply = _send(_real(tmp_path), _valid())
    assert reply.status == 200
    result = reply.payload["result"]
    assert set(result) == {"task"}
    task = result["task"]
    assert task["status"] == {"state": "TASK_STATE_COMPLETED"}
    assert task["artifacts"][0]["parts"] == [{"data": _EXPECTED}]
    example = _fixture("rest-send-message-response-completed.json")["task"]
    assert set(task) == set(example)
    assert set(task["status"]) == set(example["status"])
    assert set(task["artifacts"][0]) == set(example["artifacts"][0])
    _check_task(task)


def test_raising_operation_gives_failed_task(tmp_path):
    """Fails if an operation that raises does not give TASK_STATE_FAILED with a reason."""
    code = 'def run(tools, args):\n    raise ValueError("boom")\n'
    params = _params(_op_part(_operation(code), dict(_ARGS)))
    task = _send(_real(tmp_path), params).payload["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_FAILED"
    assert task["metadata"]["reason"]
    assert "artifacts" not in task
    _check_task(task)


def test_refused_operation_gives_rejected_task(tmp_path):
    """Fails if a non read_only operation does not give TASK_STATE_REJECTED with its reason."""
    params = _params(_op_part(_operation(effect_class="write"), dict(_ARGS)))
    task = _send(_real(tmp_path), params).payload["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_REJECTED"
    assert task["metadata"]["reason"] == "not_read_only: effect_class"
    _check_task(task)


def test_switch_off_rejects_without_running():
    """Fails if, with the model-written switch off, run is called or the task is not
    rejected with model_written_code."""
    spy = _Spy()
    task = _send(_service(spy, switch=False), _valid()).payload["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_REJECTED"
    assert task["metadata"]["reason"] == "model_written_code"
    assert spy.calls == 0
    _check_task(task)


# --- 5: content types ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "parts",
    [
        [{"text": "hello"}],
        [{"url": "https://example.invalid/x", "mediaType": "application/json"}],
        [{"raw": "aGVsbG8=", "mediaType": "application/json"}],
        [{"data": {"operation": {}, "arguments": {}}, "mediaType": "text/plain"}],
        [_op_part({}, {}), _op_part({}, {})],
        [],
    ],
    ids=["text", "url", "raw", "data-text-plain", "two-parts", "zero-parts"],
)
def test_unsupported_content_refused(parts):
    """Fails if a part other than exactly one JSON data part is not refused with
    ContentTypeNotSupportedError, or if anything runs or is stored."""
    spy = _Spy()
    svc = _service(spy)
    params = _fixture("rest-send-message-request.json")
    params["message"]["parts"] = parts
    error = _check_error(_send(svc, params).payload, "ContentTypeNotSupportedError")
    assert error["code"] == -32005
    assert error["message"] == "ContentTypeNotSupportedError"
    assert spy.calls == 0
    _check_error(_get(svc, "id-0").payload, "TaskNotFoundError")


# --- 6-7: lookup and bound -----------------------------------------------------------------


def test_get_returns_the_sent_task():
    """Fails if GetTask does not return the bare task that SendMessage returned."""
    svc = _service(_completed)
    sent = _send(svc, _valid()).payload["result"]["task"]
    got = _get(svc, sent["id"]).payload["result"]
    assert got == sent
    _check_task(got)


def test_get_unknown_matches_committed_not_found_example():
    """Fails if GetTask for an unknown id differs from the committed TaskNotFoundError example."""
    svc = _service(_Spy())
    request = _fixture("jsonrpc-get-task-request.json")
    request["params"]["id"] = "nonexistent-task-id"
    reply = a2a_face.handle_request(
        "POST", "/", GOOD, json.dumps(request).encode(), token=TOKEN, port=PORT, tasks=svc
    )
    assert reply.status == 200
    assert reply.payload == _fixture("jsonrpc-error-task-not-found.json")
    _check_error(reply.payload, "TaskNotFoundError")


def test_oldest_task_evicted_past_capacity():
    """Fails if the table keeps more than capacity tasks or evicts other than the oldest."""
    svc = _service(_completed, capacity=2)
    ids = [_send(svc, _valid()).payload["result"]["task"]["id"] for _ in range(3)]
    _check_error(_get(svc, ids[0]).payload, "TaskNotFoundError")
    for task_id in ids[1:]:
        assert _get(svc, task_id).payload["result"]["id"] == task_id


def test_capacity_below_one_refused():
    """Fails if a TaskService with capacity 0 can be built."""
    with pytest.raises(ValueError):
        _service(_Spy(), capacity=0)


# --- 8: one send at a time -----------------------------------------------------------------


def test_reentrant_send_refused():
    """Fails if a send made while another is running is not refused, or the lock stays held."""
    seen: list = []
    holder: list = []

    def run(*_args, **_kwargs):
        seen.append("entered")
        try:
            holder[0].send(_valid())
        except a2a_tasks.TaskError as exc:
            seen.append(exc.error_type)
        return cli.SubmittedOutcome("completed", value=1)

    svc = _service(run)
    holder.append(svc)
    task = svc.send(_valid())["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert seen == ["entered", "UnsupportedOperationError"]
    seen.clear()
    assert svc.send(_valid())["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert seen == ["entered", "UnsupportedOperationError"]


def test_run_exception_propagates_and_releases_lock():
    """Fails if an exception from run is swallowed or leaves the run lock held."""
    calls: list = []

    def run(*_args, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("entry broke")
        return cli.SubmittedOutcome("completed", value=1)

    svc = _service(run)
    with pytest.raises(RuntimeError):
        svc.send(_valid())
    assert svc.send(_valid())["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert len(calls) == 2


def test_concurrent_send_refused_immediately():
    """Fails if a send from another thread waits for, rather than is refused by, a running send."""
    entered = threading.Event()
    release = threading.Event()

    def run(*_args, **_kwargs):
        entered.set()
        release.wait(timeout=10)
        return cli.SubmittedOutcome("completed", value=1)

    svc = _service(run)
    worker = threading.Thread(target=svc.send, args=(_valid(),))
    worker.start()
    try:
        assert entered.wait(timeout=10)
        reply = _send(svc, _valid())
        _check_error(reply.payload, "UnsupportedOperationError")
    finally:
        release.set()
        worker.join(timeout=10)
    assert not worker.is_alive()


# --- 10-11: parameter errors and the default path ------------------------------------------


def test_return_immediately_refused():
    """Fails if a non-blocking send is not refused with UnsupportedOperationError."""
    spy = _Spy()
    params = _valid()
    params["configuration"] = {"returnImmediately": True}
    _check_error(_send(_service(spy), params).payload, "UnsupportedOperationError")
    assert spy.calls == 0


def test_missing_message_is_invalid_params():
    """Fails if params without a message are not refused with InvalidParamsError."""
    error = _check_error(_send(_service(_Spy()), {}).payload, "InvalidParamsError")
    assert error["code"] == -32602
    assert error["message"] == "Invalid parameters"


def test_extra_data_key_is_invalid_params():
    """Fails if a data part with a key other than operation and arguments is accepted."""
    part = _op_part(_operation(), dict(_ARGS))
    part["data"]["extra"] = 1
    _check_error(_send(_service(_Spy()), _params(part)).payload, "InvalidParamsError")


@pytest.mark.parametrize("method", ["SendMessage", "GetTask"])
def test_without_tasks_methods_still_refused(method):
    """Fails if, with no TaskService, SendMessage or GetTask is not refused as before."""
    reply = _rpc(None, method, {})
    _check_error(reply.payload, "UnsupportedOperationError")


# --- 12: wiring ----------------------------------------------------------------------------


@pytest.fixture
def captured(monkeypatch) -> list:
    calls: list = []

    def _serve(host, port, **kw):
        calls.append(kw)

    monkeypatch.setattr(a2a_face, "serve", _serve)
    monkeypatch.setenv("AD_MCP_A2A_FACE", "1")
    return calls


def test_command_without_record_passes_no_tasks(captured):
    """Fails if serve-a2a without --record passes a TaskService."""
    cli.main(["serve-a2a"])
    [kw] = captured
    assert kw["tasks"] is None


def test_command_with_record_wires_the_entry(captured, monkeypatch, tmp_path):
    """Fails if serve-a2a --record does not build a TaskService over the entry and record."""
    calls: list = []

    def fake(operation, args, **kw):
        calls.append(kw)
        return cli.SubmittedOutcome("completed", value=1)

    monkeypatch.setattr(cli, "run_submitted_operation", fake)
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "1")
    monkeypatch.delenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", raising=False)
    record_path = tmp_path / "record.jsonl"
    cli.main(["serve-a2a", "--record", str(record_path)])
    [kw] = captured
    svc = kw["tasks"]
    assert isinstance(svc, a2a_tasks.TaskService)
    svc.send(_valid())
    assert calls == [
        {
            "record_path": Path(record_path),
            "monty_runs_generated_unreviewed": True,
            "return_size_limit_bytes": None,
        }
    ]


def test_serve_attaches_the_service(monkeypatch):
    """Fails if serve does not hand the TaskService to the server for its handlers."""
    made = []

    class FakeServer:
        server_address = ("127.0.0.1", 5555)

        def __init__(self, address, handler):
            made.append(self)

        def serve_forever(self):
            return None

        def server_close(self):
            return None

    monkeypatch.setattr(a2a_face, "_HTTP_SERVER", FakeServer)
    svc = _service(_Spy())
    a2a_face.serve("127.0.0.1", 0, enabled=True, out=io.StringIO(), tasks=svc)
    assert made[-1].a2a_tasks is svc


class _FakeRequest:
    def __init__(self, raw: bytes):
        self.raw = raw
        self.written = io.BytesIO()

    def makefile(self, mode, *_args, **_kwargs):
        return io.BytesIO(self.raw) if "r" in mode else self.written

    def sendall(self, data):
        self.written.write(data)


class _StubTasks:
    def __init__(self):
        self.sent: list = []

    def send(self, params):
        self.sent.append(copy.deepcopy(params))
        return {"task": {"id": "stub"}}

    def get(self, params):
        raise AssertionError("GetTask was not requested")


def test_handler_routes_send_message_to_server_tasks():
    """Fails if the HTTP handler does not pass the server's TaskService to handle_request."""
    stub = _StubTasks()

    class FakeServer:
        a2a_token = TOKEN
        server_address = ("127.0.0.1", PORT)
        a2a_tasks = stub

    body = json.dumps(
        {"jsonrpc": "2.0", "id": 3, "method": "SendMessage", "params": {"message": {}}}
    ).encode()
    head = "".join(f"{k}: {v}\r\n" for k, v in GOOD.items())
    raw = f"POST / HTTP/1.1\r\n{head}Content-Length: {len(body)}\r\n\r\n".encode() + body
    request = _FakeRequest(raw)
    a2a_face._Handler(request, ("127.0.0.1", 1), FakeServer())
    output = request.written.getvalue()
    assert output.startswith((b"HTTP/1.0 200", b"HTTP/1.1 200"))
    assert stub.sent == [{"message": {}}]
    assert b'"stub"' in output


# --- 13: import independence ---------------------------------------------------------------


def test_tasks_module_imports_nothing_from_the_package():
    """Fails if a2a_tasks imports any ad_mcp module."""
    source = Path(a2a_tasks.__file__).read_text(encoding="utf-8")
    assert "from ad_mcp" not in source and "import ad_mcp" not in source


# --- 14: the default return-size bound on submitted runs -----------------------------------


def _sized(length: int) -> dict:
    code = (
        "def run(tools, args):\n"
        f'    return {{"customer_id": "c" * {length}, "open_amount_cents": 1}}\n'
    )
    return _params(_op_part(_operation(code), dict(_ARGS)))


def _size_refusals(record_path: Path) -> list[dict]:
    return [
        event
        for event in record.read(record_path)
        if event["kind"] == "refusal" and event["error_type"] == "return_size_limit"
    ]


def test_oversized_result_rejected_with_typed_refusal(tmp_path, monkeypatch):
    """Fails if a submitted result over the default bound is not a rejected task with
    reason return_size_limit and no artifact, or the record lacks exactly one typed
    return_size_limit refusal at the default bound."""
    monkeypatch.delenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", raising=False)
    task = _send(_real(tmp_path), _sized(70000)).payload["result"]["task"]
    assert task["status"] == {"state": "TASK_STATE_REJECTED"}
    assert task["metadata"] == {"reason": "return_size_limit"}
    assert "artifacts" not in task
    _check_task(task)
    [refusal] = _size_refusals(tmp_path / "record.jsonl")
    assert refusal["detail"]["limit_bytes"] == cli.DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES


def test_serve_a2a_setting_overrides_bound(captured, monkeypatch, tmp_path):
    """Fails if serve-a2a does not hand AD_MCP_RETURN_SIZE_LIMIT_BYTES to each submitted
    run as the bound, larger and smaller than the default alike."""
    monkeypatch.setenv("AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED", "1")

    monkeypatch.setenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", "100000")
    large_record = tmp_path / "large.jsonl"
    cli.main(["serve-a2a", "--record", str(large_record)])
    task = captured[-1]["tasks"].send(_sized(70000))["task"]
    assert task["status"] == {"state": "TASK_STATE_COMPLETED"}
    assert _size_refusals(large_record) == []

    monkeypatch.setenv("AD_MCP_RETURN_SIZE_LIMIT_BYTES", "1000")
    small_record = tmp_path / "small.jsonl"
    cli.main(["serve-a2a", "--record", str(small_record)])
    task = captured[-1]["tasks"].send(_sized(2000))["task"]
    assert task["status"] == {"state": "TASK_STATE_REJECTED"}
    assert task["metadata"] == {"reason": "return_size_limit"}
    [refusal] = _size_refusals(small_record)
    assert refusal["detail"]["limit_bytes"] == 1000
