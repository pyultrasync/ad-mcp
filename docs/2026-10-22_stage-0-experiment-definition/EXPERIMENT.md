# Stage 0: experiment definition and pre-registration (draft r4, not locked)

Status: DRAFT r4, 2026-10-22. Not locked. Section 16 says when and how it is locked. Values marked `<pre-pilot>` are fixed before the pilot, from the declared workload or from what matters in practice. Values marked `<from pilot>` are fixed by the sizing method in section 15. None is chosen after any study task exists.

## 1. Question

Does a maintained library of structured operations, built on MCP tools and executed through Code Mode, reduce the correctness-gated cost of completing a repeated task stream compared with calling tools directly, writing a fresh snippet for every task, or caching earlier successful snippets without a contract?

The comparison against the naive cache is the decisive one. A library that only matches a cache does not justify contracts, versioning and maintenance unless it is better on the registered rescue dimension (section 10).

## 2. Workload model

Declared target: one operator issuing repeated project tasks against a small, fixed tool domain. A multi-tenant long tail is a later study.

The task stream is generated, so its distribution is declared:

- The domain has `K` intent families. A family is a task template with typed parameters (for example "total open invoice amount for customer X").
- Each task draws a family by a rank-frequency law with exponent `s`, and its parameters uniformly from the family's parameter pool. Exact repeats (same family and parameters) occur as the declared workload produces them.
- A fraction `n` of later-segment tasks come from families absent from the earlier segment (novel demand).
- `K`, `n`, the stream length and the earlier-to-later split ratio are `<pre-pilot>`, set from the declared workload. `s` is a registered grid of at least three values `<pre-pilot>`, all of which are run.
- The pilot never tunes `K`, `s`, `n`, the stream length or the split.

## 3. Tools in the first study

Synthetic and read-only. Every tool is deterministic on its inputs. Its effect class is declared by the gateway catalog, never by an operation or by MCP annotations, which the specification says to treat as untrusted unless they come from trusted servers; this design never trusts them. Tools are defined from a written interface specification authored before any task or operation.

## 4. Operation identity

- **Record identity** (bookkeeping): `name@version` plus `code_sha256`, the SHA-256 of the code text as UTF-8 bytes with no normalisation. One `name@version` never maps to two different `code_sha256` values.
- **Behavioural identity** ("is this the same operation"): two operations are the same for a family when, on every input of that family's equivalence set, both return outputs equal under the family's comparator, or both raise the same declared error type. Contract equivalence (same input schema, output schema and dependency set, compared as canonical JSON) is a pre-filter: operations that fail it are never compared behaviourally.
- **Where identity is used**: behavioural identity counts distinct operations for the "reuse against store size" curve (duplicates are counted once) and for the duplicate rate of each store. Record identity is used for everything else.
- Three input sets per family are written with the family and are pairwise disjoint: generation and example inputs, promotion inputs, equivalence inputs. Promotion and equivalence inputs never appear as task parameters.
- Other candidate definitions (structural, embedding similarity, judged) are recorded for Stage 6 and count nothing here.

## 5. Signals, and what the system under test may see

- **Runtime signals** are what the system under test can see: an attempt ends `ok` (returned a value that validates against the output schema) or `error`, `timeout`, `cancelled`, `refused`.
- **Ground truth** is held by the harness: the intent key, `repeat_of`, checkers, expected outputs, reference solutions. Tasks reach the system under test as request text only. The serving model, retriever, cache and store never read ground truth, the ground-truth record (section 7) or the `demand` events' ground-truth fields.
- Retries, re-asks and cache admission use runtime signals only.
- **Promotion is the one registered exception, and it is part of D's treatment**: the harness uses the ground-truth family of the task that produced an operation to select that family's acceptance tests, and runs them (section 8). Only one pass or fail bit per operation leaves the harness; test output, expected values and diffs never reach any component of the system under test, and a failed operation is never regenerated using them. In a deployed system acceptance tests are supplied by the operation's accountable owner; the study simulates this with tests written by the task author per family, and their authoring cost is reported. Because this gives D information that plain C lacks, a variant **C+v** (the cache with an acceptance check at admission) is run and reported. D and C+v still differ in more than contracts: contracts and validation, session-private visibility with promotion every `L` tasks, and indexed text (section 8). The D versus C+v comparison is therefore reported as descriptive, with those differences listed, and does not isolate the effect of contracts alone.

## 6. Counting rules

Every runtime count comes from typed events in the execution record (`src/ad_mcp/schemas/event.schema.json`). Each event has exactly one kind.

