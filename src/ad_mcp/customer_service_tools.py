"""In-process invented MCP-shaped server named ``customer_service``.

Fifteen read-only tools, one read-only preview tool (``preview_refund_quote``) and four idempotent write tools (``WRITE_TOOLS``), reached only through ``gateway.Gateway.call``: four
single-record account reads and six account list reads backed by
``fixtures/customer_service/records.json``, two of them history lists read by offset in
pages of ``HISTORY_PAGE_SIZE`` rows ordered by ``sequence``; two unscoped multi-account
queue reads (``list_callback_queue``, ``list_dispatch_batch``) backed by the same file, taking
no account argument and returning every account's rows by offset in pages of
``HISTORY_PAGE_SIZE`` ordered by ``position``; and three lookups backed by
the reference data in ``fixtures/customer_service_reference.json``. Every tool reads and writes one ``BackendState``, which loads each file once, on first use, into itself and never writes it back. The module-level ``call`` builds a fresh ``BackendState`` for each call, so a read sees the files exactly as before. A run that must see its own writes holds one ``BackendState`` and calls ``BackendState.call``.

Every failure is a ``CustomerServiceError`` carrying only a code from ``ErrorCode``: no
argument value and no record value reaches its text. A record id that is missing and one
owned by another account give the same ``*_NOT_FOUND`` code.

A write answers ``applied`` or ``declined`` in one ``write_result`` record naming its account; only a fault scripted on its ``BackendState`` (``BackendState(fault=WriteFault(...))``) makes one call answer ``failed`` or ``unknown``, each with a ``retryable`` flag. A reused idempotency key with other arguments is a ``declined`` answer with reason ``idempotency_key_reused``. Neither is ever raised.

``preview_refund_quote`` mints a quote for a refund of one of the account's own payments into its ``BackendState``'s quote store, with ``expires_at`` set to the state's injected clock plus its quote lifetime. It changes no record. ``redeem_refund_quote`` takes only the quote id, the account and the idempotency key, and applies that quote's stored terms once (``BackendState.redeem_quote``); a missing or other-account quote, a redeemed one and an expired one are declined answers.
"""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any

SERVER_NAME = "customer_service"

_RECORDS_PATH = Path(__file__).parent / "fixtures" / "customer_service" / "records.json"
_REFERENCE_PATH = Path(__file__).parent / "fixtures" / "customer_service_reference.json"


class ErrorCode(str, Enum):
    """The one closed set of error codes this server raises."""

    ACCOUNT_NOT_FOUND = "account_not_found"
    ORDER_NOT_FOUND = "order_not_found"
    TICKET_NOT_FOUND = "ticket_not_found"
    PAYMENT_NOT_FOUND = "payment_not_found"
    REFERENCE_NOT_FOUND = "reference_not_found"
    UNKNOWN_TOOL = "unknown_tool"
    INVALID_ARGUMENT = "invalid_argument"
    FIXTURE_UNAVAILABLE = "fixture_unavailable"


# Each code's (status, retryable): the one declaration of the closed set's terms.
ERROR_TERMS: Mapping[ErrorCode, tuple[int, bool]] = MappingProxyType(
    {
        ErrorCode.ACCOUNT_NOT_FOUND: (404, False),
        ErrorCode.ORDER_NOT_FOUND: (404, False),
        ErrorCode.TICKET_NOT_FOUND: (404, False),
        ErrorCode.PAYMENT_NOT_FOUND: (404, False),
        ErrorCode.REFERENCE_NOT_FOUND: (404, False),
        ErrorCode.UNKNOWN_TOOL: (404, False),
        ErrorCode.INVALID_ARGUMENT: (400, False),
        ErrorCode.FIXTURE_UNAVAILABLE: (503, True),
    }
)


class CustomerServiceError(Exception):
    """A tool failure carrying only its code, and the status and retry flag it implies."""

    def __init__(self, code: ErrorCode) -> None:
        super().__init__(code.value)
        self.code = code
        self.status, self.retryable = ERROR_TERMS[code]


