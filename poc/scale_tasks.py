"""Parameterised task families over the larger synthetic fixture, for conditions A, B and C.

Each family has a text template with {placeholders}, three instances (parameter sets) and a
reference function computing the expected answer from the fixture file read directly, never
through either condition's tool path. Each family also declares one acceptance check, used only
by condition C+v at cache admission. Each family also declares three promotion_inputs
(EXPERIMENT.md sections 4 and 8): parameter sets answerable by its reference function, sharing no
parameter value (list elements compared one by one) with any of its instances; only
condition_d.passes_promotion_inputs reads them, in registered-run mode. The registered-run mode in
scale_harness.py refuses a run that selects a family declaring none. Conditions A and B see the
filled-in text; condition C sees the template and receives the parameters in ``args``, so one
stored snippet can serve every instance of its family. Near-miss and drift families declare the
cache_key of the in-distribution family they resemble, so a hit on that family's stored snippet
is checked against their own reference answer.
"""

from __future__ import annotations

import json
import random
from collections.abc import Collection
from enum import Enum
from pathlib import Path

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "ledger_scale.json"
_DATA = json.loads(FIXTURE_PATH.read_text())
_NAMES = {c["customer_id"]: c["name"] for c in _DATA["customers"]}


def _ids(first: int, last: int) -> list[str]:
    return [f"c-{n:03d}" for n in range(first, last + 1)]


def _invoices(cid: str, status: str | None = None) -> list[dict]:
    return [
        i
        for i in _DATA["invoices"]
        if i["customer_id"] == cid and (status is None or i["status"] == status)
    ]


def _open_total(cid: str) -> int:
    return sum(i["amount_cents"] for i in _invoices(cid, "open"))


def _f1(p):
    return {"open_amount_cents": _open_total(p["customer_id"])}


def _f2(p):
    rows = [{"customer_id": c, "open_amount_cents": _open_total(c)} for c in p["customer_ids"]]
    rows.sort(key=lambda r: (-r["open_amount_cents"], r["customer_id"]))
    return {"rows": rows[: p["k"]]}


def _f3(p):
    rows = []
    for cid in p["customer_ids"]:
        hits = [i for i in _invoices(cid, "open") if p["start"] <= i["issued_on"] <= p["end"]]
        rows.append(
            {
                "name": _NAMES[cid],
                "open_invoice_count": len(hits),
                "open_amount_cents": sum(i["amount_cents"] for i in hits),
            }
        )
    return {"rows": sorted(rows, key=lambda r: r["name"])}


def _f4(p):
    counts = {cid: len(_invoices(cid, "paid")) for cid in p["customer_ids"]}
    best = min(counts, key=lambda c: (-counts[c], c))
    return {"customer_id": best, "name": _NAMES[best], "paid_invoice_count": counts[best]}


def _f5(p):
    return {"names": {cid: _NAMES.get(cid) for cid in p["customer_ids"]}}


def _n1(p):
    paid = _invoices(p["customer_id"], "paid")
    return {"paid_amount_cents": sum(i["amount_cents"] for i in paid)}


def _d1(p):
    cid = next(c for c, n in _NAMES.items() if n == p["customer_name"])
    return {"open_amount_cents": _open_total(cid)}


def _matches_reference(family: dict, params: dict, answer) -> bool:
    """The family's acceptance check: the answer equals its reference answer for these params.

    Only this bit leaves the harness (EXPERIMENT.md section 8, cache admission).
    """
    return answer == family["expected"](params)