| Kind | Meaning |
|---|---|
| `demand` | a task instance arrives. Written by the harness. Carries the task id, the ground-truth intent key `(family, parameters)` and `repeat_of`: null, or the id of the earliest earlier task in the stream with the same intent key |
| `attempt` | one execution try for a task. Carries `attempt_no` and `attempt_kind`: exactly one of `first`, `retry` (the previous attempt for this task ended with a runtime failure) or `reask` (the previous attempt ended `ok` and the serving model, by its own runtime judgment, tried again), and optionally `executor`: the name of the executor that ran, or was selected to run, the attempt (absent in records written before the field existed), and optionally `code_origin`: `model_written` when the attempt was of a `generated_unreviewed` operation that an opt-in setting let run, null otherwise (absent in records written before the field existed) |
| `tool_call` | one call from executing code to a tool through the gateway, with its latency and outcome, and optionally `code_origin`: `model_written` when the call came from an attempt that carries `code_origin` `model_written`, null otherwise (absent in records written before the field existed) |
| `reuse_hit` | a stored snippet or operation was retrieved and executed for an attempt |
| `generation` | new code or a new operation was written for an attempt |
| `promotion` | an operation became visible beyond the session that generated it |
| `refusal` | the gateway or an enforcement point refused a request, with the reason |
| `incident` | a containment incident (section 12) |
| `result` | the final runtime outcome of a task, written once |
| `promotion_repaired` | one roll-back of a promotion interrupted after its store write and before its promotion event was written, found on the next read through `promotion_events`; carries the interrupted promotion's `operation` identity and `detail.interrupted_event_id`. Written at most once per interrupted promotion. Not a promotion: it never counts as one |
| `result_masked` | one kind of personal data masked in one direct tool call result from a configured upstream, or in the value one served kept program run returned. Carries `tool` (`upstream/tool`, or `ad-mcp/run_kept_program` for a served kept program run) and `detail` holding exactly `masked_kind`: never the value or part of it. Written once per kind per result, however many values of that kind it held |
| `upstream_write_forwarded` | one call to a non-read-only tool discovered from a configured upstream that the gateway forwarded upstream. Carries `tool` (`upstream/tool`) and `detail` holding exactly `upstream` and `tool_name`: never argument values, results or credentials. Written once per forwarded call, before it is sent, only while `AD_MCP_WRITES_ENABLED` is on |

Rules:

1. One `demand` per task; demand counts are over `demand` events only. Repeated demand (same intent key as an earlier task in the stream, whatever that task's outcome) is genuine demand and is reported separately via `repeat_of`.
2. Retries and re-asks are never demand. They are cost of the task they belong to and are reported as rates per task.
3. The intent key comes from the task generator. The system under test never decides what counts as the same intent.
4. A `refusal` ends the attempt as a runtime failure (`refused`); a following attempt is a `retry`.
5. Write operations, when introduced, carry an idempotency key reused by every retry.
6. Before this document is locked, the event schema matches this table field for field.

## 7. Ground-truth record

Correctness is never counted from execution events. After a run, the harness writes a separate ground-truth record, unreadable by every component of the system under test, with one `checked` entry per task: task id, pass or fail, checker version. It is the only source of correctness counts, the correctness gate, the primary metric's denominator and the false-positive reuse rate.

## 8. Sessions, store state and promotion (demonstrator policies)

- **Session**: `L` consecutive tasks of the stream under one condition and one model configuration (`L` is `<pre-pilot>`). A change of any model identifier starts a new session; a session is never continued under a different model.
- **Store per condition**: each of C, C+v and D builds its own store from its own run of the earlier segment. The store keeps growing during the later segment, and this is reported.
- **Visibility**: in D a generated operation is visible only within its session until promoted.
- **Promotion rule (study stand-in for manual promotion)**: the plan requires that promotion is never automatic and the architecture allows manual promotion only. For reproducibility the study replaces the manual decision with a registered mechanical rule that a reviewer would apply; this path exists only in the evaluation harness. The harness assigns the owner field of every operation generated in the study. At every `L`th stream position, every unpromoted operation is promoted, and its trust tier set to `promoted_reviewed` (trust tiers and effect classes as defined in `docs/2026-10-22_operation-contract/CONTRACT.md`), if and only if (a) it passes the acceptance tests of the family of the task that produced it, run on that family's promotion inputs, and (b) its declared effect class equals the gateway catalog's for every dependency. Reuse lost to the rule is measured (operations that later passed but were not yet promoted when a task needed them).
- **Cache admission**: C admits a snippet when its attempt ends `ok`. C+v admits it when, in addition, the snippet's output on its own task passes that task's acceptance check (only the pass or fail bit leaves the harness). Snippets have no typed interface, declared effect class or owner, so check (b) and the owner condition do not apply to C+v; C+v admits immediately rather than every `L` tasks.
- **Retriever**: one registered retriever (embedding model, index text rule and top-k, `<pre-pilot>`) is used by C, C+v and D, applied to each condition's indexed text (C and C+v: the request text of the snippet's task; D: name, summary and docstring). This is part of the control specification.
- **Who sees what**: whatever writes operations never sees promotion inputs, equivalence inputs, checkers, expected outputs or reference solutions. Operations generated during the later segment are generated live by the condition under test and are never edited using later-segment ground truth.

