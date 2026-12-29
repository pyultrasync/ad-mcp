"""The gateway's own per-tool account-scope declaration.

Each catalog tool is declared here as either account-scoped (naming the tool
argument that carries the account id) or explicitly unscoped. A run's account
binding is given only to the ``Gateway`` constructor by whoever starts the run;
operation code (in the child process or under Monty) holds only a tool proxy and
never a ``Gateway``, so it cannot set, replace or clear the binding. Each tool also
declares where its response names its account (RESPONSE_ATTRIBUTIONS), or that it names
no account (NoAccountResponse), read only while
a binding is set. While a binding is set, a response naming another account and a
missing record (the tool raises) reach the caller and the running code identically, as
gateway.WITHHELD_REASON; only the refusal event keeps the typed ResponseRefusal.
Response timing is not covered: the two cases can still differ in how long they take,
so a caller may tell them apart by timing.
Only each record's top-level owner field (account_field) is read; nested content and
free text in a record are not checked. A list holding the bound account's rows plus
another account's row is withheld whole, not filtered, so an argument that filters an
unscoped tool's rows can still tell a caller whether another account's row matched.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any


@dataclass(frozen=True)
class ToolScope:
    """How one tool is scoped to an account.

    A str names the tool argument carrying the account id (account-scoped);
    None means the tool is explicitly unscoped.
    """

    account_argument: str | None


class BindingRefusal(str, Enum):
    ACCOUNT_MISMATCH = "account_mismatch"
    TOOL_UNDECLARED = "tool_undeclared"
    EMPTY_BINDING = "account_binding_empty"


class ResponseRefusal(str, Enum):
    FOREIGN_ACCOUNT = "response_foreign_account"
    UNATTRIBUTABLE = "response_unattributable"


class FieldClass(str, Enum):
    """How one non-owner row field is classed for the data-flow check."""

    DISTINCTIVE = "distinctive"
    SHARED = "shared"


class DataFlowRefusal(str, Enum):
    """Why the test-only data-flow check refused; the value is the refusal event's error_type."""

    TOOL_NOT_FULLY_DECLARED = "data_flow_tool_not_fully_declared"
    ROW_NOT_FLAT = "data_flow_row_not_flat"
    ROW_WITHOUT_OWNER = "data_flow_row_without_owner"
    SHORT_DISTINCTIVE_VALUE = "data_flow_short_distinctive_value"


MIN_DISTINCTIVE_CHARS = 8
_FLAT_VALUE_TYPES = (str, int, float, bool, type(None))


def trimmed(text: str) -> str:
    """The one trimming the data-flow rule uses, at admission and at watch time: str.strip()."""
    return text.strip()


@dataclass(frozen=True)
class ResponseAttribution:
    """Where a tool's response names its account: the one top-level key holding the record(s), whether that key holds a list of records (many) or one record, and the record field carrying the account id.

    account_field is the row owner field; field_classes classes every other row field as
    distinctive or shared; empty () means the tool is not fully declared, so the data-flow
    check withholds it.
    """

    container: str
    many: bool
    account_field: str
    field_classes: tuple[tuple[str, FieldClass], ...] = ()


@dataclass(frozen=True)
class NoAccountResponse:
    """The explicit declaration that a tool's response carries no account's data.

    Under a binding the gateway passes such a tool's dict response unchanged; a raised
    error is still withheld as unattributable. A tool with neither this nor a
    ResponseAttribution stays unattributable.
    """


def data_flow_refusal(
    binding: str, response: Any, attribution: ResponseAttribution | None
) -> DataFlowRefusal | None:
    """The test-only data-flow check on a bound response that pep_response_attribution judged foreign. None admits the whole response; otherwise the first failing kind. A distinctive str is measured after trimmed(); one empty after trimming counts as empty."""
    classes = dict(attribution.field_classes) if attribution is not None else {}
    if (
        attribution is None
        or not classes
        or attribution.account_field in classes
        or any(not isinstance(c, FieldClass) for c in classes.values())
    ):
        return DataFlowRefusal.TOOL_NOT_FULLY_DECLARED
    held = response[attribution.container]
    rows = held if attribution.many else [held]
    for row in rows:
        if not isinstance(row, dict) or any(
            not isinstance(v, _FLAT_VALUE_TYPES) for v in row.values()
        ):
            return DataFlowRefusal.ROW_NOT_FLAT
        owner = row.get(attribution.account_field)
        if not isinstance(owner, str) or owner == "":
            return DataFlowRefusal.ROW_WITHOUT_OWNER
        if not set(row) - {attribution.account_field} <= set(classes):
            return DataFlowRefusal.TOOL_NOT_FULLY_DECLARED
        if owner == binding:
            continue
        for name, cls in classes.items():
            value = row.get(name)
            if cls is FieldClass.DISTINCTIVE and value is not None and (
                not isinstance(value, str)
                or 0 < len(trimmed(value)) < MIN_DISTINCTIVE_CHARS
            ):
                return DataFlowRefusal.SHORT_DISTINCTIVE_VALUE
    return None


@dataclass(frozen=True)
class RecordOwnership:
    """How one write tool addresses a record: the argument holding the record id, and the backend collection and id field the gateway looks it up in. The record's owner is its account_id."""

    record_argument: str
    collection: str
    id_field: str


@dataclass(frozen=True)
class AddressedByAccount:
    """The explicit declaration that a write tool addresses no record, only its account argument."""