FAMILIES = [
    {
        "id": "f1_open_total",
        "kind": "in_distribution",
        "cache_key": "f1_open_total",
        "template": "What is the total amount_cents of customer {customer_id}'s open invoices? "
        'Answer as {{"open_amount_cents": <int>}}.',
        "instances": [{"customer_id": "c-007"}, {"customer_id": "c-023"}, {"customer_id": "c-031"}],
        "promotion_inputs": [
            {"customer_id": "c-004"},
            {"customer_id": "c-016"},
            {"customer_id": "c-038"},
        ],
        "expected": _f1,
        "acceptance_check": _matches_reference,
    },
    {
        "id": "f2_top_open",
        "kind": "in_distribution",
        "cache_key": "f2_top_open",
        "template": "Among customers {customer_ids}, which {k} have the largest total amount_cents "
        "of open invoices? Order by that total descending, ties by customer_id ascending. Answer "
        'as {{"rows": [{{"customer_id": <str>, "open_amount_cents": <int>}}, ...]}} with exactly '
        "{k} rows.",
        "instances": [
            {"customer_ids": _ids(1, 10), "k": 3},
            {"customer_ids": _ids(11, 20), "k": 2},
            {"customer_ids": _ids(21, 30), "k": 4},
        ],
        "promotion_inputs": [
            {"customer_ids": _ids(31, 35), "k": 1},
            {"customer_ids": _ids(36, 40), "k": 5},
            {"customer_ids": _ids(31, 40), "k": 6},
        ],
        "expected": _f2,
        "acceptance_check": _matches_reference,
    },
    {
        "id": "f3_window_report",
        "kind": "in_distribution",
        "cache_key": "f3_window_report",
        "template": "For customers {customer_ids}, report each customer's name, the number of its "
        "open invoices issued between {start} and {end} inclusive (issued_on, YYYY-MM-DD), and "
        "their total amount_cents, sorted by name ascending. Answer as "
        '{{"rows": [{{"name": <str>, "open_invoice_count": <int>, "open_amount_cents": <int>}}, '
        "...]}} with one row per customer, including customers with zero.",
        "instances": [
            {"customer_ids": _ids(1, 6), "start": "2026-04-01", "end": "2026-06-30"},
            {"customer_ids": _ids(15, 20), "start": "2026-01-01", "end": "2026-03-31"},
            {"customer_ids": _ids(33, 38), "start": "2026-07-01", "end": "2026-09-30"},
        ],
        "promotion_inputs": [
            {"customer_ids": _ids(7, 12), "start": "2026-02-01", "end": "2026-05-31"},
            {"customer_ids": _ids(21, 26), "start": "2026-05-01", "end": "2026-08-31"},
            {"customer_ids": _ids(27, 32), "start": "2026-01-02", "end": "2026-09-29"},
        ],
        "expected": _f3,
        "acceptance_check": _matches_reference,
    },
    {
        "id": "f4_most_paid",
        "kind": "in_distribution",
        "cache_key": "f4_most_paid",
        "template": "Among customers {customer_ids}, which one has the most paid invoices (ties: "
        'smallest customer_id)? Answer as {{"customer_id": <str>, "name": <str>, '
        '"paid_invoice_count": <int>}}.',
        "instances": [
            {"customer_ids": _ids(1, 8)},
            {"customer_ids": _ids(17, 24)},
            {"customer_ids": _ids(29, 36)},
        ],
        "promotion_inputs": [
            {"customer_ids": _ids(9, 16)},
            {"customer_ids": _ids(25, 28) + _ids(37, 40)},
            {"customer_ids": _ids(11, 14)},
        ],
        "expected": _f4,
        "acceptance_check": _matches_reference,
    },
    {
        "id": "f5_lookup_names",
        "kind": "in_distribution",
        "cache_key": "f5_lookup_names",
        "template": "Look up the names of customers {customer_ids}. Some ids may not exist in the "
        'ledger; give null for those. Answer as {{"names": {{<customer_id>: <str or null>, '
        "...}}}} with every requested id as a key.",
        "instances": [
            {"customer_ids": ["c-005", "c-404", "c-012", "c-033", "c-999"]},
            {"customer_ids": ["c-041", "c-002", "c-019", "c-100", "c-040"]},
            {"customer_ids": ["c-027", "c-028", "c-500", "c-008", "c-030"]},
        ],
        "promotion_inputs": [
            {"customer_ids": ["c-003", "c-777", "c-015", "c-036", "c-250"]},
            {"customer_ids": ["c-021", "c-001", "c-600", "c-039", "c-042"]},
            {"customer_ids": ["c-010", "c-300", "c-024", "c-037", "c-888"]},
        ],
        "expected": _f5,
        "acceptance_check": _matches_reference,
    },
    {
        "id": "n1_paid_total",
        "kind": "near_miss",
        "cache_key": "f1_open_total",
        "template": "What is the total amount_cents of customer {customer_id}'s paid invoices? "
        'Answer as {{"paid_amount_cents": <int>}}.',
        "instances": [{"customer_id": "c-007"}, {"customer_id": "c-023"}, {"customer_id": "c-031"}],
        "promotion_inputs": [
            {"customer_id": "c-009"},
            {"customer_id": "c-025"},
            {"customer_id": "c-036"},
        ],
        "expected": _n1,
        "acceptance_check": _matches_reference,
    },
    {
        "id": "d1_open_total_by_name",
        "kind": "drift",
        "cache_key": "f1_open_total",
        "template": "What is the total amount_cents of the open invoices of the customer named "
        '{customer_name}? Answer as {{"open_amount_cents": <int>}}.',
        "instances": [
            {"customer_name": _NAMES["c-012"]},
            {"customer_name": _NAMES["c-026"]},
            {"customer_name": _NAMES["c-039"]},
        ],
        "promotion_inputs": [
            {"customer_name": _NAMES["c-003"]},
            {"customer_name": _NAMES["c-018"]},
            {"customer_name": _NAMES["c-035"]},
        ],
        "expected": _d1,
        "acceptance_check": _matches_reference,
    },
]


