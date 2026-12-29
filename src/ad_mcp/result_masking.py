"""Mask personal data in a value served to an agent with Presidio's built-in recognizers.

Always on: no setting, exemption or per-upstream choice. Runs offline and loads no language
model. Fails closed: any detection failure raises, and the caller returns no result.
"""

from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import Future
from functools import lru_cache
from typing import Any

# Presidio's own entity names; the placeholder is the name in angle brackets.
KINDS = ("CREDIT_CARD", "EMAIL_ADDRESS", "IBAN_CODE", "PHONE_NUMBER", "US_SSN")
SCORE_THRESHOLD = 0.4
# The base64 field of each binary content block type; never analysed.
_BINARY_FIELDS = {"image": "data", "audio": "data"}


class DetectionIncomplete(Exception):
    """Presidio skipped part of the detection. Carries no value."""


class _RaiseOnWarning(logging.Handler):
    """Presidio only logs a warning when a pattern times out and is skipped; raise instead."""

    def emit(self, record: logging.LogRecord) -> None:
        raise DetectionIncomplete


@lru_cache(maxsize=1)
def _analyzer() -> Any:
    """The one analyzer of this process, built on first use."""
    import tldextract
    from presidio_analyzer import AnalyzerEngine, RecognizerRegistry
    from presidio_analyzer.nlp_engine import NoOpNlpEngine
    from presidio_analyzer.predefined_recognizers import (
        CreditCardRecognizer,
        EmailRecognizer,
        IbanRecognizer,
        PhoneRecognizer,
        UsSsnRecognizer,
    )

    # EmailRecognizer calls tldextract.extract, whose shared extractor fetches the public suffix
    # list on first use; this one only reads the list bundled with the package.
    tldextract.tldextract.TLD_EXTRACTOR = tldextract.TLDExtract(
        suffix_list_urls=(), cache_dir=None
    )
    engine = AnalyzerEngine(
        registry=RecognizerRegistry(
            recognizers=[
                CreditCardRecognizer(),
                EmailRecognizer(),
                IbanRecognizer(),
                # US national and any +country form; looser settings take 3388.75 for a phone.
                PhoneRecognizer(supported_regions=("US",), leniency=2),
                UsSsnRecognizer(),
            ],
            supported_languages=["en"],
        ),
        nlp_engine=NoOpNlpEngine(models=[{"lang_code": "en", "model_name": ""}]),
        supported_languages=["en"],
    )
    logging.getLogger("presidio-analyzer").addHandler(_RaiseOnWarning(logging.WARNING))
    return engine


_load_lock = threading.Lock()
_load: Future[bool] | None = None


def _run_load(done: Future[bool]) -> None:
    """Build the analyzer and set ``done`` to whether it is ready; never to an exception."""
    try:
        _analyzer()
    except BaseException:  # noqa: BLE001 - any failure is the outcome False, with no text kept
        done.set_result(False)
    else:
        done.set_result(True)


def start_load() -> Future[bool]:
    """Start the one background load of this process, or return the one already started.

    Its outcome (True ready, False failed) is kept and never retried. The future is marked
    running, so cancelling a waiter cannot cancel it; the thread is a daemon, so shutdown never
    waits for it."""
    global _load
    with _load_lock:
        if _load is None:
            _load = Future()
            _load.set_running_or_notify_cancel()
            threading.Thread(
                target=_run_load, args=(_load,), name="detector-load", daemon=True
            ).start()
        return _load


def require_loaded() -> None:
    """Block until the one load has finished; raise DetectionIncomplete when it failed. Call it
    before anything is forwarded."""
    if not start_load().result():
        raise DetectionIncomplete


def _mask_text(text: str, kinds: set[str]) -> str:
    found = _analyzer().analyze(
        text, language="en", entities=list(KINDS), score_threshold=SCORE_THRESHOLD
    )
    # A phone match made only of digits cannot be told apart from an id or an amount.
    spans = sorted(
        (r.start, r.end, r.score, r.entity_type)
        for r in found
        if not (r.entity_type == "PHONE_NUMBER" and text[r.start : r.end].isdigit())
    )
    # Overlapping matches become one span, named by the highest score, then the longest match.
    merged: list[tuple[int, int, tuple[float, int, str]]] = []
    for start, end, score, kind in spans:
        rank = (score, end - start, kind)
        if merged and start < merged[-1][1]:
            first, last, best = merged[-1]
            merged[-1] = (first, max(last, end), max(best, rank))
        else:
            merged.append((start, end, rank))
    for start, end, (_, _, kind) in reversed(merged):
        text = f"{text[:start]}<{kind}>{text[end:]}"
        kinds.add(kind)
    return text


def _mask(value: Any, kinds: set[str]) -> Any:
    if isinstance(value, str):
        return _mask_text(value, kinds)
    if isinstance(value, list):
        return [_mask(item, kinds) for item in value]
    if isinstance(value, dict):
        masked: dict[str, Any] = {}
        for key, item in value.items():
            name = base = _mask_text(key, kinds)
            count = 1
            while name in masked:  # two masked keys may collide; keep both entries
                count += 1
                name = f"{base}#{count}"
            masked[name] = _mask(item, kinds)
        return masked
    return value


def _mask_block(block: dict[str, Any], kinds: set[str]) -> dict[str, Any]:
    """One content block, every string masked except its base64 payload."""
    if block["type"] == "resource" and "blob" in block["resource"]:
        resource = dict(block["resource"])
        blob = resource.pop("blob")
        rest = _mask({**block, "resource": resource}, kinds)
        rest["resource"]["blob"] = blob
        return rest
    field = _BINARY_FIELDS.get(block["type"])
    if field is None:
        return _mask(block, kinds)
    rest = _mask({k: v for k, v in block.items() if k != field}, kinds)
    return {**rest, field: block[field]}


def mask_value(value: Any) -> tuple[Any, tuple[str, ...]]:
    """A masked copy of one JSON value of any shape, and the sorted kinds masked in it. The value
    is first put in its JSON form, so a tuple is masked as the list the client would receive."""
    kinds: set[str] = set()
    masked = _mask(json.loads(json.dumps(value)), kinds)
    return masked, tuple(sorted(kinds))


def mask_result(result: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, ...]]:
    """A masked copy of a gateway.discovered_result value, and the sorted kinds masked in it."""
    kinds: set[str] = set()
    masked = {
        **result,
        "content": [_mask_block(block, kinds) for block in result["content"]],
        "structuredContent": _mask(result["structuredContent"], kinds),
    }
    return masked, tuple(sorted(kinds))
