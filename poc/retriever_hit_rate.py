"""Hermetic hit-rate measurement of poc/lexical_retriever.py on an invented tool catalog.

Every tool name, description and query here is invented. The measurement makes no model call,
opens no network connection, writes no file and imports no ad_mcp module. Each query
paraphrases its item's verb and qualifier, so it never equals the item's name or description,
and items sharing three of their four words act as near-duplicate distractors.
"""

from __future__ import annotations

import json
import random
from dataclasses import asdict, dataclass

try:
    import lexical_retriever
except ModuleNotFoundError:  # imported as poc.retriever_hit_rate from the repository root
    from . import lexical_retriever

DEFAULT_SEED = 20261206
DEFAULT_SIZE = 1000
DEFAULT_K = 1

_DOMAINS = ("orchard", "quarry", "kiln", "harbour")
_VERBS = ("list", "count", "sum", "find", "show", "rank", "total", "check")
_QUALIFIERS = ("open", "late", "pending", "flagged")
_OBJECTS = ("crates", "permits", "tallies", "berths", "ledgers")
_OBJECTS += ("barrels", "tokens", "manifests", "sledges", "pallets")
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "list": ("enumerate", "itemise"),
    "count": ("reckon", "number"),
    "sum": ("add", "aggregate"),
    "find": ("locate", "seek"),
    "show": ("display", "reveal"),
    "rank": ("order", "sort"),
    "total": ("accumulate", "combine"),
    "check": ("verify", "inspect"),
    "open": ("unresolved", "active"),
    "late": ("overdue", "delayed"),
    "pending": ("waiting", "queued"),
    "flagged": ("marked", "noted"),
}


@dataclass(frozen=True)
class CatalogItem:
    item_id: str
    name: str
    description: str

    def index_text(self) -> str:
        return f"{self.name} {self.description}"


@dataclass(frozen=True)
class LabelledQuery:
    text: str
    expected_id: str


@dataclass(frozen=True)
class HitRate:
    total_queries: int
    hits: int
    hit_rate: float
    k: int
    catalog_size: int


def build_catalog(
    seed: int = DEFAULT_SEED, size: int = DEFAULT_SIZE
) -> tuple[tuple[CatalogItem, ...], tuple[LabelledQuery, ...]]:
    """Build `size` invented items and exactly one paraphrased query per item."""
    combos = []
    for domain in _DOMAINS:
        for verb in _VERBS:
            for qualifier in _QUALIFIERS:
                for obj in _OBJECTS:
                    combos.append((domain, verb, qualifier, obj))
    if size < 1 or size > len(combos):
        raise ValueError(f"size must be between 1 and {len(combos)}, got {size}")
    rng = random.Random(seed)
    rng.shuffle(combos)
    items = []
    queries = []
    for i, (domain, verb, qualifier, obj) in enumerate(combos[:size]):
        item = CatalogItem(
            item_id=f"item-{i:04d}",
            name=f"{domain}_{verb}_{qualifier}_{obj}",
            description=f"{verb} the {qualifier} {obj} held in the {domain} register",
        )
        items.append(item)
        text = f"{rng.choice(_SYNONYMS[verb])} {rng.choice(_SYNONYMS[qualifier])} {obj} {domain}"
        queries.append(LabelledQuery(text=text, expected_id=item.item_id))
    return tuple(items), tuple(queries)


def rank(query: str, items: tuple[CatalogItem, ...], k: int) -> tuple[str, ...]:
    """Return the ids of the top k items at or above the retriever's threshold."""
    if k < 1:
        raise ValueError(f"k must be at least 1, got {k}")
    scores = [lexical_retriever.score(query, it.index_text()) for it in items]
    order = sorted(range(len(items)), key=lambda i: (-scores[i], i))
    kept = [i for i in order if scores[i] >= lexical_retriever.THRESHOLD]
    return tuple(items[i].item_id for i in kept[:k])


def evaluate(
    items: tuple[CatalogItem, ...], queries: tuple[LabelledQuery, ...], k: int = DEFAULT_K
) -> HitRate:
    """Count the queries whose expected item is in the retriever's top k."""
    if not queries:
        raise ValueError("queries must not be empty")
    hits = sum(1 for q in queries if q.expected_id in rank(q.text, items, k))
    return HitRate(
        total_queries=len(queries),
        hits=hits,
        hit_rate=hits / len(queries),
        k=k,
        catalog_size=len(items),
    )


def main() -> None:
    items, queries = build_catalog(DEFAULT_SEED, DEFAULT_SIZE)
    print(json.dumps(asdict(evaluate(items, queries, DEFAULT_K)), sort_keys=True))


if __name__ == "__main__":
    main()