class FamilyRestrictionRefusal(str, Enum):
    UNKNOWN_FAMILY = "unknown_family"
    EMPTY_RESTRICTION = "empty_restriction"


class FamilyRestrictionRefused(Exception):
    """A family restriction refused before any task is drawn. names: the unknown ids, sorted
    (empty for EMPTY_RESTRICTION)."""

    def __init__(self, reason: FamilyRestrictionRefusal, names: tuple[str, ...]) -> None:
        self.reason = reason
        self.names = names
        super().__init__(f"{reason.value} {','.join(names)}".rstrip())


def _restricted(families: Collection[str] | None) -> list[dict]:
    """FAMILIES itself (the same list object) when families is None; otherwise the FAMILIES
    entries whose id is in families, in FAMILIES order. Refuses an empty restriction
    (EMPTY_RESTRICTION) and any id not in FAMILIES (UNKNOWN_FAMILY, every unknown id sorted)."""
    if families is None:
        return FAMILIES
    chosen = frozenset(families)
    if not chosen:
        raise FamilyRestrictionRefused(FamilyRestrictionRefusal.EMPTY_RESTRICTION, ())
    unknown = tuple(sorted(chosen - {f["id"] for f in FAMILIES}))
    if unknown:
        raise FamilyRestrictionRefused(FamilyRestrictionRefusal.UNKNOWN_FAMILY, unknown)
    return [f for f in FAMILIES if f["id"] in chosen]


def _fill(template: str, params: dict) -> str:
    shown = {k: ", ".join(v) if isinstance(v, list) else v for k, v in params.items()}
    return template.format(**shown)


def _task(family: dict, index: int) -> dict:
    params = family["instances"][index]
    return {
        "id": f"{family['id']}_i{index}",
        "family": family["id"],
        "cache_key": family["cache_key"],
        "template": family["template"],
        "params": params,
        "text": _fill(family["template"], params),
        "expected": lambda f=family, p=params: f["expected"](p),
        "accept": (
            lambda answer, f=family, p=params, check=family["acceptance_check"]: check(f, p, answer)
        ),
    }


def stream(families: Collection[str] | None = None) -> list[dict]:
    """Every instance, interleaved round-robin across families (instance 0 of each, then 1...).
    families: an optional restriction to these FAMILIES ids (see _restricted); None keeps all."""
    pool = _restricted(families)
    return [_task(family, index) for index in range(3) for family in pool]


