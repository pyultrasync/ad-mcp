"""The data-flow exit check: whole foreign distinctive values are refused at a run's exits.

Under an account binding a run may read rows of other accounts (admitted by the data-flow
check in ``account_scope``). ``RunValueTracker`` watches their distinctive values and
refuses one leaving the run through a tool name, a tool argument or the returned value.

- One normalisation only: ``normalise`` trims and casefolds; comparison is exact.
- Whole-value rule: a candidate string is refused only when it equals a whole watched
  value, and neither the run's inputs nor an own-account row read earlier hold it.
- Substring rule (``check_text``) at the four text exits (error type, error text, print
  output, a value written to the record): a watched value found anywhere in the casefolded
  text is refused unless permitted. The value is also found in its ``container_form``, the
  escaped form Monty prints inside a list, tuple, set or dict. Tool name, tool argument and
  return value keep the whole-value rule.
- Non-goals, NOT refused: a transformed or encoded value (reversed, split, base64, or
  escaped in any form but ``container_form``) and a
  derived count at every exit; part of a value, or a value embedded in other text, only at
  the three whole-value exits (tool name, tool argument, return value).
- Only ``str`` values are watched; a foreign distinctive value shorter than
  ``MIN_DISTINCTIVE_CHARS`` after ``trimmed`` (or empty after it) is not watched (the
  admission check never lets a short one in).
- ``string_leaves`` checks every str inside dicts (keys of any type, and values), lists,
  tuples, sets and frozensets, and bytes or bytearray decoded as strict UTF-8; it never
  raises, skipping a container already on its path and stopping at ``MAX_WALK_DEPTH``.
- A tool name that is not a ``str`` is refused by the gateway, before every other check,
  with ``TOOL_NAME_NOT_STRING``; its detail names only the ``tool_name`` exit.
- Only rows fed under an account binding are tracked; unbound, nothing is watched (inert).

A refusal names the exit and the field class, never the value.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ad_mcp.account_scope import (
    MIN_DISTINCTIVE_CHARS,
    FieldClass,
    ResponseAttribution,
    trimmed,
)


class ExitKind(str, Enum):
    """Where a value would leave the run."""

    TOOL_ARGUMENT = "tool_argument"
    TOOL_NAME = "tool_name"
    RETURN_VALUE = "return_value"
    ERROR_TEXT = "error_text"
    ERROR_TYPE = "error_type"
    PRINT_OUTPUT = "print_output"
    RECORD_EVENT = "record_event"


class ExitRefusalReason(str, Enum):
    """Why the exit check refused; the value is the refusal event's error_type."""

    FOREIGN_VALUE = "data_flow_exit_foreign_value"
    TOOL_NAME_NOT_STRING = "data_flow_exit_tool_name_not_string"


@dataclass(frozen=True)
class ExitRefusal:
    """One exit refusal: the exit and the field class only, never the value."""

    exit: ExitKind
    field_class: FieldClass

    @property
    def reason(self) -> str:
        return ExitRefusalReason.FOREIGN_VALUE.value

    def detail(self) -> dict[str, str]:
        return {"exit": self.exit.value, "field_class": self.field_class.value}


MAX_WALK_DEPTH = 100


def normalise(text: str) -> str:
    """The only normalisation: trim, then casefold."""
    return trimmed(text).casefold()


def container_form(text: str) -> str:
    """``text`` as Monty shows it inside a printed list, tuple, set or dict, casefolded.

    That form is CPython's ``repr`` without its enclosing quotes: a line break, a backslash
    and the delimiting quote are escaped. It is pinned against live Monty in
    tests/test_data_flow_escaped_container.py. Like ``normalise``, it trims first.
    """
    return repr(trimmed(text))[1:-1].casefold()


