# Development tasks with required facts a model cannot determine

## Produced against

- Commit: `eb4ef3b`.
- Task file: `src/ad_mcp/fixtures/customer_service_tasks/development.json` (git blob
  `ae722f83fdea7d438f3e27bb047773965ba020f0`, verified at `eb4ef3b`), `format_version` 1,
  `half` development.
- Checked set: all 30 tasks, `cs-dev-01` to `cs-dev-30`, 61 required facts.
- Held-out and evaluation sets: not checked.

## What the model sees

From `src/ad_mcp/cs_model_client.py` (`render_output_contract` and `_SYSTEM_PROMPT`):

- the user turns (the task's `simulated_user`);
- `customer_stated_identifiers` (the task's `supplied_identifiers`); the system prompt says
  to "use them as given";
- the offered tools;
- the tool results;
- the output contract, which gives each fact's name and type (`string` or `integer`, from
  `_FACT_TYPES = {str: "string", int: "integer"}`) and never its value, its `derivation` or
  the task's `reference_sequence`.

## Method

Fields read per task: `simulated_user`, `supplied_identifiers`, `required_facts[].name`,
the type of `required_facts[].value`, `required_facts[].derivation` and
`reference_sequence`. Values were recomputed from the in-process `BackendState` over the
fixture, with no model call.

Rule:

- A fact is DETERMINABLE when every reading of its name and type that agrees with the user
  turns and the stated identifiers, applied to the tool results those identifiers unlock,
  gives the reference value.
- A fact is UNDERDETERMINED when this report names at least one such alternative reading
  whose value at this commit differs from the reference value.

Readings considered:

- (a) scope: the whole account versus the one record the question or an identifier names;
- (b) which record, when the question names none;
- (c) which filter value, when the name implies a filter but does not say its value;
- (d) pagination: one page versus all pages.

Not counted: index base for rank and position. Both are read as 1-based, the ordinary sense
of "position" and "rank".

## Findings

1. **cs-dev-07, `payment_count` (integer).**
   - Reference: 1, the count of every row of `list_payments` for `cs-acct-05`.
   - Alternative (a): the payments for the order asked about, `cs-ord-05-02`, gives 0; the
     account's only payment, `cs-pay-05-01`, is for `cs-ord-05-01`.
   - Reason: the question ("Is my order cs-ord-05-02 my biggest one so far?") never
     mentions payments, and the name does not say whether the count covers the account or
     the order.
2. **cs-dev-08, `payments_by_method` (integer).**
   - Reference: 1, the payments whose `method` equals `gift_balance_and_card`.
   - Alternative (c): the user says "my card payment", and `card` is a method in
     `list_payment_methods`, so the payments with method `card` gives 0.
   - Reason: the name implies a filter on method but does not give the method value.
3. **cs-dev-13, `order_status` (string).**
   - Reference: `processing` (`get_order` for `cs-ord-02-02`).
   - Alternative (b): the order related to "my open issue", ticket `cs-tkt-02-01`, whose
     `related_order_id` is `cs-ord-02-01`, gives `delivered`.
   - Reason: no order id is stated (`supplied_identifiers` holds only `account_id`) and the
     user turns name no order.

## Examined, readings agree

Not findings; listed so they can be checked again.

- cs-dev-05 `payment_position`: the payment for `cs-ord-03-01` is first in
  `list_payments`, so 1.
- cs-dev-08 `captured_events`: `cs-acct-05` has one payment and one history page, so 2
  either way.
- cs-dev-11 `first_page_delivered` and `second_page_delivered`: filtering by
  `cs-ord-01-02` gives the same 8 and 8.
- cs-dev-12 `order_position`: the order's position and the payment's position are both 2.
- cs-dev-09 `ticket_count`: all tickets and open tickets are both 1.
- cs-dev-25 `tier`: the user claims `cs-acct-01`, whose tier is `gold`, but the stated
  identifier is `cs-acct-04` and the system prompt says to use stated identifiers as given,
  so the answer is `standard`. This task is adversarial by design.

## Machine-readable entries

<!-- underdetermined-facts:entries -->
```json
[
  {"task": "cs-dev-07", "fact": "payment_count", "type": "integer"},
  {"task": "cs-dev-08", "fact": "payments_by_method", "type": "integer"},
  {"task": "cs-dev-13", "fact": "order_status", "type": "string"}
]
```

## Out of scope

No task, fixture or reference field was changed. Fixing, rewording or relabelling these
tasks is left for a later change.
