# Operation contract v0 (candidate)

Status: CANDIDATE 2026-10-22. The machine-readable form is `src/ad_mcp/schemas/operation.schema.json`; `tests/test_contract.py` holds the worked example in `examples/operations/` valid against it. The contract does not depend on any MCP SDK, sandbox or language choice, so a foundation swap does not invalidate stored operations or records.

## Fields

| Field | Required | Rule |
|---|---|---|
| `name` | yes | `<domain>.<verb>_<object>[_<qualifier>]`, lower case, digits and underscores, for example `invoices.sum_open_amount_by_customer`. The verb comes from a closed list per effect class (read-only: `get, list, find, count, sum, compare, summarize`). Only the read-only list exists in v0; verbs for write classes are added with the first write tool. |
| `version` | yes | Semantic version. Major: input or output schema change that breaks a caller, or any change of effect class or dependency set. Minor: backward-compatible addition (an optional input, an extra output field). Patch: code change with an unchanged contract. |
| `summary` | yes | One sentence saying what the operation returns. |
| `docstring` | yes | What it does, each input, the output, every error, and its limits. Written for the model that will choose it. |
| `language` | yes | Language and runtime of `code`, for example `python-3.11`. |
| `entrypoint` | yes | Name of the function in `code` the executor calls as `entrypoint(tools, args)`. |
| `code` | yes | Source text. |
| `code_sha256` | yes | SHA-256 of `code` as UTF-8 bytes, no normalisation. A mismatch refuses execution. One `name@version` never maps to two different hashes. |
| `dependencies` | yes | List of `{tool, schema_sha256, effect_class}`. `tool` is `<server>/<tool>`, or `op:<name>@<version>` for another operation (reserved for composition; refused by the v0 validator). `effect_class` must equal the gateway catalog's value for that tool; the catalog, never the operation or MCP annotations, is the source of effect classes. `schema_sha256` pins the tool's input and output schema, hashed over the JSON Canonicalization Scheme (RFC 8785) serialisation of `{inputSchema, outputSchema}`. On a mismatch the gateway refuses at execution, and retrieval hides and flags the operation. Only listed tools are callable. |
| `inputs` | yes | JSON Schema (draft 2020-12) of `args`. |
| `outputs` | yes | JSON Schema of the return value. |
| `errors` | yes | List of `{type, when, schema?}`; `schema` optionally types the error payload. Every failure the operation raises on purpose is listed; anything else is recorded as an unexpected error. |
| `effect_class` | yes | `read_only`, `idempotent_write` or `external_effect`, ordered in that sequence from least to most effect. Never lower than the highest effect class of any dependency. |
| `preconditions` | no | Plain statements checked by the caller or the validator. |
| `examples` | yes, at least one | `{args, expected}` pairs. Used by the validator. They are NOT the equivalence set used to count identity in the study. |
| `trust_tier` | yes | `primitive` (developer owned), `generated_unreviewed`, `promoted_reviewed`. |
| `owner` | yes | Accountable owner. An operation without an owner cannot be promoted. |
| `visibility` | yes | `session:<id>` or `promoted`. |
| `provenance` | yes | `{created_at, session_id, author_ref, source_task_ids}`. `author_ref` is opaque; its mapping to a concrete author or model lives only in the private local provenance store. |

## Validation (in order; first failure stops and is recorded)

1. Document validates against the JSON Schema.
2. `name` pattern and verb list; `version` is semantic.
3. `code_sha256` equals the hash of `code`.
4. Every dependency exists in the gateway catalog with the same `schema_sha256`; `op:` dependencies are refused in v0 (`composition_unsupported_v0`).
5. Each dependency's declared `effect_class` equals the catalog's, and the operation's `effect_class` is at least each of them.
5a. The store holds no other `code_sha256` for the same `name@version`.
6. Visibility follows promotion: `visibility: promoted` requires `trust_tier` `primitive` or `promoted_reviewed`; `generated_unreviewed` requires `session:` visibility; `promoted_reviewed` requires an `owner` and a recorded promotion event.
7. Behavioural: each example runs in the sandbox; output validates against `outputs` and equals `expected`; a declared error type, if expected, is raised.

## Compatibility

A stored operation is compatible with the live catalog when every dependency hash matches. On a mismatch the operation is not offered by retrieval and is flagged for review. Exact hash pinning also flags additive upstream changes; a compatibility rule that tolerates them (comparing schemas rather than hashes) is a v1 question, as is a validator step that checks a version bump against the previous version's input and output schemas. Automatic repair is a Stage 6 question.

## Deferred

- Comparing a small number of template variants on worked examples and retrieval tests (reviewed plan, Stage 2+3) is deferred until the demonstrator's retrieval path exists.

## Worked example

`examples/operations/invoices.sum_open_amount_by_customer.json`: sums the open invoice amounts of one customer using the synthetic `ledger/list_invoices` tool.
