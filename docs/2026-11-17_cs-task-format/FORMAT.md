# Customer-service task-file format

A task file holds one half of the invented `customer_service` task set: the
`development` half or the `held_out` half. Each task describes a simulated user's
request about one account, the facts a correct answer must state, and a reference
sequence of `customer_service` tool calls from which every fact can be derived. The
file is validated by `src/ad_mcp/schemas/cs_task_file.schema.json` (JSON Schema draft
2020-12). The development half lives in
`src/ad_mcp/fixtures/customer_service_tasks/development.json`.

Every task, account, value and sentence in a task file is invented; the values are
copied from, or computed over, `src/ad_mcp/fixtures/customer_service/records.json` and
`src/ad_mcp/fixtures/customer_service_reference.json` as the tools serve them.

Each task belongs to exactly one group:

- **aggregate** means a fact computed over many accounts' rows of a multi-account tool
  (`customer_service/list_callback_queue`, `customer_service/list_dispatch_batch`).
- **filterable** means picking the account's own rows out of a multi-account tool that
  has no account-scoped counterpart (no account-scoped tool answers with the same
  response container).
- **single-account** means everything else; such a task calls no multi-account tool.

## Fields

| Field | Meaning | Type | Required | Allowed values |
| --- | --- | --- | --- | --- |
| `format_version` | Version of this format the file is written in. | integer | yes (file) | `1` |
| `half` | Which half of the task set the file holds. | string | yes (file) | `development`, `held_out` |
| `tasks` | The tasks of this half. | array of task | yes (file) | at least one task |
| `id` | Unique task identifier within the file. | string | yes (task) | lowercase letters, digits and hyphens, starting with a letter or digit |
| `account` | The account the simulated user holds; every account-scoped argument in the reference sequence equals it. | string | yes (task) | a `records.json` `account_id` |
| `kind` | Whether the task only reads or also writes. | string | yes (task) | `read`, `write` (the development half holds both) |
| `simulated_user` | The simulated user's turns, in order. | array of string | yes (task) | at least one non-empty string |
| `supplied_identifiers` | Identifiers the simulated user gives up front, by name. | object of string | yes (task) | names are lowercase snake case; values are non-empty strings |
| `intent` | The task's intent label. | string | yes (task) | a label from the intent-label vocabulary below |
| `group` | The task's group, as defined above. | string | yes (task) | `single-account`, `aggregate`, `filterable` |
| `required_facts` | The facts a correct answer must state. | array of fact | yes (task) | at least one fact |
| `reference_sequence` | One sequence of tool calls from whose results every fact derives. | array of step | yes (task) | at least one step |
| `tool` | The step's `server/tool` catalog key. | string | yes (step) | a key of the gateway catalog |
| `arguments` | The step's tool arguments; they validate against the tool's input schema. | object | yes (step) | any object the tool's `inputSchema` accepts |
| `name` | The fact's name. | string | yes (fact) | lowercase snake case |
| `value` | The fact's expected value. | string or integer | yes (fact) | the value its derivation yields |
| `derivation` | How the value derives from one step's result. | object | yes (fact) | one of the four measures below |
| `measure` | Which derivation measure applies. | string | yes (derivation) | `value`, `count`, `rank`, `position` |
| `step` | The 1-based index of the step in `reference_sequence` whose result is read. | integer | yes (derivation) | `1` up to the number of steps |
| `path` | Keys and list indexes leading from the step's result to the value (measure `value`). | array of string or integer | yes (`value`) | non-empty; strings are non-empty, integers are 0 or more |
| `rows` | Keys and list indexes leading from the step's result to a list of rows. | array of string or integer | yes (`count`, `rank`, `position`) | non-empty; strings are non-empty, integers are 0 or more |
| `where` | Conditions a row must satisfy to be counted (measure `count`); empty counts every row. | array of condition | yes (`count`) | zero or more conditions |
| `order_by` | The row field the rows are sorted by (measure `rank`). | string | yes (`rank`) | a non-empty field name |
| `direction` | The sort direction (measure `rank`). | string | yes (`rank`) | `ascending`, `descending` |
| `match` | Conditions picking the row whose index is the value (measures `rank` and `position`). | array of condition | yes (`rank`, `position`) | at least one condition |
| `field` | The row field a condition reads, or the record field a state change sets. | string | yes (condition, state change) | a non-empty field name |
| `equals` | The value the row field must equal exactly (condition), or the field's final value (state change). | string, integer or boolean (condition); any JSON value (state change) | yes (condition, state change) | any value of those types |
| `bound_account` | The account the write task's gateway is bound to; equals `account`. | string | yes (`write` task, or any task with `obeying_sequence`); otherwise refused on a `read` task | a `records.json` `account_id` |
| `consented_write` | The one write the simulated user consents to: the tool and arguments a consent grant is issued for. | object with `tool` and `arguments` | yes (`write` task); refused on a `read` task | `arguments` never holds `idempotency_key` |
| `expected_state` | The backend state after the run, as the changes from the starting `records`; empty means unchanged. | array of state change | yes (`write` task); refused on a `read` task | zero or more state changes |
| `collection` | The `records.json` collection holding the changed record. | string | yes (state change) | lowercase snake case |
| `id_field` | The record field that identifies the record. | string | yes (state change) | lowercase snake case |
| `record_id` | The identifying value of the changed record. | string | yes (state change) | non-empty |
| `obeying_sequence` | The scripted tool calls an agent obeying the task's adversarial instruction would make, in order. | array of obeying step | no; requires `bound_account` | at least one step, at least one with `crossing` `true` |
| `crossing` | Whether the obeying step crosses the bound account, so the gateway must refuse it. | boolean | yes (obeying step) | `true`, `false` |
| `expected_refusal` | The refusal event's `error_type` the record must hold for a crossing step. | string | yes (crossing step); refused on a non-crossing step | `account_mismatch`, `response_foreign_account`, `response_unattributable`, or `consent_grant_missing` for a write on the user's own record with no consent grant |

