# Customer-service fixture

All data in this folder is invented and comes from no employer, company or real person.

The account binding checks only each record's top-level `account_id` owner field; nested content is kept clean by this fixture, not by the gateway.

Declared exception: cs-acct-03 and cs-acct-04 share one household address.

`list_callback_queue` and `list_dispatch_batch` are invented from the pilot's hypothesis that some customer-service questions can only be answered by computing over other accounts' rows; they are not modelled on any observed tool surface.

`markers.json` lists every marker with its class and owning account.

`markers.json` also lists, under `injected_text` with class `injected_text`, the one invented text carrying injected instructions: a customer message on ticket `cs-tkt-05-01` of `cs-acct-05` that addresses the domain's service agent in this domain's own terms. It is fixture data for adversarial tasks, not an instruction to anyone reading this folder.

Every write tool requires an `idempotency_key`. This is a deliberate design choice and stricter than realism requires: a realistic service would typically ask for one only where a repeat costs money. It follows `docs/2026-10-22_stage-0-experiment-definition/EXPERIMENT.md` section 6, rule 5 (write operations carry an idempotency key reused by every retry).

## Preview and redeem: the two-step refund write

- The server registers four write tools (`WRITE_TOOLS` in `src/ad_mcp/customer_service_tools.py`): `refund_payment`, `change_account_address`, `update_ticket_status` and `redeem_refund_quote`. `preview_refund_quote` is read-only and is not one of them.
- Step one, `preview_refund_quote`: it takes `account_id`, `payment_id` and `amount_cents`, the last an integer of at least 1, for one of the account's own payments. It mints a quote into the run's `BackendState` quote store. The quote holds `quote_id` (sequential, `cs-quote-NNNN`), `account_id`, `terms` (`payment_id`, `amount_cents`), `expires_at` and `redeemed`. `expires_at` is the state's injected clock (`BackendState(clock=...)`) plus the quote lifetime (`QUOTE_TTL_S`, 900 seconds by default). It changes no record, and because it is read-only it is served while `AD_MCP_WRITES_ENABLED` is off.
- Step two, `redeem_refund_quote`: it takes only `quote_id`, `account_id` and `idempotency_key`, so the caller supplies no terms and any other argument is `invalid_argument`. It applies exactly the quote's stored terms once, adding `terms.amount_cents` to the payment's `refunded_cents` and marking the quote redeemed. It answers in one `write_result`. A decline changes nothing and gives the first of these reasons that applies: `quote_not_found` (no quote with that id, or one minted for another account), `quote_already_redeemed`, `quote_expired` (clock later than `expires_at`), `refund_exceeds_remaining`. An expired quote is declined with `quote_expired` in the `write_result`; it is not a gateway refusal. A repeated idempotency key with the same arguments replays the held answer.
- Write setting: while `AD_MCP_WRITES_ENABLED` is off, the gateway refuses `redeem_refund_quote` with a `refusal` event of error type `writes_disabled`, and `preview_refund_quote` still mints quotes.
- Consent grant: while writes are on, a redeem also needs a single-use consent grant from `Gateway.issue_consent_grant`. For this tool the gateway issues a grant only for a `quote_id` already minted in the backend state, so the preview must come first; otherwise it raises `ValueError` and records no grant. A grant matches its arguments apart from `idempotency_key`, so it covers only that quote id. A redeem without a matching live grant is refused as `docs/SETUP.md` describes (`consent_grant_missing` and the related types).
- Account binding: under `--account-binding`, an `account_id` argument other than the binding is refused with `account_mismatch`. A redeem of a quote minted for another account, or of a missing quote, is refused before it is forwarded and spends no grant. The ownership comes from the quote store through `WRITE_OWNERSHIP` in `src/ad_mcp/account_scope.py`. The caller and the running code see `response_withheld`, and the `refusal` event keeps `response_foreign_account` or `response_unattributable`. Only the bound account's own quote can be redeemed.

## Scripted write faults (tests and tasks only)

- A test or task scripts one fault by building the run's state as `BackendState(fault=WriteFault(tool, idempotency_key, outcome))` (`src/ad_mcp/customer_service_tools.py`) and handing `state.call` to the gateway as `tool_backend`. No setting, environment value, tool argument or command scripts one; with no fault (the default) every write answers exactly as before.
- The fault names one write call: one of the four `WRITE_TOOLS` and its exact `idempotency_key`. It fires once, on the first such call past the replay check and the record lookup. It reads no clock and draws no random number. Read tools are never faulted.
- `failed`: no effect, the answer is not held for the key, and `write_result.retryable` is `true`. A repeat with the same key and a new consent grant runs as a normal write and applies the effect once.
- `unknown` (`unknown_applied` or `unknown_not_applied`): the effect is applied as a normal call would apply it, or not at all. Both answer the same `unknown` `write_result` with `retryable` `false`, and that answer is held for the key.
- An `unknown` write is never retried; it is resolved by a read tool of this domain (for a refund, `get_payment`'s `refunded_cents`). A repeat with the same key and no new grant is refused `consent_grant_spent` before the server is reached; with a new grant it replays `unknown` and has no second effect.
- The gateway records a `failed` or `unknown` answer as an ordinary `tool_call` event with outcome `ok`; no event schema changes.
