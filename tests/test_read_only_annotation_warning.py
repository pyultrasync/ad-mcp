"""The run-operation read-only annotation mismatch warning: advisory stderr only."""

import dataclasses
import socket
from pathlib import Path
from typing import Any

import pytest
import test_run_operation as base
from mcp.types import ListToolsResult, Tool, ToolAnnotations

from ad_mcp import cli, record, settings

_MARKER = "srv-annotation-sentinel-3f9c"
_PREFIX = "ad-mcp: run-operation: read_only_annotation_mismatch: "
_LINE = _PREFIX + "{}"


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


class _AnnotatedStub(base._Stub):
    """The base stub, listing each tool with the given annotations and sentinel text."""

    def __init__(self, annotations: dict[str, dict | None]) -> None:
        super().__init__()
        self.annotations = annotations

    async def _on_list_tools(self, ctx: Any, params: Any) -> ListToolsResult:
        tools = []
        for n, s in base._SCHEMAS.items():
            a = self.annotations.get(n)
            tools.append(
                Tool(
                    name=n,
                    input_schema=s,
                    title=_MARKER,
                    description=_MARKER,
                    annotations=None if a is None else ToolAnnotations(title=_MARKER, **a),
                )
            )
        return ListToolsResult(next_cursor=None, tools=tools)


def _run(tmp_path, monkeypatch, capsys, sub, tools, stub, code=base._LOOKUP_CODE):
    d = tmp_path / sub
    d.mkdir()
    base._configure(monkeypatch, d, tools, stub)
    op = base._write_op(d, code=code)
    argv = base._argv(op, d / "r.jsonl", '--arg=key="k-1"')
    try:
        cli.main(argv)
        status = 0
    except SystemExit as exc:
        status = exc.code
    captured = capsys.readouterr()
    return status, captured.out, captured.err, record.read(d / "r.jsonl")


def _mismatches(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith(_PREFIX)]


def test_explicit_false_warns_once_naming_configured_tool(tmp_path, monkeypatch, capsys):
    stub = _AnnotatedStub({"lookup": {"read_only_hint": False}})
    status, _, err, _ = _run(tmp_path, monkeypatch, capsys, "a", {"lookup": True}, stub)
    assert status == 0
    assert _mismatches(err) == [_LINE.format("lookup")]


def test_warning_carries_no_server_content(tmp_path, monkeypatch, capsys):
    stub = _AnnotatedStub({"lookup": {"read_only_hint": False}})
    _, out, err, _ = _run(tmp_path, monkeypatch, capsys, "a", {"lookup": True}, stub)
    assert _mismatches(err)
    assert _MARKER not in err
    assert _MARKER not in out


_NO_WARNING = [{"read_only_hint": True}, {"destructive_hint": True}, {"read_only_hint": None}, None]


@pytest.mark.parametrize("annotation", _NO_WARNING)
def test_no_warning(tmp_path, monkeypatch, capsys, annotation):
    stub = _AnnotatedStub({"lookup": annotation})
    status, _, err, _ = _run(tmp_path, monkeypatch, capsys, "a", {"lookup": True}, stub)
    assert status == 0
    assert "read_only_annotation_mismatch" not in err


def test_one_warning_per_tool(tmp_path, monkeypatch, capsys):
    stub = _AnnotatedStub({"lookup": {"read_only_hint": False}, "other": {"read_only_hint": False}})
    tools = {"lookup": True, "other": True}
    _, _, err, _ = _run(tmp_path, monkeypatch, capsys, "a", tools, stub)
    assert _mismatches(err) == [_LINE.format("lookup"), _LINE.format("other")]


@pytest.mark.parametrize("hint", [True, False])
def test_configured_not_read_only_never_warns(tmp_path, monkeypatch, capsys, hint):
    stub = _AnnotatedStub({"other": {"read_only_hint": hint}})
    tools = {"lookup": True, "other": False}
    _, _, err, _ = _run(tmp_path, monkeypatch, capsys, "a", tools, stub, base._OTHER_CODE)
    assert _LINE.format("other") not in err.splitlines()


_LOOKUP_ONLY = {"lookup": True}
_BOTH_READ_ONLY = {"lookup": True, "other": True}
_OTHER_WRITES = {"lookup": True, "other": False}
_EQUIVALENCE_CASES = {
    "lookup_false": (_LOOKUP_ONLY, {"lookup": {"read_only_hint": False}}, base._LOOKUP_CODE),
    **{
        f"no_warning_{i}": (_LOOKUP_ONLY, {"lookup": a}, base._LOOKUP_CODE)
        for i, a in enumerate(_NO_WARNING)
    },
    "both_false": (
        _BOTH_READ_ONLY,
        {"lookup": {"read_only_hint": False}, "other": {"read_only_hint": False}},
        base._LOOKUP_CODE,
    ),
    "other_writes_true": (_OTHER_WRITES, {"other": {"read_only_hint": True}}, base._OTHER_CODE),
    "other_writes_false": (_OTHER_WRITES, {"other": {"read_only_hint": False}}, base._OTHER_CODE),
}


@pytest.mark.parametrize("case", sorted(_EQUIVALENCE_CASES))
def test_annotation_changes_nothing_but_stderr(tmp_path, monkeypatch, capsys, case):
    tools, annotations, code = _EQUIVALENCE_CASES[case]
    status_b1, out_b1, err_b1, ev_b1 = _run(
        tmp_path, monkeypatch, capsys, "b1", tools, base._Stub(), code
    )
    _, _, _, ev_b2 = _run(tmp_path, monkeypatch, capsys, "b2", tools, base._Stub(), code)
    status_ann, out_ann, err_ann, ev_ann = _run(
        tmp_path, monkeypatch, capsys, "ann", tools, _AnnotatedStub(annotations), code
    )

    assert len(ev_b1) == len(ev_b2)
    assert [e["kind"] for e in ev_b1] == [e["kind"] for e in ev_b2]
    volatile = {
        (i, key)
        for i, (e1, e2) in enumerate(zip(ev_b1, ev_b2))
        for key in e1
        if e1.get(key) != e2.get(key)
    }

    assert status_ann == status_b1
    assert out_ann == out_b1
    assert len(ev_ann) == len(ev_b1)
    assert [e["kind"] for e in ev_ann] == [e["kind"] for e in ev_b1]
    for i, (ann, b1) in enumerate(zip(ev_ann, ev_b1)):
        assert set(ann) == set(b1)
        stable_ann = {k: v for k, v in ann.items() if (i, k) not in volatile}
        stable_b1 = {k: v for k, v in b1.items() if (i, k) not in volatile}
        assert stable_ann == stable_b1
    assert [line for line in err_ann.splitlines() if not line.startswith(_PREFIX)] == (
        err_b1.splitlines()
    )


def test_no_setting_added():
    names = [
        f.name for f in dataclasses.fields(settings.Settings) if "annotation" in f.name.lower()
    ]
    assert names == []
    source = Path(settings.__file__).read_text().splitlines()
    assert [line for line in source if "AD_MCP_" in line and "ANNOTATION" in line.upper()] == []
    assert "ANNOTATION" not in (base._REPO / ".env.example").read_text().upper()
