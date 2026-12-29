"""A seeded invented database and the read-only tasks whose answers are true of it.

``generate`` draws every row from one generator built from the seed; ``render_sql`` and
``render_tasks`` turn the same rows into the load script and the real-upstream task file, so
the two cannot disagree. The script targets PostgreSQL and keeps to statements SQLite also
accepts; it has not been loaded into a live PostgreSQL server. PostgreSQL is a working
assumption, not an owner decision. Every stored integer fits a signed 32-bit INTEGER. Every
name and value is invented; no row describes a person. Writes no file and reads no setting.
"""

from __future__ import annotations

import json
import random

DATABASE_NAME = "database.sql"
TASKS_NAME = "tasks.json"
_UPSTREAM = "database"
_REGIONS = ("north", "south", "east", "west")
_CATEGORIES = ("bearing", "filter", "gasket", "valve")
_STATUSES = ("delivered", "in_transit", "returned")
_DEPOTS_PER_REGION = 3
_PARTS_PER_CATEGORY = 6
_SHIPMENTS = 480
# Parents before the table that references them: the order of creation and of insertion.
_TABLES = {
    "depots": (
        "depot_id INTEGER PRIMARY KEY",
        "depot_code TEXT NOT NULL UNIQUE",
        "region TEXT NOT NULL",
    ),
    "parts": (
        "part_id INTEGER PRIMARY KEY",
        "part_code TEXT NOT NULL UNIQUE",
        "category TEXT NOT NULL",
        "unit_weight_grams INTEGER NOT NULL",
    ),
    "shipments": (
        "shipment_id INTEGER PRIMARY KEY",
        "depot_id INTEGER NOT NULL REFERENCES depots (depot_id)",
        "part_id INTEGER NOT NULL REFERENCES parts (part_id)",
        "status TEXT NOT NULL",
        "quantity INTEGER NOT NULL",
    ),
}
_NUMBER = " Answer with the integer only."
_CODE = " Answer with the {} only."


def generate(seed: int) -> dict[str, list[tuple]]:
    """The rows of every table for ``seed``, in insertion order; redrawn from the same
    generator until each top-ranked task has exactly one answer."""
    # Seeded from text: an int seed drops its sign, so 1 and -1 would give the same rows.
    rng = random.Random(f"invented-database:{seed}")
    while True:
        rows = _draw(rng)
        if all(_tops(rows).values()):
            return rows


def _codes(rng: random.Random, prefix: str, count: int) -> list[str]:
    numbers: dict[int, None] = {}
    while len(numbers) < count:
        numbers[rng.randrange(10000, 100000)] = None
    return [f"{prefix}-{number}" for number in numbers]


def _draw(rng: random.Random) -> dict[str, list[tuple]]:
    regions = [r for r in _REGIONS for _ in range(_DEPOTS_PER_REGION)]
    categories = [c for c in _CATEGORIES for _ in range(_PARTS_PER_CATEGORY)]
    depots = [
        (i, code, region)
        for i, (code, region) in enumerate(
            zip(_codes(rng, "DP", len(regions)), regions, strict=True), start=1
        )
    ]
    parts = [
        (i, code, category, rng.randrange(50, 2001))
        for i, (code, category) in enumerate(
            zip(_codes(rng, "PT", len(categories)), categories, strict=True), start=1
        )
    ]
    shipments = [
        (
            i,
            rng.randrange(1, len(depots) + 1),
            rng.randrange(1, len(parts) + 1),
            _STATUSES[rng.randrange(len(_STATUSES))],
            rng.randrange(1, 1001),
        )
        for i in range(1, _SHIPMENTS + 1)
    ]
    return {"depots": depots, "parts": parts, "shipments": shipments}


def _joined(rows: dict[str, list[tuple]]) -> list[tuple[str, str, str, str, str, int, int]]:
    """Each shipment as (depot_code, region, part_code, category, status, quantity, grams)."""
    depots = {row[0]: row[1:] for row in rows["depots"]}
    parts = {row[0]: row[1:] for row in rows["parts"]}
    joined = []
    for _, depot_id, part_id, status, quantity in rows["shipments"]:
        part_code, category, unit_weight = parts[part_id]
        joined.append(
            (*depots[depot_id], part_code, category, status, quantity, quantity * unit_weight)
        )
    return joined


