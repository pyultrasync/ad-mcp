"""The read-only report behind ``ad-mcp list-duplicate-kept-programs``.

It groups kept programs with the same stated need and the same recorded called tools. It only
suggests: it writes nothing, runs no program and opens no upstream.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ad_mcp import kept_program_view


@dataclass(frozen=True)
class Group:
    """Kept programs that share a normalised need and a set of called tools."""

    need: str
    tools: tuple[str, ...]
    members: tuple[tuple[str, str], ...]


def need_key(need: str | None) -> str:
    """Return the need with letter case and whitespace normalised; "" for no need."""
    return " ".join((need or "").casefold().split())


def find_groups(entries: list[dict[str, Any]]) -> tuple[list[Group], int]:
    """Return the groups of two or more programs, and how many entries were left out.

    An entry with a blank need or no recorded tool call is left out.
    """
    found: dict[tuple[str, tuple[str, ...]], set[tuple[str, str]]] = {}
    left_out = 0
    for e in entries:
        key = (need_key(e["need"]), tuple(sorted(set(e["called_tools"]))))
        if key[0] == "" or not key[1]:
            left_out += 1
            continue
        found.setdefault(key, set()).add((e["name"], e["version"]))
    groups = [
        Group(need=need, tools=tools, members=tuple(sorted(members)))
        for (need, tools), members in sorted(found.items())
        if len(members) >= 2
    ]
    return groups, left_out


def render(groups: list[Group], programs: int, left_out: int, unreadable: int) -> str:
    """Return the whole report as text."""
    lines: list[str] = []
    for i, group in enumerate(groups, start=1):
        lines.append(f"group: {i} of {len(groups)}")
        lines.append(f"need: {json.dumps(group.need, ensure_ascii=True)}")
        lines.extend(f"tool: {kept_program_view._shown(tool)}" for tool in group.tools)
        lines.extend(
            f"program: {kept_program_view._shown(name)} {kept_program_view._shown(version)}"
            for name, version in group.members
        )
        lines.append("")
    if not groups:
        lines.append("no likely duplicate kept programs found")
    lines.append(f"programs_read: {programs}")
    lines.append(f"programs_left_out: {left_out} (no stated need or no recorded tool call)")
    lines.append(f"files_left_out: {unreadable} (could not be read or checked)")
    lines.append(
        "note: a suggestion only; compare the programs before retiring one; nothing was changed"
    )
    return "\n".join(lines)