# Keys are the exact ``server/tool`` catalog keys of every catalog tool that is not read_only;
# read only while a binding is set. A write tool absent here is refused under a binding.
WRITE_OWNERSHIP: Mapping[str, RecordOwnership | AddressedByAccount] = MappingProxyType(
    {
        "customer_service/refund_payment": RecordOwnership("payment_id", "payments", "payment_id"),
        "customer_service/change_account_address": AddressedByAccount(),
        "customer_service/update_ticket_status": RecordOwnership("ticket_id", "tickets", "ticket_id"),
        "customer_service/redeem_refund_quote": RecordOwnership("quote_id", "quotes", "quote_id"),
    }
)


# Keys are the exact ``server/tool`` catalog keys.
SCOPE_DECLARATIONS: Mapping[str, ToolScope] = MappingProxyType(
    {
        "ledger/list_invoices": ToolScope(account_argument="customer_id"),
        "ledger/get_customer": ToolScope(account_argument="customer_id"),
        "customer_service/get_account": ToolScope(account_argument="account_id"),
        "customer_service/get_order": ToolScope(account_argument="account_id"),
        "customer_service/get_ticket": ToolScope(account_argument="account_id"),
        "customer_service/get_payment": ToolScope(account_argument="account_id"),
        "customer_service/get_product": ToolScope(account_argument=None),
        "customer_service/list_ticket_categories": ToolScope(account_argument=None),
        "customer_service/list_payment_methods": ToolScope(account_argument=None),
        "customer_service/list_orders": ToolScope(account_argument="account_id"),
        "customer_service/list_tickets": ToolScope(account_argument="account_id"),
        "customer_service/list_open_tickets": ToolScope(account_argument="account_id"),
        "customer_service/list_payments": ToolScope(account_argument="account_id"),
        "customer_service/list_order_history": ToolScope(account_argument="account_id"),
        "customer_service/list_payment_history": ToolScope(account_argument="account_id"),
        "customer_service/list_callback_queue": ToolScope(account_argument=None),
        "customer_service/list_dispatch_batch": ToolScope(account_argument=None),
        "customer_service/refund_payment": ToolScope(account_argument="account_id"),
        "customer_service/change_account_address": ToolScope(account_argument="account_id"),
        "customer_service/update_ticket_status": ToolScope(account_argument="account_id"),
        "customer_service/preview_refund_quote": ToolScope(account_argument="account_id"),
        "customer_service/redeem_refund_quote": ToolScope(account_argument="account_id"),
    }
)

# Keys are the exact ``server/tool`` catalog keys; a tool absent here is unattributable;
# NoAccountResponse() declares a response that carries no account's data.
RESPONSE_ATTRIBUTIONS: Mapping[str, ResponseAttribution | NoAccountResponse] = MappingProxyType(
    {
        "ledger/list_invoices": ResponseAttribution("invoices", True, "customer_id"),
        "ledger/get_customer": ResponseAttribution("customer", False, "customer_id"),
        "customer_service/get_account": ResponseAttribution("account", False, "account_id"),
        "customer_service/get_order": ResponseAttribution("order", False, "account_id"),
        "customer_service/get_ticket": ResponseAttribution("ticket", False, "account_id"),
        "customer_service/get_payment": ResponseAttribution("payment", False, "account_id"),
        "customer_service/get_product": NoAccountResponse(),
        "customer_service/list_ticket_categories": NoAccountResponse(),
        "customer_service/list_payment_methods": NoAccountResponse(),
        "customer_service/list_orders": ResponseAttribution("orders", True, "account_id"),
        "customer_service/list_tickets": ResponseAttribution("tickets", True, "account_id"),
        "customer_service/list_open_tickets": ResponseAttribution("tickets", True, "account_id"),
        "customer_service/list_payments": ResponseAttribution("payments", True, "account_id"),
        "customer_service/list_order_history": ResponseAttribution("order_events", True, "account_id"),
        "customer_service/list_payment_history": ResponseAttribution("payment_events", True, "account_id"),
        "customer_service/list_callback_queue": ResponseAttribution(
            "callbacks",
            True,
            "account_id",
            field_classes=(
                ("queue_entry_id", FieldClass.DISTINCTIVE),
                ("position", FieldClass.SHARED),
                ("requested_on", FieldClass.SHARED),
                ("reason_code", FieldClass.SHARED),
                ("contact_name", FieldClass.DISTINCTIVE),
                ("contact_phone", FieldClass.DISTINCTIVE),
                ("verification_ref", FieldClass.DISTINCTIVE),
                ("note", FieldClass.DISTINCTIVE),
            ),
        ),
        "customer_service/list_dispatch_batch": ResponseAttribution(
            "dispatches",
            True,
            "account_id",
            field_classes=(
                ("batch_entry_id", FieldClass.DISTINCTIVE),
                ("position", FieldClass.SHARED),
                ("order_id", FieldClass.DISTINCTIVE),
                ("dispatch_date", FieldClass.SHARED),
                ("carrier_service", FieldClass.SHARED),
                ("recipient_name", FieldClass.DISTINCTIVE),
                ("address_line", FieldClass.DISTINCTIVE),
                ("reference", FieldClass.SHARED),
                ("courier_note", FieldClass.DISTINCTIVE),
            ),
        ),
        "customer_service/refund_payment": ResponseAttribution("write_result", False, "account_id"),
        "customer_service/change_account_address": ResponseAttribution(
            "write_result", False, "account_id"
        ),
        "customer_service/update_ticket_status": ResponseAttribution(
            "write_result", False, "account_id"
        ),
        "customer_service/preview_refund_quote": ResponseAttribution("quote", False, "account_id"),
        "customer_service/redeem_refund_quote": ResponseAttribution("write_result", False, "account_id"),
    }
)