def string_leaves(value: Any) -> Iterator[str]:
    """Every str in ``value``.

    The value itself; dict keys (any type, walked) then values; list and tuple items in
    order; set and frozenset items, their strings sorted; bytes and bytearray decoded as
    strict UTF-8 (nothing if undecodable). It never raises: a container already on the
    current path, or one at depth >= ``MAX_WALK_DEPTH``, is not walked.
    """
    return _leaves(value, frozenset(), 0)


def _leaves(value: Any, path: frozenset[int], depth: int) -> Iterator[str]:
    if isinstance(value, str):
        yield value
        return
    if isinstance(value, (bytes, bytearray)):
        try:
            yield value.decode("utf-8")
            return
        except UnicodeDecodeError:
            return
    if not isinstance(value, (dict, list, tuple, set, frozenset)):
        return
    if depth >= MAX_WALK_DEPTH or id(value) in path:
        return
    inner = path | {id(value)}
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(key, inner, depth + 1)
            yield from _leaves(item, inner, depth + 1)
    elif isinstance(value, (set, frozenset)):
        yield from sorted(text for item in value for text in _leaves(item, inner, depth + 1))
    else:
        for item in value:
            yield from _leaves(item, inner, depth + 1)


class RunValueTracker:
    """What one run has read, in read order: permitted strings and watched foreign ones."""

    def __init__(self, binding: str | None) -> None:
        self._binding = binding
        self._permitted: set[str] = set()
        self._watched: dict[str, FieldClass] = {}
        self._escaped: dict[str, str] = {}

    def record_inputs(self, args: Any) -> None:
        self._permitted.update(normalise(text) for text in string_leaves(args))

    def record_row(self, row: Mapping[str, Any], attribution: ResponseAttribution) -> None:
        """An own-account row permits its strings; a foreign row's distinctive are watched."""
        if self._binding is not None and row.get(attribution.account_field) == self._binding:
            self._permitted.update(normalise(text) for text in string_leaves(row))
            return
        for name, cls in attribution.field_classes:
            value = row.get(name)
            if (
                cls is FieldClass.DISTINCTIVE
                and isinstance(value, str)
                and len(trimmed(value)) >= MIN_DISTINCTIVE_CHARS
                and normalise(value)
            ):
                key = normalise(value)
                self._watched[key] = cls
                self._escaped[key] = container_form(value)

    def record_response(
        self, response: Mapping[str, Any], attribution: ResponseAttribution
    ) -> None:
        held = response[attribution.container]
        for row in held if attribution.many else [held]:
            if isinstance(row, dict):
                self.record_row(row, attribution)

    def check(self, exit: ExitKind, text: str) -> ExitRefusal | None:
        key = normalise(text)
        if key in self._watched and key not in self._permitted:
            return ExitRefusal(exit, self._watched[key])
        return None

    def check_value(self, exit: ExitKind, value: Any) -> ExitRefusal | None:
        for text in string_leaves(value):
            refusal = self.check(exit, text)
            if refusal is not None:
                return refusal
        return None

    def check_text(self, exit: ExitKind, text: str) -> ExitRefusal | None:
        """Substring rule for free text: the first watched value, in read order, found in ``text.casefold()`` as itself or as its ``container_form``, and not permitted."""
        haystack = text.casefold()
        for key, cls in self._watched.items():
            if key in self._permitted:
                continue
            if key in haystack or self._escaped[key] in haystack:
                return ExitRefusal(exit, cls)
        return None

    def check_text_value(self, exit: ExitKind, value: Any) -> ExitRefusal | None:
        for text in string_leaves(value):
            refusal = self.check_text(exit, text)
            if refusal is not None:
                return refusal
        return None

    def check_call(self, tool: Any, args: Any) -> ExitRefusal | None:
        """The tool name first, then every string in ``args``."""
        if isinstance(tool, str):
            refusal = self.check(ExitKind.TOOL_NAME, tool)
            if refusal is not None:
                return refusal
        return self.check_value(ExitKind.TOOL_ARGUMENT, args)
