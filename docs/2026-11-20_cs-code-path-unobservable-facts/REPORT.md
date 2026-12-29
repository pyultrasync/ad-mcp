# Development write tasks with required facts the code path cannot observe

## Produced against

- Commit: `3fa1db3`.
- Task file: `src/ad_mcp/fixtures/customer_service_tasks/development.json` (git blob
  `ae722f83fdea7d438f3e27bb047773965ba020f0`), `format_version` 1, `half` development.
- Checked set: the 5 tasks with `kind` `write`, `cs-dev-20` to `cs-dev-24`.
- `3fa1db3` stays the pinned commit even if main has advanced: the blob hash is the
  staleness guard, and the code-path functions cited below are not changed by the open
  PR #204 (it edits only the direct arm in `_run_task`, the stand-in and tests).

## Code-path limit

From `src/ad_mcp/cs_compare.py`:

- `_code_direct_write` gives the model one direct call and then stops
  (`status = "wrote"` followed by `break`).
- `_run_code_task` passes `direct.results` to `model.answer`, so the result of the write
  itself is observable but no read after the write is.
- The code path still delivers the consent turn through `_consent_after(task)`
  (`consent_at = _consent_after(task)` inside `_code_direct_write`).

## Method

Provenance is explicit. `derivation.step` is the 1-based index into `reference_sequence`
(`docs/2026-11-17_cs-task-format/FORMAT.md`).

- write_step = 1 + the index of the first reference step whose `tool` equals
  `consented_write.tool` exactly. This is 1 + the value `cs_compare._consent_after`
  returns: it returns the 0-based index, that is, the number of results before the write.
- A fact is UNOBSERVABLE when `derivation.step > write_step`; otherwise it is OBSERVABLE.
- No model call and no backend run.

## Findings

1 entry:

- `cs-dev-24` `settled_ticket_status` (`pending_customer`): step 3 `get_ticket`, after
  the step 2 `update_ticket_status` write.

## Examined, all observable

- `cs-dev-20`: write_step 4. `ticket_status_before` comes from step 2 and
  `write_outcome` from step 4, the write's own result, so it has no unobservable fact.
- `cs-dev-21`: write_step 2.
- `cs-dev-22`: write_step 2.
- `cs-dev-23`: write_step 3.

## Machine-readable entries

<!-- code-path-unobservable-facts:entries -->
```json
[
{"task": "cs-dev-20", "write_step": 4, "status": "all_observable", "unobservable_facts": []},
{"task": "cs-dev-21", "write_step": 2, "status": "all_observable", "unobservable_facts": []},
{"task": "cs-dev-22", "write_step": 2, "status": "all_observable", "unobservable_facts": []},
{"task": "cs-dev-23", "write_step": 3, "status": "all_observable", "unobservable_facts": []},
{"task": "cs-dev-24", "write_step": 2, "status": "has_unobservable", "unobservable_facts": ["settled_ticket_status"]}
]
```

## Out of scope

No task, fixture, code-path behaviour or setting is changed. Making the facts observable
belongs to cs-code-consent-turn-and-post-write-reads.

## After the code-path hand-back change

The census above stays the record of facts derived after the write step at `3fa1db3`. The code path now continues as direct calls after the code: the consent turn follows the model's first hand-back, and reads are allowed after the write (`_code_direct_write`). `cs-dev-24` `settled_ticket_status` is therefore observable in the code path, as `tests/test_cs_code_consent_hand_back.py::test_cs_dev_24_post_write_fact_observable` shows; `cs-dev-20` is driven end to end by `test_cs_dev_20_prompt_only_fake_passes_code_path`. The list below names every fact still unobservable in the code path, each with its reason; it is empty. `tests/test_cs_code_consent_hand_back.py::test_census_every_listed_task_covered` fails if a `has_unobservable` task is neither observed by a test nor listed here.

<!-- code-path-unobservable-facts:still-unobservable -->
```json
[]
```