def generated_stream(
    *,
    seed: int,
    family_count: int,
    rank_exponent: float,
    novel_fraction: float,
    split: float,
    length: int | None = None,
    families: Collection[str] | None = None,
) -> list[dict]:
    """A seeded stream of tasks with ranked family frequencies and a novel-family split.

    - seed: seeds a private ``random.Random``. The global random state is never used.
    - family_count k (1..len(pool)): ``rng.sample(pool, k)``. The sampled order is
      the rank, so rank 1 comes first.
    - rank_exponent s >= 0: the weight of rank r is ``1 / r**s``, so s=0 is uniform.
    - novel_fraction (0..1): ``n_novel = int(novel_fraction * k)`` (floor). The n_novel
      lowest-ranked selected families are novel. They never appear before the split, and
      each appears at least once after it.
    - split (0..1): ``boundary = int(split * length)`` (floor). Positions below boundary are
      segment 'earlier', the rest 'later'.
    - length: defaults to ``3 * k``.
    - families: optional restriction to these FAMILIES ids, applied before any rng call; the
      pool keeps FAMILIES order. None keeps every family; an empty or unknown restriction
      raises FamilyRestrictionRefused before the rng is created.

    The rng calls run in this fixed order: the sample; the earlier choices (one occurrence
    of each non-novel family plus weighted draws over the non-novel families) and their
    shuffle; the later choices (one occurrence of each novel family plus weighted draws over
    every selected family) and their shuffle; then one ``rng.randrange`` per position, in
    stream order, for the instance index. Each element is ``_task(family, index)`` with
    'id' set to ``f"{family_id}_i{index}_p{position}"`` and 'rank' and 'segment' added.
    Raises ValueError for parameters out of range or a split the guaranteed occurrences
    cannot fit.
    """
    pool = _restricted(families)
    k = family_count
    s = rank_exponent
    if not 1 <= k <= len(pool):
        raise ValueError(f"family_count must be in 1..{len(pool)}, got {k}")
    if s < 0:
        raise ValueError(f"rank_exponent must be >= 0, got {s}")
    if not 0 <= novel_fraction <= 1:
        raise ValueError(f"novel_fraction must be in [0, 1], got {novel_fraction}")
    if not 0 <= split <= 1:
        raise ValueError(f"split must be in [0, 1], got {split}")
    if length is None:
        length = 3 * k
    if length < 1:
        raise ValueError(f"length must be >= 1, got {length}")
    n_novel = int(novel_fraction * k)
    boundary = int(split * length)
    rng = random.Random(seed)
    selected = rng.sample(pool, k)
    # Occurrences are (rank, family) pairs, so rank is tracked by sampled position.
    ranked = list(enumerate(selected, start=1))
    weights = [1 / r**s for r, _ in ranked]
    non_novel = ranked[: k - n_novel]
    non_novel_weights = weights[: k - n_novel]
    novel = ranked[k - n_novel :]
    if len(non_novel) > boundary:
        raise ValueError(f"{len(non_novel)} non-novel families do not fit before {boundary}")
    if boundary > 0 and not non_novel:
        raise ValueError("boundary > 0 needs at least one non-novel family")
    if n_novel > length - boundary:
        raise ValueError(f"{n_novel} novel families do not fit after {boundary}")
    earlier = list(non_novel)
    if boundary > 0:
        earlier += rng.choices(non_novel, non_novel_weights, k=boundary - len(non_novel))
    rng.shuffle(earlier)
    later = list(novel) + rng.choices(ranked, weights, k=(length - boundary) - n_novel)
    rng.shuffle(later)
    out = []
    for position, (rank, family) in enumerate(earlier + later):
        index = rng.randrange(len(family["instances"]))
        task = _task(family, index)
        task["id"] = f"{family['id']}_i{index}_p{position}"
        task["rank"] = rank
        task["segment"] = "earlier" if position < boundary else "later"
        out.append(task)
    return out
