"""A hermetic lexical stand-in for the registered embedding retriever.

See EXPERIMENT.md section 5 ("Retriever"). The retriever receives only a request text and the
stored snippets' index texts (the request text of the task each snippet was generated for),
never a storage key, a task-group label or any other ground truth. Scoring is set-Jaccard over
lowercase alphanumeric tokens; a best score below THRESHOLD is an explicit miss.
"""

from __future__ import annotations

import re

THRESHOLD = 0.5
_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> frozenset[str]:
    return frozenset(_TOKEN.findall(text.lower()))


def score(a: str, b: str) -> float:
    """Jaccard similarity of the token sets of a and b; 0.0 when both are empty."""
    ta, tb = _tokens(a), _tokens(b)
    union = ta | tb
    if not union:
        return 0.0
    return len(ta & tb) / len(union)


def select(request_text: str, index_texts: list[str], threshold: float = THRESHOLD) -> int | None:
    """Return the index of the best-scoring index text, or None below threshold.

    Ties go to the lowest index; an empty list is a miss.
    """
    best_index: int | None = None
    best_score = 0.0
    for i, text in enumerate(index_texts):
        s = score(request_text, text)
        if best_index is None or s > best_score:
            best_index, best_score = i, s
    if best_index is None or best_score < threshold:
        return None
    return best_index