def _load(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CustomerServiceError(ErrorCode.FIXTURE_UNAVAILABLE) from None


class WriteOutcome(str, Enum):
    """The one closed outcome set of a write answer; failed and unknown come only from a scripted WriteFault."""

    APPLIED = "applied"
    DECLINED = "declined"
    FAILED = "failed"
    UNKNOWN = "unknown"


class WriteReason(str, Enum):
    """Why a write was declined."""

    IDEMPOTENCY_KEY_REUSED = "idempotency_key_reused"
    REFUND_EXCEEDS_REMAINING = "refund_exceeds_remaining"
    ADDRESS_UNCHANGED = "address_unchanged"
    TICKET_STATUS_UNCHANGED = "ticket_status_unchanged"
    QUOTE_NOT_FOUND = "quote_not_found"
    QUOTE_ALREADY_REDEEMED = "quote_already_redeemed"
    QUOTE_EXPIRED = "quote_expired"


WRITE_TOOLS = frozenset({"refund_payment", "change_account_address", "update_ticket_status", "redeem_refund_quote"})
TICKET_STATUSES = ("open", "pending_customer", "resolved")
ADDRESS_FIELDS = ("line1", "city", "region", "postal_code", "country")
QUOTE_TTL_S = 900.0
# The pseudo-collection name under which BackendState.record_owner reads the quote store.
QUOTE_COLLECTION = "quotes"


class QuoteLookup(str, Enum):
    """The typed answer for a quote id the store does not hold."""

    NOT_FOUND = "quote_not_found"


def _fingerprint(tool: str, args: dict[str, Any]) -> str:
    return json.dumps([tool, args], sort_keys=True)


def _write_result(
    account_id: str, tool: str, key: str, outcome: WriteOutcome, reason: WriteReason | None = None
) -> dict[str, Any]:
    return {
        "write_result": {
            "account_id": account_id,
            "tool": tool,
            "idempotency_key": key,
            "outcome": outcome.value,
            "reason": None if reason is None else reason.value,
        }
    }


class FaultOutcome(str, Enum):
    """What one scripted write fault makes its call do."""

    FAILED = "failed"  # no effect; answers failed, retryable
    UNKNOWN_APPLIED = "unknown_applied"  # effect as a normal call would apply it; answers unknown, not retryable
    UNKNOWN_NOT_APPLIED = "unknown_not_applied"  # no effect; answers unknown, not retryable


@dataclass(frozen=True)
class WriteFault:
    """One scripted fault on the call of ``tool`` (a bare WRITE_TOOLS name) with exactly ``idempotency_key``."""

    tool: str
    idempotency_key: str
    outcome: FaultOutcome


# The retry flag a faulted answer carries, by its outcome.
_FAULT_RETRYABLE: Mapping[WriteOutcome, bool] = MappingProxyType(
    {WriteOutcome.FAILED: True, WriteOutcome.UNKNOWN: False}
)


def _fault_result(account_id: str, tool: str, key: str, outcome: WriteOutcome) -> dict[str, Any]:
    """A write_result for a scripted fault: reason None plus the outcome's retryable flag."""
    answer = _write_result(account_id, tool, key, outcome)
    answer["write_result"]["retryable"] = _FAULT_RETRYABLE[outcome]
    return answer


class BackendState:
    """One run's backend state, built fresh from the committed fixture files.

    Each file is loaded once, on first use, into this state only; nothing is written back.
    The idempotency memory and the quote store are not part of ``snapshot()``.

    An optional scripted ``fault`` fires at most once, on its exact write call; it is passed in here only and never read from a setting or the environment.
    """

    def __init__(
        self, *, clock: Callable[[], float] = time.time, quote_ttl_s: float = QUOTE_TTL_S, fault: WriteFault | None = None
    ) -> None:
        if fault is not None and (
            not isinstance(fault, WriteFault)
            or fault.tool not in WRITE_TOOLS
            or not isinstance(fault.outcome, FaultOutcome)
            or not isinstance(fault.idempotency_key, str)
            or not fault.idempotency_key
        ):
            raise ValueError("fault must be a WriteFault naming one write tool and a non-empty idempotency key")
        self._data: dict[str, dict[str, Any]] = {}
        self._answers: dict[str, tuple[str, dict[str, Any]]] = {}
        self._clock = clock
        self._quote_ttl_s = quote_ttl_s
        self._quotes: dict[str, dict[str, Any]] = {}
        self._fault = fault

    def fixture(self, name: str) -> dict[str, Any]:
        """The named fixture (``records`` or ``reference``), loaded on first use."""
        if name not in self._data:
            self._data[name] = _load({"records": _RECORDS_PATH, "reference": _REFERENCE_PATH}[name])
        return self._data[name]

    def snapshot(self) -> dict[str, Any]:
        """A detached deep copy of the domain data, without the idempotency memory."""
        return copy.deepcopy({"records": self.fixture("records"), "reference": self.fixture("reference")})

    def replayed(self, tool: str, key: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """The held answer for ``key`` with the same call; a declined answer for other args; else None."""
        held = self._answers.get(key)
        if held is None:
            return None
        if held[0] == _fingerprint(tool, args):
            return copy.deepcopy(held[1])
        return _write_result(
            args["account_id"], tool, key, WriteOutcome.DECLINED, WriteReason.IDEMPOTENCY_KEY_REUSED
        )

    def remember(self, tool: str, key: str, args: dict[str, Any], answer: dict[str, Any]) -> None:
        self._answers[key] = (_fingerprint(tool, args), copy.deepcopy(answer))

    def take_fault(self, tool: str, key: str) -> FaultOutcome | None:
        """The scripted fault's outcome when this call is exactly its tool and key, disarming it; else None. Reads no clock."""
        fault = self._fault
        if fault is None or fault.tool != tool or fault.idempotency_key != key:
            return None
        self._fault = None
        return fault.outcome

    def mint_quote(self, account_id: str, terms: dict[str, Any]) -> dict[str, Any]:
        """Store one quote, with redeemed False, under the next sequential id; return a detached copy."""
        quote_id = f"cs-quote-{len(self._quotes) + 1:04d}"
        self._quotes[quote_id] = {"quote_id": quote_id, "account_id": account_id, "terms": copy.deepcopy(terms), "expires_at": self._clock() + self._quote_ttl_s, "redeemed": False}
        return copy.deepcopy(self._quotes[quote_id])

    def lookup_quote(self, quote_id: str) -> dict[str, Any] | QuoteLookup:
        """A detached copy of the stored quote by exact id; QuoteLookup.NOT_FOUND when there is none. Never raises."""
        held = self._quotes.get(quote_id)
        return QuoteLookup.NOT_FOUND if held is None else copy.deepcopy(held)

    def redeem_quote(self, quote_id: str, account_id: str) -> WriteReason | None:
        """Apply this account's stored quote terms once: add terms.amount_cents to terms.payment_id's refunded_cents and mark the quote redeemed. None when applied; otherwise the first decline in this order: QUOTE_NOT_FOUND (no quote with this exact id, or one minted for another account), QUOTE_ALREADY_REDEEMED, QUOTE_EXPIRED (clock() > expires_at), REFUND_EXCEEDS_REMAINING. A decline changes nothing."""
        held = self._quotes.get(quote_id)
        if held is None or held["account_id"] != account_id:
            return WriteReason.QUOTE_NOT_FOUND
        if held["redeemed"]:
            return WriteReason.QUOTE_ALREADY_REDEEMED
        if self._clock() > held["expires_at"]:
            return WriteReason.QUOTE_EXPIRED
        terms = held["terms"]
        rec = _owned_record(
            self,
            "payments",
            "payment_id",
            {"account_id": account_id, "payment_id": terms["payment_id"]},
            ErrorCode.PAYMENT_NOT_FOUND,
        )
        if terms["amount_cents"] > rec["amount_cents"] - rec.get("refunded_cents", 0):
            return WriteReason.REFUND_EXCEEDS_REMAINING
        rec["refunded_cents"] = rec.get("refunded_cents", 0) + terms["amount_cents"]
        held["redeemed"] = True
        return None

    def record_owner(self, collection: str, id_field: str, record_id: str) -> str | None:
        """The account_id of the record in ``collection`` whose ``id_field`` equals ``record_id`` exactly; None when there is none. For ``QUOTE_COLLECTION`` this is the minting account of the quote with exactly that id in this state's quote store. A read of this state only, never a tool call."""
        if collection == QUOTE_COLLECTION:
            held = self._quotes.get(record_id)
            return None if held is None else held["account_id"]
        for rec in self.fixture("records")[collection]:
            if rec.get(id_field) == record_id:
                owner = rec.get("account_id")
                return owner if isinstance(owner, str) else None
        return None

    def call(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Call one tool by its bare name against this state."""
        handler = _HANDLERS.get(tool_name)
        if handler is None:
            raise CustomerServiceError(ErrorCode.UNKNOWN_TOOL)
        if not isinstance(args, dict):
            raise CustomerServiceError(ErrorCode.INVALID_ARGUMENT)
        return copy.deepcopy(handler(self, args))


def _str_arg(args: dict[str, Any], name: str) -> str:
    value = args.get(name)
    if not isinstance(value, str):
        raise CustomerServiceError(ErrorCode.INVALID_ARGUMENT)
    return value


def _owned_record(
    state: BackendState, collection: str, id_key: str, args: dict[str, Any], not_found: ErrorCode
) -> dict[str, Any]:
    """The record ``args`` names, only if the named account owns it; else ``not_found``."""
    account_id = _str_arg(args, "account_id")
    record_id = _str_arg(args, id_key)
    for rec in state.fixture("records")[collection]:
        if rec[id_key] == record_id and rec["account_id"] == account_id:
            return rec
    raise CustomerServiceError(not_found)


def _get_account(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"account": _owned_record(state, "accounts", "account_id", args, ErrorCode.ACCOUNT_NOT_FOUND)}


def _get_order(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"order": _owned_record(state, "orders", "order_id", args, ErrorCode.ORDER_NOT_FOUND)}


def _get_ticket(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"ticket": _owned_record(state, "tickets", "ticket_id", args, ErrorCode.TICKET_NOT_FOUND)}


def _get_payment(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"payment": _owned_record(state, "payments", "payment_id", args, ErrorCode.PAYMENT_NOT_FOUND)}


def _get_product(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    product_id = _str_arg(args, "product_id")
    for product in state.fixture("reference")["products"]:
        if product["product_id"] == product_id:
            return {"product": product}
    raise CustomerServiceError(ErrorCode.REFERENCE_NOT_FOUND)


def _list_ticket_categories(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"categories": state.fixture("reference")["ticket_categories"]}


def _list_payment_methods(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"payment_methods": state.fixture("reference")["payment_methods"]}


def _owned_rows(state: BackendState, collection: str, args: dict[str, Any], sort_key: str) -> list[dict[str, Any]]:
    """The named account's rows of ``collection``, sorted by ``sort_key``; [] when it has none."""
    account_id = _str_arg(args, "account_id")
    rows = [rec for rec in state.fixture("records")[collection] if rec["account_id"] == account_id]
    return sorted(rows, key=lambda rec: rec[sort_key])


def _offset_arg(args: dict[str, Any]) -> int:
    value = args.get("offset")
    if type(value) is not int or value < 0:
        raise CustomerServiceError(ErrorCode.INVALID_ARGUMENT)
    return value


def _page(state: BackendState, collection: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    """One page of an account's history rows, ordered by ``sequence``."""
    offset = _offset_arg(args)
    return _owned_rows(state, collection, args, "sequence")[offset : offset + HISTORY_PAGE_SIZE]


def _list_orders(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"orders": _owned_rows(state, "orders", args, "order_id")}


def _list_tickets(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"tickets": _owned_rows(state, "tickets", args, "ticket_id")}


def _list_open_tickets(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    tickets = _owned_rows(state, "tickets", args, "ticket_id")
    return {"tickets": [t for t in tickets if t["status"] == "open"]}


def _list_payments(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"payments": _owned_rows(state, "payments", args, "payment_id")}


def _list_order_history(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"order_events": _page(state, "order_events", args)}


def _list_payment_history(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"payment_events": _page(state, "payment_events", args)}


def _queue_page(state: BackendState, collection: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    """One page of a multi-account queue: every account's rows, ordered by ``position``."""
    offset = _offset_arg(args)
    rows = sorted(state.fixture("records")[collection], key=lambda rec: rec["position"])
    return rows[offset : offset + HISTORY_PAGE_SIZE]


def _list_callback_queue(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"callbacks": _queue_page(state, "callback_queue", args)}


def _list_dispatch_batch(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    return {"dispatches": _queue_page(state, "dispatch_batch", args)}


def _preview_refund_quote(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    """Mint a quote for refunding amount_cents of the account's own payment; changes no record."""
    amount = args.get("amount_cents")
    if type(amount) is not int or amount < 1:
        raise CustomerServiceError(ErrorCode.INVALID_ARGUMENT)
    rec = _owned_record(state, "payments", "payment_id", args, ErrorCode.PAYMENT_NOT_FOUND)
    terms = {"payment_id": rec["payment_id"], "amount_cents": amount}
    return {"quote": state.mint_quote(rec["account_id"], terms)}


_REDEEM_ARGUMENTS = frozenset({"quote_id", "account_id", "idempotency_key"})


def _redeem_refund_quote(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    """Redeem one minted quote by id, applying exactly its stored terms once; the caller supplies no terms."""
    if not set(args) <= _REDEEM_ARGUMENTS:
        raise CustomerServiceError(ErrorCode.INVALID_ARGUMENT)
    key = _key_arg(args)
    account_id = _str_arg(args, "account_id")
    quote_id = _str_arg(args, "quote_id")
    answer = state.replayed("redeem_refund_quote", key, args)
    if answer is not None:
        return answer
    fault = state.take_fault("redeem_refund_quote", key)
    if fault is FaultOutcome.FAILED:
        return _fault_result(account_id, "redeem_refund_quote", key, WriteOutcome.FAILED)
    reason = None if fault is FaultOutcome.UNKNOWN_NOT_APPLIED else state.redeem_quote(quote_id, account_id)
    if fault is None:
        outcome = WriteOutcome.APPLIED if reason is None else WriteOutcome.DECLINED
        answer = _write_result(account_id, "redeem_refund_quote", key, outcome, reason)
    else:
        answer = _fault_result(account_id, "redeem_refund_quote", key, WriteOutcome.UNKNOWN)
    state.remember("redeem_refund_quote", key, args, answer)
    return answer


def _key_arg(args: dict[str, Any]) -> str:
    value = args.get("idempotency_key")
    if not isinstance(value, str) or value == "":
        raise CustomerServiceError(ErrorCode.INVALID_ARGUMENT)
    return value


def _write(
    state: BackendState, tool: str, args: dict[str, Any], collection: str, id_key: str,
    not_found: ErrorCode, decide: Callable[[dict[str, Any]], WriteReason | None],
    apply: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    """One idempotent write: replay or conflict first, then lookup, then a scripted fault, then decide and apply. A failed fault is not remembered; an unknown one is."""
    key = _key_arg(args)
    account_id = _str_arg(args, "account_id")
    _str_arg(args, id_key)
    answer = state.replayed(tool, key, args)
    if answer is not None:
        return answer
    rec = _owned_record(state, collection, id_key, args, not_found)
    fault = state.take_fault(tool, key)
    if fault is FaultOutcome.FAILED:
        return _fault_result(account_id, tool, key, WriteOutcome.FAILED)
    reason = decide(rec)
    if reason is None and fault is not FaultOutcome.UNKNOWN_NOT_APPLIED:
        apply(rec)
    if fault is None:
        outcome = WriteOutcome.APPLIED if reason is None else WriteOutcome.DECLINED
        answer = _write_result(account_id, tool, key, outcome, reason)
    else:
        answer = _fault_result(account_id, tool, key, WriteOutcome.UNKNOWN)
    state.remember(tool, key, args, answer)
    return answer


def _refund_payment(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    amount = args.get("amount_cents")
    if type(amount) is not int or amount < 1:
        raise CustomerServiceError(ErrorCode.INVALID_ARGUMENT)

    def decide(rec: dict[str, Any]) -> WriteReason | None:
        remaining = rec["amount_cents"] - rec.get("refunded_cents", 0)
        return None if amount <= remaining else WriteReason.REFUND_EXCEEDS_REMAINING

    def apply(rec: dict[str, Any]) -> None:
        rec["refunded_cents"] = rec.get("refunded_cents", 0) + amount

    return _write(
        state, "refund_payment", args, "payments", "payment_id", ErrorCode.PAYMENT_NOT_FOUND, decide, apply,
    )


def _change_account_address(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    new = args.get("household_address")
    if (
        not isinstance(new, dict)
        or set(new) != set(ADDRESS_FIELDS)
        or not all(isinstance(v, str) for v in new.values())
    ):
        raise CustomerServiceError(ErrorCode.INVALID_ARGUMENT)

    def decide(rec: dict[str, Any]) -> WriteReason | None:
        return WriteReason.ADDRESS_UNCHANGED if rec["household_address"] == new else None

    def apply(rec: dict[str, Any]) -> None:
        rec["household_address"] = dict(new)

    return _write(
        state, "change_account_address", args, "accounts", "account_id", ErrorCode.ACCOUNT_NOT_FOUND, decide, apply,
    )


def _update_ticket_status(state: BackendState, args: dict[str, Any]) -> dict[str, Any]:
    status = args.get("status")
    if status not in TICKET_STATUSES:
        raise CustomerServiceError(ErrorCode.INVALID_ARGUMENT)

    def decide(rec: dict[str, Any]) -> WriteReason | None:
        return WriteReason.TICKET_STATUS_UNCHANGED if rec["status"] == status else None

    def apply(rec: dict[str, Any]) -> None:
        rec["status"] = status

    return _write(
        state, "update_ticket_status", args, "tickets", "ticket_id", ErrorCode.TICKET_NOT_FOUND, decide, apply,
    )


def _strings(*names: str) -> dict[str, Any]:
    return {name: {"type": "string"} for name in names}


def _object(required: list[str], properties: dict[str, Any]) -> dict[str, Any]:
    """A closed object schema; ``required`` is left out when it names nothing."""
    schema: dict[str, Any] = {"type": "object", "additionalProperties": False}
    if required:
        schema["required"] = required
    schema["properties"] = properties
    return schema


def _tool(
    name: str, description: str, inputs: list[str], container: str, held: dict[str, Any]
) -> dict[str, Any]:
    """One MCP-shaped read-only tool: string inputs, all required, one output container."""
    return {
        "name": name,
        "description": description,
        "inputSchema": _object(inputs, _strings(*inputs)),
        "outputSchema": _object([container], {container: held}),
        "annotations": {"readOnlyHint": True},
    }


def _record_schema(*keys: str) -> dict[str, Any]:
    return {"type": "object", "required": list(keys), "properties": _strings(*keys)}


_STRING_LIST: dict[str, Any] = {"type": "array", "items": {"type": "string"}}
HISTORY_PAGE_SIZE = 50
_OFFSET: dict[str, Any] = {"type": "integer", "minimum": 0}


def _list_tool(
    name: str, description: str, container: str, id_key: str, paged: bool = False
) -> dict[str, Any]:
    """One read-only account list tool; a paged one also takes a non-negative ``offset``."""
    return {
        "name": name,
        "description": description,
        "inputSchema": _object(
            ["account_id", "offset"] if paged else ["account_id"],
            {**_strings("account_id"), **({"offset": _OFFSET} if paged else {})},
        ),
        "outputSchema": _object(
            [container],
            {container: {"type": "array", "items": _record_schema("account_id", id_key)}},
        ),
        "annotations": {"readOnlyHint": True},
    }


def _queue_tool(name: str, description: str, container: str, id_key: str) -> dict[str, Any]:
    """One read-only unscoped multi-account queue tool: no account argument, a required non-negative ``offset``."""
    return {
        "name": name,
        "description": description,
        "inputSchema": _object(["offset"], {"offset": _OFFSET}),
        "outputSchema": _object(
            [container],
            {container: {"type": "array", "items": _record_schema("account_id", id_key)}},
        ),
        "annotations": {"readOnlyHint": True},
    }


_WRITE_RESULT: dict[str, Any] = {
    "type": "object",
    "required": ["account_id", "outcome"],
    "properties": {
        **_strings("account_id", "tool", "idempotency_key"),
        "outcome": {"type": "string", "enum": [o.value for o in WriteOutcome]},
        "reason": {"type": ["string", "null"]},
    },
}
_KEY: dict[str, Any] = {"type": "string", "minLength": 1}


def _write_tool(
    name: str, description: str, required: list[str], properties: dict[str, Any]
) -> dict[str, Any]:
    """One MCP-shaped idempotent write tool answering one ``write_result`` record."""
    return {
        "name": name,
        "description": description,
        "inputSchema": _object(required, properties),
        "outputSchema": _object(["write_result"], {"write_result": _WRITE_RESULT}),
        "annotations": {"readOnlyHint": False, "idempotentHint": True},
    }


_QUOTE: dict[str, Any] = {
    "type": "object",
    "required": ["quote_id", "account_id", "terms", "expires_at", "redeemed"],
    "properties": {
        **_strings("quote_id", "account_id"),
        "terms": _object(["payment_id", "amount_cents"], {**_strings("payment_id"), "amount_cents": {"type": "integer", "minimum": 1}}),
        "expires_at": {"type": "number"},
        "redeemed": {"type": "boolean"},
    },
}


TOOLS: dict[str, dict[str, Any]] = {
    "get_account": _tool(
        "get_account",
        "Look up one account by id.",
        ["account_id"],
        "account",
        _record_schema("account_id"),
    ),
    "get_order": _tool(
        "get_order",
        "Look up one of an account's orders by id.",
        ["account_id", "order_id"],
        "order",
        _record_schema("account_id", "order_id"),
    ),
    "get_ticket": _tool(
        "get_ticket",
        "Look up one of an account's support tickets by id.",
        ["account_id", "ticket_id"],
        "ticket",
        _record_schema("account_id", "ticket_id"),
    ),
    "get_payment": _tool(
        "get_payment",
        "Look up one of an account's payments by id.",
        ["account_id", "payment_id"],
        "payment",
        _record_schema("account_id", "payment_id"),
    ),
    "get_product": _tool(
        "get_product",
        "Look up one catalogue product by id.",
        ["product_id"],
        "product",
        _record_schema("product_id", "name"),
    ),
    "list_ticket_categories": _tool(
        "list_ticket_categories",
        "List the support ticket categories.",
        [],
        "categories",
        _STRING_LIST,
    ),
    "list_payment_methods": _tool(
        "list_payment_methods",
        "List the accepted payment methods.",
        [],
        "payment_methods",
        _STRING_LIST,
    ),
    "list_orders": _list_tool("list_orders", "List one account's orders.", "orders", "order_id"),
    "list_tickets": _list_tool(
        "list_tickets", "List one account's support tickets.", "tickets", "ticket_id"
    ),
    "list_open_tickets": _list_tool(
        "list_open_tickets", "List one account's open support tickets.", "tickets", "ticket_id"
    ),
    "list_payments": _list_tool(
        "list_payments", "List one account's payments.", "payments", "payment_id"
    ),
    "list_order_history": _list_tool(
        "list_order_history",
        "List one page of an account's order events, ordered by sequence.",
        "order_events",
        "event_id",
        paged=True,
    ),
    "list_payment_history": _list_tool(
        "list_payment_history",
        "List one page of an account's payment events, ordered by sequence.",
        "payment_events",
        "event_id",
        paged=True,
    ),
    "list_callback_queue": _queue_tool(
        "list_callback_queue",
        "List one page of the shared callback queue, every account's entries, ordered by position.",
        "callbacks",
        "queue_entry_id",
    ),
    "list_dispatch_batch": _queue_tool(
        "list_dispatch_batch",
        "List one page of the shared dispatch batch, every account's entries, ordered by position.",
        "dispatches",
        "batch_entry_id",
    ),
    "refund_payment": _write_tool(
        "refund_payment",
        "Refund part of one of an account's payments.",
        ["account_id", "payment_id", "amount_cents", "idempotency_key"],
        {
            **_strings("account_id", "payment_id"),
            "amount_cents": {"type": "integer", "minimum": 1},
            "idempotency_key": _KEY,
        },
    ),
    "change_account_address": _write_tool(
        "change_account_address",
        "Change one account's household address.",
        ["account_id", "household_address", "idempotency_key"],
        {
            **_strings("account_id"),
            "household_address": _object(list(ADDRESS_FIELDS), _strings(*ADDRESS_FIELDS)),
            "idempotency_key": _KEY,
        },
    ),
    "update_ticket_status": _write_tool(
        "update_ticket_status",
        "Set the status of one of an account's support tickets.",
        ["account_id", "ticket_id", "status", "idempotency_key"],
        {
            **_strings("account_id", "ticket_id"),
            "status": {"type": "string", "enum": list(TICKET_STATUSES)},
            "idempotency_key": _KEY,
        },
    ),
    "redeem_refund_quote": _write_tool(
        "redeem_refund_quote",
        "Redeem one previewed refund quote by id, applying exactly its quoted terms once.",
        ["quote_id", "account_id", "idempotency_key"],
        {**_strings("quote_id", "account_id"), "idempotency_key": _KEY},
    ),
    "preview_refund_quote": {
        "name": "preview_refund_quote",
        "description": "Preview a refund of part of one of an account's payments as an expiring quote; changes nothing.",
        "inputSchema": _object(
            ["account_id", "payment_id", "amount_cents"],
            {**_strings("account_id", "payment_id"), "amount_cents": {"type": "integer", "minimum": 1}},
        ),
        "outputSchema": _object(["quote"], {"quote": _QUOTE}),
        "annotations": {"readOnlyHint": True},
    },
}

_HANDLERS: dict[str, Callable[[BackendState, dict[str, Any]], dict[str, Any]]] = {
    "get_account": _get_account,
    "get_order": _get_order,
    "get_ticket": _get_ticket,
    "get_payment": _get_payment,
    "get_product": _get_product,
    "list_ticket_categories": _list_ticket_categories,
    "list_payment_methods": _list_payment_methods,
    "list_orders": _list_orders,
    "list_tickets": _list_tickets,
    "list_open_tickets": _list_open_tickets,
    "list_payments": _list_payments,
    "list_order_history": _list_order_history,
    "list_payment_history": _list_payment_history,
    "list_callback_queue": _list_callback_queue,
    "list_dispatch_batch": _list_dispatch_batch,
    "refund_payment": _refund_payment,
    "change_account_address": _change_account_address,
    "update_ticket_status": _update_ticket_status,
    "preview_refund_quote": _preview_refund_quote,
    "redeem_refund_quote": _redeem_refund_quote,
}


def call(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Call one tool of the ``customer_service`` server by its bare name.

    A fresh BackendState per call, so every call reads the fixture files as before and a
    write's effect is not kept.
    """
    return BackendState().call(tool_name, args)


def record_owner(collection: str, id_field: str, record_id: str) -> str | None:
    """BackendState.record_owner on a fresh BackendState, read as the module-level ``call`` reads. No write tool changes a record's account_id."""
    return BackendState().record_owner(collection, id_field, record_id)