def _top(pairs: list[tuple[str, int]]) -> str | None:
    """The code with the largest integer total, or None when the largest is shared."""
    totals: dict[str, int] = {}
    for code, amount in pairs:
        totals[code] = totals.get(code, 0) + amount
    largest = max(totals.values(), default=None)
    winners = [code for code, total in totals.items() if total == largest]
    return winners[0] if len(winners) == 1 else None


def _tops(rows: dict[str, list[tuple]]) -> dict[str, str | None]:
    joined = _joined(rows)
    return {
        "top-depot-by-quantity": _top([(d, q) for d, _, _, _, _, q, _ in joined]),
        "top-part-by-delivered-quantity": _top(
            [(p, q) for _, _, p, _, s, q, _ in joined if s == "delivered"]
        ),
        "top-depot-by-returned-weight": _top(
            [(d, g) for d, _, _, _, s, _, g in joined if s == "returned"]
        ),
    }


def render_sql(rows: dict[str, list[tuple]]) -> str:
    """The load script: one transaction, parents first, one INSERT per row."""
    lines = ["-- Invented data. Describes no real company, product or person.", "BEGIN;"]
    for table, columns in _TABLES.items():
        lines.append(f"CREATE TABLE {table} (\n    " + ",\n    ".join(columns) + "\n);")
    for table, columns in _TABLES.items():
        names = ", ".join(column.split(" ", 1)[0] for column in columns)
        for row in rows[table]:
            values = ", ".join(str(v) if type(v) is int else f"'{v}'" for v in row)
            lines.append(f"INSERT INTO {table} ({names}) VALUES ({values});")
    return "\n".join([*lines, "COMMIT;", ""])


def render_tasks(rows: dict[str, list[tuple]]) -> str:
    """The real-upstream task file over ``rows``: fixed ids and wording, exact answers."""
    joined = _joined(rows)
    tops = _tops(rows)
    delivered = sum(q for *_, s, q, _ in joined if s == "delivered")
    returned = sum(q for *_, s, q, _ in joined if s == "returned")
    tasks = [
        (
            "top-depot-by-quantity",
            "Which depot has the largest total shipment quantity over all its shipments, "
            "whatever their status?" + _CODE.format("depot_code"),
            tops["top-depot-by-quantity"],
        ),
        (
            "top-part-by-delivered-quantity",
            "Which part has the largest total quantity over shipments with status "
            "'delivered'?" + _CODE.format("part_code"),
            tops["top-part-by-delivered-quantity"],
        ),
        (
            "top-depot-by-returned-weight",
            "Which depot has the largest total weight in grams (quantity times the part's "
            "unit_weight_grams) over shipments with status 'returned'?"
            + _CODE.format("depot_code"),
            tops["top-depot-by-returned-weight"],
        ),
        (
            "total-delivered-quantity",
            "What is the total quantity over all shipments with status 'delivered'?" + _NUMBER,
            delivered,
        ),
        (
            "delivered-minus-returned-quantity",
            "What is the total quantity of shipments with status 'delivered' minus the total "
            "quantity of shipments with status 'returned'?" + _NUMBER,
            delivered - returned,
        ),
        (
            "north-in-transit-quantity",
            "What is the total quantity of shipments with status 'in_transit' at depots in "
            "region 'north'?" + _NUMBER,
            sum(q for _, r, _, _, s, q, _ in joined if r == "north" and s == "in_transit"),
        ),
        (
            "valve-total-weight-grams",
            "What is the total weight in grams (quantity times the part's unit_weight_grams) "
            "of all shipments of parts in category 'valve', whatever their status?" + _NUMBER,
            sum(g for _, _, _, c, _, _, g in joined if c == "valve"),
        ),
        (
            "west-bearing-delivered-weight-grams",
            "What is the total weight in grams (quantity times the part's unit_weight_grams) "
            "of shipments with status 'delivered' of parts in category 'bearing' at depots in "
            "region 'west'?" + _NUMBER,
            sum(
                g
                for _, r, _, c, s, _, g in joined
                if r == "west" and c == "bearing" and s == "delivered"
            ),
        ),
    ]
    document = {
        "format_version": 1,
        "tasks": [
            {
                "id": task_id,
                "upstream": _UPSTREAM,
                "question": question,
                "expected": {"kind": "exact", "value": value},
            }
            for task_id, question, value in tasks
        ],
    }
    return json.dumps(document, indent=2) + "\n"