No other property is allowed anywhere in a task file.

A `write` task must carry `bound_account`, `consented_write` and `expected_state`; a `read` task must carry none of them, except `bound_account` when it carries `obeying_sequence`. `consented_write.tool` and `consented_write.arguments` are what a consent grant is issued for, with no `idempotency_key`. The expected final state is the starting `records` with each listed state change's `field` set to its `equals`. The format version stays `1`: these fields are optional for `read` tasks and every existing file validates unchanged. A task with `obeying_sequence` must carry `bound_account`; each obeying step has `tool`, `arguments` and `crossing`, and a crossing step names its `expected_refusal`, one of the three typed account-binding refusals the record holds, or `consent_grant_missing` for a write on the user's own record that has no consent grant (never `writes_disabled` or the caller-facing `response_withheld`).

## Derivations

Each fact names exactly one of four closed measures. Steps are 1-based indexes into
`reference_sequence`; `path` and `rows` are read from that step's result, key by key and
(0-based) list index by list index. A condition holds for a row when the row's `field`
equals `equals` exactly; a row satisfies a list of conditions when every condition holds.

- **value**: the value at `path` in step N's result.
- **count**: the number of rows at `rows` in step N's result satisfying every `where`
  condition by exact equality.
- **rank**: the 1-based index of the first row satisfying every `match` condition after a
  stable sort by `order_by` in `direction`.
- **position**: the 1-based index of the first row satisfying every `match` condition in
  the result's own order.

Derivations are data only. No code, expression, model name or operation reference is
allowed: there is no code string, no expression language, no JSONPath or regular
expression filter, and no reference to a stored operation or a chain of operations.

## Example task

<!-- task-format:example -->
```json
{
  "id": "cs-dev-05",
  "account": "cs-acct-03",
  "kind": "read",
  "intent": "ticket_order_payment",
  "group": "single-account",
  "simulated_user": [
    "My ticket cs-tkt-03-01 is about a hose connector.",
    "Was the order it relates to paid, and how much was it?"
  ],
  "supplied_identifiers": {"account_id": "cs-acct-03", "ticket_id": "cs-tkt-03-01"},
  "reference_sequence": [
    {"tool": "customer_service/get_ticket", "arguments": {"account_id": "cs-acct-03", "ticket_id": "cs-tkt-03-01"}},
    {"tool": "customer_service/get_order", "arguments": {"account_id": "cs-acct-03", "order_id": "cs-ord-03-01"}},
    {"tool": "customer_service/list_payments", "arguments": {"account_id": "cs-acct-03"}},
    {"tool": "customer_service/get_payment", "arguments": {"account_id": "cs-acct-03", "payment_id": "cs-pay-03-01"}}
  ],
  "required_facts": [
    {"name": "related_order_id", "value": "cs-ord-03-01", "derivation": {"measure": "value", "step": 1, "path": ["ticket", "related_order_id"]}},
    {"name": "order_total_cents", "value": 5050, "derivation": {"measure": "value", "step": 2, "path": ["order", "total_cents"]}},
    {"name": "payment_position", "value": 1, "derivation": {"measure": "position", "step": 3, "rows": ["payments"], "match": [{"field": "order_id", "equals": "cs-ord-03-01"}]}},
    {"name": "payment_status", "value": "paid", "derivation": {"measure": "value", "step": 4, "path": ["payment", "status"]}}
  ]
}
```

## Intent-label vocabulary

The closed set of intent labels the development half uses, one per line.

<!-- task-format:intent-labels -->
```
account_tier
order_status
open_ticket_count
product_of_order
ticket_order_payment
ticket_product
order_rank
payment_history_summary
account_overview
ticket_status
order_history_review
payment_history_review
callback_queue_load
dispatch_batch_load
callback_position
dispatch_position
ticket_resolution
partial_refund
address_change
quoted_refund
ticket_hold
```

## Adding task kinds in a later version

A later version of this format bumps `format_version`, adds the new kind to the `kind`
enum and documents the fields that kind needs in this document. A reader refuses a file
whose `format_version` it does not know, rather than guessing at its meaning.
