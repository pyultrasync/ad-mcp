"""The child process ``bounded_validation`` starts to check an instance against a schema.

It imports only the standard library and jsonschema, never ``ad_mcp``, so it runs as a script
under ``python -I``. It reads one JSON object ``{"schema": ..., "instance": ...}`` from stdin and
writes ``valid`` or ``unresolvable``, or ``mismatch``, a newline and the canonical
``args_detail.to_wire`` JSON. It loads the sibling ``args_detail.py`` by file path, never the
``ad_mcp`` package, and never prints validator text. ``bounded_errors`` is also the in-process
path for a regex-free schema checked with no ``CheckProcess`` owner, which no command does.
With the single argument ``--loop`` it answers one JSON line per request, ``{"id", "out"}``,
until stdin closes.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import jsonschema
import jsonschema.validators


def bounded_errors(schema: dict, instance: Any, limit: int) -> tuple[str, list]:
    """The verdict word and at most ``limit`` errors, pulled lazily; never fetches a $ref."""
    validator = jsonschema.Draft202012Validator(
        schema, registry=jsonschema.validators.SPECIFICATIONS
    )
    errors: list = []
    iterator = validator.iter_errors(instance)
    try:
        while len(errors) < limit:
            error = next(iterator, None)
            if error is None:
                break
            errors.append(error)
    except (jsonschema.exceptions._RefResolutionError, RecursionError):
        # Backstop; uses a private name present in the locked jsonschema 4.26.0.
        if not errors:
            return "unresolvable", []
    return ("mismatch" if errors else "valid"), errors


def _load_detail_module() -> Any:
    """The sibling ``args_detail.py``, loaded by file path rather than as ``ad_mcp``."""
    spec = importlib.util.spec_from_file_location(
        "_ad_mcp_args_detail", Path(__file__).with_name("args_detail.py")
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _answer(schema: Any, instance: Any, detail_module: Any) -> str:
    """The output for one request: a verdict word, or ``mismatch``, a newline and its detail."""
    word, errors = bounded_errors(schema, instance, detail_module.MAX_ERRORS)
    if word != "mismatch":
        return word
    detail = detail_module.derive(errors, schema)
    if detail is None:
        return "unresolvable"
    return "mismatch\n" + detail_module.to_wire(detail)


def _serve_loop() -> None:
    """Answer one JSON line per request until stdin closes."""
    detail_module = _load_detail_module()
    while True:
        line = sys.stdin.buffer.readline()
        if line == b"":
            return
        rid = None
        out = "unresolvable"
        try:
            request = json.loads(line)
            if (
                isinstance(request, dict)
                and set(request) == {"id", "schema", "instance"}
                and type(request["id"]) is int
            ):
                out = _answer(request["schema"], request["instance"], detail_module)
                rid = request["id"]
        except (ValueError, TypeError):
            rid, out = None, "unresolvable"
        sys.stdout.write(
            json.dumps(
                {"id": rid, "out": out}, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            )
            + "\n"
        )
        sys.stdout.flush()


def main() -> None:
    if sys.argv[1:] == ["--loop"]:
        _serve_loop()
        return
    try:
        payload = json.loads(sys.stdin.buffer.read())
        schema, instance = payload["schema"], payload["instance"]
    except (ValueError, TypeError, KeyError):
        # No readable payload (for example empty stdin): fail closed, never raise.
        sys.stdout.write("unresolvable")
        return
    sys.stdout.write(_answer(schema, instance, _load_detail_module()))


if __name__ == "__main__":
    main()