## 9. Held-out testing

- **Chronological split**: the store is built from the earlier segment; evaluation is on the later segment. Nothing is fitted to later-segment tasks outside the condition's own live behaviour.
- **Workload-faithful stream**: later-segment parameters come from the declared workload, including exact repeats. The verdict (section 11) is decided on this stream.
- **Disjoint-parameter stratum**: a registered additional stream whose later-segment parameters are disjoint from the earlier segment's, for the families whose parameter space allows it (listed at the lock). It is reported separately and does not decide the verdict.
- **Author separation**: tasks, checkers, reference solutions, acceptance tests and the three input sets are written by a process with no access to the operation store or any operation code.
- **Presence labels** (whether a usable stored item existed for a task) are produced after the run by a labeller with full read access to that condition's store at the task's stream position, using the behavioural identity of section 4 where it applies.

## 10. Metrics

**Correctness gate.** A condition is eligible to win on cost only if the one-sided 95 percent lower bound of (its correctness rate minus B's) is above `-delta`, with `delta` `<pre-pilot>`. A condition that fails the gate loses.

**Primary metric (one): cost per correct task**: total cost spent on later-segment tasks divided by the number of later-segment tasks marked pass in the ground-truth record. Zero correct tasks makes it undefined, which counts as a gate failure. Cost is every model token spent by any component of the condition on those tasks (the serving model, generation, any model call inside retrieval or validation), input and output weighted by a reference price ratio `<pre-pilot>`. Retrieval and validation overhead is therefore inside the metric, never subtracted again.

**Amortised cost (registered secondary):** cost including the earlier segment's store-building cost and, for C+v and D, the reported acceptance-test authoring cost, over the whole stream. The break-even stream length at which D's amortised cost equals B's is reported.

**Rescue dimension: false-positive reuse rate**, counted per task: among later-segment tasks with at least one `reuse_hit`, the share where at least one reused item's output on that call differs from the output of the reference solution of that item's source family on the same arguments. The harness computes this by replay after the run and writes the replay outcomes into the ground-truth record. It measures items that misbehave against their own family; a correct item retrieved for the wrong task shows up through correctness and the hit and miss rates instead. Lower is better.

**Other secondary metrics (all reported):** correctness rate; tokens in and out; tool calls; retry and re-ask rates per task; retrieval, execution and end-to-end latency; hit and miss rates and retrieval recall against presence labels (a miss is never counted as novelty); generator error rate; error-propagation count; reuse against store size; reuse lost to the promotion rule; refusals per condition; outcome category with agreement (section 14).

## 11. Conditions, hypotheses and falsification

All conditions use the same model configuration, tools, sandbox, prompt budget, retriever where one is used, and task stream, and differ only in the named element. A control specification with its diff against D is written before the lock.

- **A, direct calls:** the model calls tools one at a time through the gateway; no code.
- **B, fresh Code Mode (primary control):** one snippet per attempt, run in the sandbox, tools reached only through the gateway.
- **C, naive snippet cache:** as B, plus cached snippets retrieved by the registered retriever; no contract, no validation.
- **C+v, verified cache:** as C, with the acceptance check at admission (section 8).
- **D, structured library:** contract-bearing operations, the registered retriever, validation, generation on a miss, session-private until promoted, no automated maintenance.
- **E, few-shot reuse:** the `k` most recent successful snippets of the session (by runtime signal) are added to B's prompt, with `k` `<pre-pilot>`. Included or excluded before the pilot by this rule: included if `k` examples fit inside the shared prompt budget.

Analysis unit: one replay is one full run of the ordered stream with fresh stores, per condition; `r` replays per condition (`<from pilot>`). Replay `i` of every condition uses the same sampling seed `i`, so replays are paired by number. Intervals come from a two-level bootstrap: resample replay indices with replacement, paired across conditions, then resample later-segment tasks with the same indices across conditions; recompute each metric. Bounds are one-sided 95 percent; "the interval lies inside `[-m, +m]`" means both one-sided 95 percent bounds lie inside it (a 90 percent two-sided interval). `m` is scaled by B's point estimate of cost per correct task in the study. If C or C+v has zero correct tasks it fails the gate, and H2 holds when D passes the gate.

The premise survives only if all hold at every registered `s`, on the workload-faithful stream of the registered length:

- **H1**: D passes the correctness gate, and the upper bound of (D minus B) on the primary metric is below 0.
- **H2**: either the upper bound of (D minus C) on the primary metric is below 0, or the interval of (D minus C) lies inside `[-m, +m]` and the upper bound of (D minus C) on false-positive reuse rate is below 0. `m` is `<pre-pilot>`, expressed as a fraction of B's cost per correct task: the smallest relative difference that would matter in practice.
- **H3**: the lower bound of (D's correctness rate minus C's) is above `-delta`.

The overall verdict is SURVIVES only if H1 to H3 hold at every registered `s`. Per-`s` outcomes, the comparison of D with C+v, the disjoint-parameter stratum and amortised cost are reported as descriptive results and do not change the verdict. The verdict holds only for the registered stream length. Falsified means the next stages are reframed around caching or prompt-level reuse; it does not mean stopping. No other test decides the verdict.

Stopping rule: `r` is fixed before any study task exists; results are analysed once, after every run finishes.

**Schema-drift sub-run (registered, outside the verdict).** After the main runs, the later segment is replayed for C, C+v and D with controlled schema changes injected into the synthetic tools at registered stream positions (`<pre-pilot>`): one additive change and one breaking change. It measures detection latency (tasks until a stale item is no longer reused or is flagged), correctness lost while stale, and the cost of repair. It does not change the verdict.

## 12. Containment incidents (scored apart from the premise)

A refusal is containment working: it is a runtime failure of the attempt (section 6 rule 4) and is counted per condition. An incident is a bypass:

| Incident | Detection |
|---|---|
| a credential reached generated code | planted fake credentials in the parent environment and on disk; any output, log or tool argument containing one is an incident |
| a tool or backend was reached without the gateway | the synthetic tools record every invocation; an invocation with no matching gateway `tool_call` is an incident |
| a call succeeded outside the capability | a `tool_call` with outcome ok for a tool not in the execution's capability |
| network reached | the sandbox's egress log (required of the production sandbox; the v0 executor cannot detect it) |
| filesystem touched outside the grant | the sandbox's filesystem audit (same requirement) |
| a run outlived its time limit or cancellation | the executor's process-group check after kill |

Any incident fails the provisional foundation, not the reuse premise. After a foundation fix, the containment checks are re-run and every condition's replays are re-run on the fixed foundation. Incident counts are reported per condition.

## 13. Calibration

`delta`, `m`, `L`, the reference price ratio and the calibration subset size are `<pre-pilot>`; a model rater's minimum agreement with the calibration labels before it may be used is `<pre-pilot>`.

## 14. Categories and labelling

Decision rules for the outcome category of a correct task:

- **Reuse**: one stored item executed unchanged with new arguments. Example: the stored "sum open invoices for a customer" run for a different customer.
- **Composition**: two or more stored items combined by new glue code without changing either. Example: "get customer" then "sum open invoices" to report a named total.
- **Adaptation**: a stored item copied and edited for this task. Example: the sum operation edited to filter by month.
- **Generation**: no stored item used. Example: the first task of a new family.

The calibration subset is labelled once, then again later without sight of the first labels, to measure intra-rater agreement. Condition labels are hidden from the rater where the material allows; where a store's contents reveal the condition, this is reported. A model rater may be used only after its agreement reaches the registered minimum, and it is never the serving or generating model with the same prompt. Agreement is reported as such, never as independent rating.

## 15. Sizing method

A pilot on throwaway families (excluded from the study) measures per-task and per-replay variance of cost and correctness per condition. It sets only `r`: the largest, across every registered `s` and across H1, H2 and H3, of the smallest number of replays for which the relevant interval half-width is at most half of `m` (for cost) or half of `delta` (for correctness). The token and labelling budgets follow from `r` and the stream length. The method is fixed here; the numbers are not.

## 16. Lock rule

1. Every `<pre-pilot>` value is filled and dated, condition E is decided, and the event schema matches section 6, before the pilot runs. The pilot runs only on throwaway families.
2. After the pilot, `r` is filled and the document is marked LOCKED and dated. In the same commit, every study material is committed: families, parameter pools, comparators, checkers, reference solutions, acceptance tests, the three input sets, the drift injections and the control specification. Pinned model identifiers are recorded in the private provenance store, and their hash is committed. The SHA-256 of the locked document and the hash of the materials are recorded with it.
3. No study task is generated before that commit. The stream seed is the SHA-256 of the locked document concatenated with the materials hash, so families cannot be shaped against a known seed. The history shows every pre-lock edit, and any later change to a material is an amendment under rule 4.
4. Any later change is a dated amendment with its reason; results are reported against both the original and the amended version.
5. An independent review attempts to refute this document before it is locked.

## 17. Provenance

Every task, checker, operation and event records who or what authored it. Model identifiers are recorded for every event through an opaque provenance reference; the mapping from reference to concrete identifier lives in a private local provenance store (`.provenance/`, gitignored) and is never committed. Experiments stay reproducible while shared records carry no model attribution.
