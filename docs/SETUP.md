# Setting up ad-mcp on a fresh machine

Held true by `tests/test_setup_doc.py`: the gate below is the one CI runs, and every
setting in `.env.example`, active or commented out, is listed here.

## Requirements

Python 3.11 and `uv`. Nothing else: tests are hermetic (no network, no device, no model
download). Some tests start the repository's own synthetic MCP server (`ad-mcp serve-stdio`)
as a local child process and stop it before they end; no other MCP server is started.

## Steps

1. Clone the repository and enter it.
2. Copy `.env.example` to `.env` (gitignored, owner-readable only: `chmod 600 .env`).
3. Fill in the settings below.
4. Run the gate.

Every command in this guide that writes an execution record or an operation store writes
it under one folder outside the repository, `$HOME/ad-mcp-records`. A record or store
inside the working tree could be committed by mistake. A folder outside the repository
also means the commands below run unchanged where a record or store path that resolves
inside the repository is refused. The one exception is "Finishing the trial", whose record stays in
the trial folder, also outside the repository.

## The gate

```
uv sync --frozen
uv run ruff check . --no-cache
uv run pytest -q
```

The last command runs the tests in parallel by default, on up to 8 worker processes
(`addopts` in `pyproject.toml`). To run serially, for example under a debugger, add `-n 0`.

## Settings

- `AD_MCP_RECORD_PATH`: path to the append-only execution record (JSON lines). Required
  by `ad-mcp run-example` when `--record` is not given on the command line; with neither
  set, the command prints one line to stderr and exits 2.
  `ad-mcp serve-stdio` takes its record from `--record`, then `AD_MCP_RECORD_PATH`, then
  the default `$HOME/ad-mcp-records/serve-stdio/record.jsonl`, whose folder is created on
  the first write; whichever it takes is refused when it resolves inside the repository.
- `AD_MCP_PROVENANCE_DIR`: folder for the private mapping from an opaque provenance
  reference to a concrete author or model identity. Gitignored, never committed, and not
  yet read by any command in this milestone.

The template carries four opt-in switches as commented-out lines (`# KEY=`), so a copied
`.env` leaves each one off. Each is on only when set to exactly `1`; any other value, or
the variable being unset, is off (`src/ad_mcp/settings.py`).

- `AD_MCP_CONTAINER_EXECUTOR`: commented out, default off. Selects the Docker container
  executor (`src/ad_mcp/container_executor.py`) instead of the process executor. Cannot
  be on together with `AD_MCP_MONTY_EXECUTOR`: with both on, the runner refuses the task
  with error type `executor_conflict`.
- `AD_MCP_MONTY_EXECUTOR`: commented out, default off. Selects the Monty sandbox executor
  (`src/ad_mcp/monty_executor.py`), which uses `pydantic-monty`, a required dependency
  that `uv sync --frozen` installs.
- `AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED`: commented out, default off. Lets the Monty
  executor alone run operations whose `trust_tier` is `generated_unreviewed`
  (model-written code); it has no effect on any other executor.
- `AD_MCP_A2A_FACE`: commented out, default off. Lets `ad-mcp serve-a2a` start the local
  A2A JSON-RPC face (`src/ad_mcp/a2a_face.py`) on `127.0.0.1` only; while off, the command
  exits 2 without listening. It prints one JSON line with the URL and a credential minted
  at start, and answers every A2A method with a typed JSON-RPC error. It runs nothing.

The template also carries three commented-out path settings, off while unset or blank:

- `AD_MCP_TOOL_LISTING_RECORD_PATH`: commented out, default off. Names a JSON file outside
  the repository where `ad-mcp pin-entries` and `ad-mcp run-operation` keep an
  owner-readable history of every tool the external server lists: name, input schema,
  output schema (`null` when not published), the sha256 of its description, the server it
  came from (its endpoint without userinfo or query), first and last seen, and one change
  entry each time the input schema, output schema or description changes. It holds no call
  input or output and never changes what is admitted, refused or pinned, or a command's
  output or exit status. A location inside the repository, or one that cannot be read or
  written, costs one stderr line (`ad-mcp: tool_listing_record_failed: REASON`) and
  nothing else.
- `AD_MCP_TOOL_PIN_PATH`: commented out, default off. Names a JSON file outside the
  repository holding, per upstream, a fingerprint of each
  configured, listed tool: the sha256 of its input schema, output schema, annotations and
  description. An entry written before descriptions were pinned has no description and
  counts as `description_changed` until `ad-mcp repin-tools` rewrites it.
  The first `ad-mcp run-operation` listing with no pins for the `external` upstream writes
  them (`run-operation` never pins any other named upstream); each
  later listing prints one stderr line per changed tool and reason
  (`ad-mcp: run-operation: tool_pin_changed: TOOL: REASON`, REASON one of `tool_added`,
  `tool_removed`, `input_schema_changed`, `output_schema_changed`, `annotations_changed`,
  `description_changed`)
  and leaves the pins as they are; `ad-mcp repin-tools` overwrites them (see
  "6. Accept a tool change: re-pin"). A location inside the repository (after resolving
  symlinks and relative paths), or a file that cannot be read, parsed or written, prints
  `ad-mcp: run-operation: tool_pin_refused: REASON` and writes nothing. Report only: it
  never changes what is admitted, refused or run, or the command's exit status.
  With pins readable, each later listing also prints one stderr line per configured, listed
  tool the discovered-tool admission decision (`src/ad_mcp/discovered_admission.py`) would
  refuse (`ad-mcp: run-operation: discovered_tool_refused: TOOL: REASON`, REASON one of
  `discovered_not_read_only`, `discovered_pin_mismatch`, `discovered_description_changed`,
  `discovered_schema_unusable`); this
  too is report only. Each external tool the operation's `dependencies` name that is also
  configured and listed gets one more stderr line when
  `discovered_admission.admit_operation_tool` refuses it
  (`ad-mcp: run-operation: operation_tool_refused: TOOL: REASON`, REASON one of
  `discovered_write_tool`, `discovered_read_only_by_annotation_only`, `discovered_not_pinned`,
  `discovered_pin_mismatch`, `discovered_description_changed`,
  `discovered_listing_hash_mismatch`, or `tool_undeclared` under `--account-binding`);
  whatever `AD_MCP_WRITES_ENABLED` says, it is report only.

- `AD_MCP_CAPTURE_FILE`: commented out, default off. Names a file outside the repository
  where every upstream tool call (Streamable HTTP or stdio, from `serve-stdio` and
  `run-operation`) appends one JSON line: `tool`, `arguments`, `outcome` (`ok` or `error`)
  and `result` (`content`, `structuredContent`, `isError`) or `error` (the failure kind).
  It holds real data, unredacted, owner-only (0600). A location that resolves inside the
  repository (after symlinks, `..` and relative paths) fails the session open with
  `CaptureRefused` (`AD_MCP_CAPTURE_FILE: inside_repository`) and writes nothing. A failed
  write prints `ad-mcp: upstream_capture_failed: REASON: CLASS` and never changes the call.

The template also carries one commented-out size setting:

- `AD_MCP_RETURN_SIZE_LIMIT_BYTES`: commented out. A whole number of bytes above 0 caps the
  value that `ad-mcp run-example`, `ad-mcp run-operation` and every submitted run
  (`ad-mcp run-submitted-code`, runs submitted through `ad-mcp serve-a2a`, and the code and chain
  runs of `ad-mcp cs-compare` and `ad-mcp cs-context-ledger`) return, measured as its compact,
  key-sorted JSON form in UTF-8. Each of them is bounded by
  `cli.DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES` (65536) while the setting is unset, blank or
  not a whole number above 0, and by the setting's value otherwise; `ad-mcp demo` is not
  bounded. A larger value is withheld
  whole from the caller and from the record; the runner records a `refusal` with error type
  `return_size_limit` whose detail carries `limit_bytes` and `size_bytes`; the run fails, and a
  submitted run is reported refused.

The template also carries one commented-out write switch, on only when set to exactly `1`:

- `AD_MCP_WRITES_ENABLED`: commented out, default off. While off, the gateway refuses every
  tool call whose catalog effect class is not `read_only`, from every command and entry
  point and whatever the operation's capability allows, with a `refusal` event of error
  type `writes_disabled`. While on, the switch alone does not let such a call through: each
  call to a tool whose catalog effect class is not `read_only` also needs a single-use
  consent grant that matches its tool and its arguments apart from `idempotency_key`, and
  only whoever starts the run can issue one, through `Gateway.issue_consent_grant` on the
  gateway object it holds. The one command that issues one is `ad-mcp cs-compare`: its
  direct arm and its code arm each issue exactly the grant a write task's `consented_write`
  names, once, at the scripted user's consent point, never from model output. The code
  arm's write is a direct call made outside the written code, whose own capability offers
  only read tools. No other command, serving entry,
  setting, tool argument or operation code can issue one, so a call without a matching live
  grant is refused with a `refusal` event of error type `consent_grant_missing`,
  `consent_grant_mismatch`, `consent_grant_spent` or `consent_grant_expired`.
  A tool discovered from a configured upstream that is not read-only is the one exception:
  while the switch is off it is refused `discovered_not_read_only`; while on it is admitted
  with no consent grant, consent being the client's own approval prompt, which nothing
  verifies, and each forwarded call records one `upstream_write_forwarded` event naming only
  the upstream and the tool.

The template also carries one commented-out data-flow switch, on only when set to exactly `1`:

- `AD_MCP_DATA_FLOW_CHECK`: commented out, default off. While on, a run under the account
  binding on the Monty executor admits a result holding other accounts' rows to the
  operation code only from a tool whose response attribution classes every row field other
  than its owner (`account_field`) as `distinctive` or `shared`, when every row is flat and
  names an owner, and every other account's distinctive value is empty or a string of at
  least 8 characters. Anything else is withheld whole with `response_withheld`, and the
  refusal event carries the `DataFlowRefusal` kind. The same run checks all seven exits
  described in the section below. On any other executor the run is attempted, a result
  holding other accounts' rows is withheld with `response_foreign_account` exactly as when
  the switch is off, and the tool-name, tool-argument and return-value checks run on every
  tool call. A refused exit has error type `data_flow_exit_foreign_value`, and its detail
  names only the exit and the field class, never the value. Without a binding it is inert.
  With it off, runs are unchanged.

Retired names. `AD_MCP_MONTY_DATA_FLOW_CHECK` and `AD_MCP_DATA_FLOW_EXIT_CHECK` are retired
and have no alias. Either one set to a non-blank value makes every `ad-mcp` command exit 2
with one stderr line naming `AD_MCP_DATA_FLOW_CHECK`, before doing anything else; a blank
value is treated as unset. A run started without `cli.main`, for example from Python through
`cli.run_submitted_operation` or `runner.run_task`, skips that check: if a retired name is set when
the gateway reads settings for a tool call, the call is refused with `retired_setting`
(`SettingsRefusal` in `src/ad_mcp/gateway.py`) and never forwarded, one `refusal` event naming
the setting is recorded per execution, and the run ends with that reason.

## Record retention

The template carries one retention setting as a live key with no value
(`AD_MCP_RECORD_RETENTION_DAYS=`), so a copied `.env` leaves it unset:

- `AD_MCP_RECORD_RETENTION_DAYS`: unset by default. A whole number of days above 0; unset,
  blank, `0`, a negative number or any other value means no retention period
  (`src/ad_mcp/settings.py`). It acts only when you ask for it with
  `ad-mcp erase-records --past-retention`; no other command reads it and nothing is erased
  automatically. That command takes no paths (named paths with it exit 2 with
  `ad-mcp: erase-records: paths_with_past_retention`) and, with the period unset, prints
  `ad-mcp: erase-records: retention_period_unset` to stderr, selects nothing and exits 2.
  Otherwise it selects every whole execution record file under `$HOME/ad-mcp-records` whose
  newest event is older than the period. Without `--confirm` it prints
  `{"confirmed": false, "retention_days": N, "would_erase": [...], "kept": [...]}` and changes
  nothing; only with `--confirm` does it erase the selected files, as whole files, printing
  `{"confirmed": true, "retention_days": N, "erased": [...], "kept": [...]}`.

What it never reaches: operation stores and any other file that is not an execution record (kept
as `not_an_execution_record`); files resolving outside the records folder (kept as
`record_outside_records_folder`, symlinks as `record_is_symlink`; folder symlinks are not
followed); records kept anywhere other than `$HOME/ad-mcp-records`, which it never looks at; and
single events, since it never rewrites a file or removes one event from it. A record within the
period is kept as `record_within_retention`, and one with an unreadable event time as
`record_time_unreadable`.

## The data-flow check is a lint, not a defence

The data-flow switch, `AD_MCP_DATA_FLOW_CHECK`, is off by default and on only when set to exactly `1` (`src/ad_mcp/settings.py`). It is a lint over operation code that is not trying to defeat it. It is not a defence and not a security boundary: code written to move another account's data out of a run can do so in ways this check passes by design.

The exits. With `AD_MCP_DATA_FLOW_CHECK` on, a run under the account binding checks these exits (`ExitKind` in `src/ad_mcp/data_flow_exit.py`):

- `tool_name`: the name of every tool the running code calls;
- `tool_argument`: every string in a tool call's arguments, dict keys included;
- `return_value`: every string in the value the run returns;
- `error_type`: on Monty, the error type name of a failed attempt, a refused tool call's reason included;
- `error_text`: on Monty, the error text of a failed attempt;
- `print_output`: on Monty, everything the code printed, captured only when the setting is on and an account binding is present, and then never passed to the host's stdout;
- `record_event`: on Monty, every string in an ok value about to be written to the record's result event.

Strings are checked wherever a value holds them: inside dicts (keys of any type, and values), lists, tuples, sets and frozensets, and in bytes or bytearray values decoded as strict UTF-8 (bytes that are not valid UTF-8 are not checked). The walk never raises: it does not re-enter a container it is already inside and stops 100 levels down. The tool name and arguments are checked before every other tool-call check.

What is refused. A string at an exit is refused when, after the single normalisation, it equals a whole watched value: a `distinctive` field value, at least 8 characters long after trimming, from another account's row the run has read. The length is measured after trimming both at admission and when the value is watched: a foreign `distinctive` value shorter than 8 characters after trimming is withheld whole at admission as `data_flow_short_distinctive_value`, and a whitespace-only value is treated as empty, neither withheld nor watched. At the four text exits (`error_type`, `error_text`, `print_output`, `record_event`) the substring rule applies instead: the text is refused when, casefolded, it holds a watched value anywhere; the print output is then withheld whole.

The printed-container form. At the four text exits a watched value is also found in the form Monty shows it inside a printed list, tuple, set or dict, or in text built from one, such as an error raised with `str()` of a dict. That form is the value trimmed, then escaped as Python's `repr` escapes it without the enclosing quotes (a line break as `\n`, a backslash doubled, the delimiting quote escaped), then casefolded (`container_form` in `src/ad_mcp/data_flow_exit.py`). It is a second form to look for, not a second normalisation. Every other encoding still passes.

The permitted sources. A watched value is not refused when one of these holds it: the run's own inputs, or a row of the bound account that the run has already read. Nothing else permits a value.

The single normalisation. Before comparison both sides are trimmed of surrounding whitespace and casefolded (`normalise`); the comparison is then exact. No other normalisation is applied.

What passes by design:

- shared fields: a field classed `shared` is never watched;
- parts of values: at `tool_name`, `tool_argument` and `return_value`, a substring, or a value embedded in other text (so a tool name embedding a watched value can still reach a gateway refusal event's `tool` field);
- transformed values: reversed, split, re-joined, base64 or otherwise encoded, escaped other than in the printed-container form (bytes holding the value as UTF-8 are decoded and checked);
- deeply nested values: a string nested more than 100 levels deep, inside more than 100 containers, is never reached by the walk (`MAX_WALK_DEPTH` in `src/ad_mcp/data_flow_exit.py`);
- counts and other derived numbers: only strings are watched.

What a refusal says. A refusal is a `refusal` event of error type `data_flow_exit_foreign_value`. Its detail names the exit and the field class and never the value; a refusal at a tool call records neither the tool name nor the arguments.

The tool-name refusal. With `AD_MCP_DATA_FLOW_CHECK` on, a tool call whose tool name is not a string is refused with error type `data_flow_exit_tool_name_not_string`, before every other check, with or without an account binding. The call is never forwarded. Its `refusal` event's detail names only the `tool_name` exit and the execution id; it carries neither the tool name nor the arguments.

When there is anything to watch. Without a binding the exit check is inert, with one exception: the `data_flow_exit_tool_name_not_string` refusal above fires with or without a binding. Another account's rows reach the run, and so the watched values, only when `AD_MCP_DATA_FLOW_CHECK` admits them on the Monty executor from a tool whose response attribution classes every row field. In this milestone the only catalog tools in `RESPONSE_ATTRIBUTIONS` (`src/ad_mcp/account_scope.py`) that declare field classes are the invented multi-account `customer_service/list_callback_queue` and `customer_service/list_dispatch_batch`; every other catalog tool's foreign response is withheld, so with the shipped catalog the exit check watches values only from those two tools' rows.

## Executors and trust

- The default process executor (`src/ad_mcp/executor.py`) is for trusted,
  developer-written code only. It is unsuitable for hostile or model-written code: it
  does not confine network or filesystem access, and on macOS it sets no memory limit.
- The opt-in container executor runs on Docker, the container backstop that
  `docs/2026-10-22_stage-0-experiment-definition/EXPERIMENT.md` (Q8) names as
  provisional. It refuses model-written operations whatever the settings.
- The runner (`src/ad_mcp/runner.py`) refuses an operation whose `trust_tier` is
  `generated_unreviewed` (error type `model_written_code`) unless the Monty executor is
  selected and `AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED` is on, or the run is started by
  `ad-mcp run-attended-code` (a code file, `--need` or `--kept`) or the served `run_kept_program`
  tool.
- That trust check lives in the runner only. The experiment harnesses `poc/harness.py`
  and `poc/scale_harness.py` call `monty_executor.run` directly, so the runner's trust
  check does not apply to the code they run.
- Every tool, fixture, customer and invoice here is synthetic. A run of model-written code started
  by any entry other than `ad-mcp run-attended-code` or the served `run_kept_program` tool (a
  reviewed kept program only) whose gateway is joined to a configured
  upstream, or whose tool backend is an upstream session, is refused
  (`model_code_upstream_joined`) before the sandbox starts, whatever the settings, in the runner
  and in both harness paths; a caller-supplied tool backend is assumed invented and is not
  checked.
- `ad-mcp run-attended-code` and the served `run_kept_program` tool, which runs a reviewed kept
  program only, are the only paths that may run model-written code against a configured server;
  any command-line start is allowed, since the bound across runs below is on main. Each runs the
  code once on Monty, and every call first passes
  `upstream_code_run_gate.decide_call`, which checks: the server is declared
  `code_runs_allowed: true`; the tool is in the list derived from the code; the operator's config
  declares the tool read-only; the tool matches its recorded pin; writes are judged off whatever
  `AD_MCP_WRITES_ENABLED` says; and the run makes at most 50 calls. Across runs, the gateway
  counts each call it forwards against that server's `code_call_bound` (500 when its config names
  none) and refuses every further call `code_call_bound_reached` once the count reaches it; only
  `ad-mcp reset-code-call-count NAME` (or `--all`) resets the count (see "Connecting a custom MCP
  server"). The run's record keeps no argument or result value. Writes, deletes and publishing
  stay refused on every path. Not checked in code: that the containment gate is recorded, that
  a tool declared read-only does not write, which
  server stands behind a config name, and any operating-system bound on the sandbox worker.
- `ad-mcp run-code-arm` and `ad-mcp run-two-arm-trial` start each program they ask a model for
  through the `ad-mcp run-attended-code` path (`cli._attended_need_run`), under every check
  above; they are command-line commands only and no served face lists them.
- Kept programs: every model-written program that finishes without error in an
  `ad-mcp run-attended-code` run is kept once at the `generated_unreviewed` tier, with its code
  hash and the upstream tools it called, under `$HOME/ad-mcp-kept`, apart from every operator
  operation store and outside `$HOME/ad-mcp-records`. A kept entry keeps no argument or result
  value, though its code may hold literal values the model wrote. `--need NEED PATH`, in place of
  PATH, states what a program is for; exactly one may be given together with `--arg`. The first run
  that keeps a program stores its need text exactly as given, input values written in it included. A
  program already kept is left unchanged, and a run with one need then prints one `need_not_stored`
  line on stderr. `ad-mcp list-kept-programs`
  prints one JSON line per kept program and reads only. `ad-mcp show-kept-program NAME VERSION`
  shows one for review: its code, each tool it calls with the pin stored when it was kept and the
  current one, and its run count. It runs nothing and changes no store, pin or record file; it
  lists the tools of the upstreams the program names, and an upstream it cannot list reads
  `not_checked`. A pin there is a hash of the tool's input schema only. The run count is the
  number of `attempt` events with the program's code hash in the record files under
  `$HOME/ad-mcp-records` and in each file named with a repeatable `--record PATH`; runs recorded
  elsewhere or already erased are not counted. `ad-mcp write-kept-program-page NAME VERSION
  --out PATH` writes the need, the code, each tool's stored and current fingerprint, the approval
  state and the code hash as one static HTML file for review; it reads no record file, approves
  nothing, and refuses a PATH that exists or is inside the repository.
  `ad-mcp write-kept-program-summary --record PATH --out PATH` writes one JSON file, readable and
  writable only by its owner, for a dashboard: each kept program's name, version, last six hash
  characters, stated need, trust tier, recorded tools, review state, attempts by outcome and number
  of distinct callers, plus the record's refusals by typed reason. It opens no upstream and changes
  nothing it reads; an existing PATH is replaced, and a PATH in the kept store, the trusted key
  folder or `$HOME/ad-mcp-records`, or the record itself, is refused. Attempts are matched by code
  hash, not by version. Every command-line start has the one caller `local`. A refusal names a
  program only when its own event identifies one; a reason not known to this command is counted as
  `unrecognised_reason`. Only the one record named is counted, and the counts are `null`, not 0,
  when no event could be read from it. The need is written as stored, input values written in it
  included, and a kept name holds the program's full code hash.
  The file's top-level `format_number`, now 1, is separate from a kept program file's. Its fields
  are fixed by `src/ad_mcp/schemas/kept_program_summary.schema.json`, and
  `examples/kept_program_summary.json` is an example with invented data.
  `ad-mcp list-duplicate-kept-programs` prints groups
  of two or more kept programs with the same stated need, compared after letter case and
  whitespace are normalised, and the same set of recorded called tools. Each group shows the need,
  the tools and each program's NAME and VERSION. It only suggests and changes nothing; a program
  with no stated need or no recorded tool call is left out and counted. Needs worded differently
  are not matched. It exits 0 when there is no group and 1 when a kept file could not be read. No
  command retires a program: each one is the file `NAME@VERSION.json` under `$HOME/ad-mcp-kept`,
  and every readable one there is covered. Each new file holds `format_number`, now 1; a file
  without it is read as format 1. A file with any other value is refused `unknown_format_number`
  by every command that opens it by name, listed as a bad file, and left out of a search.
  `ad-mcp run-attended-code --kept NAME
  VERSION --record PATH` reruns one by name with no model call and no approval, under every check
  above. `ad-mcp promote-kept-program NAME VERSION --approval PATH --record PATH` raises one to
  `promoted_reviewed` with an operator-signed approval naming its exact code hash; it stays marked
  model-written and every check above still applies. With an external-server config naming a server
  declared `code_runs_allowed: true`, `ad-mcp serve-stdio` and `ad-mcp serve-http` also list `run_kept_program`, which
  takes a name, a version and optional inputs (`inputs`, an object of JSON values by input name,
  passed to the program as `--arg` is), runs a reviewed kept program only
  (`kept_programs.run_reviewed`) and refuses an unreviewed one before any server is opened. After
  the review check and before any server is opened, an input name the program does not read is
  refused `kept_input_unknown`, and any input is refused `kept_inputs_undetermined` when the names
  it reads cannot be determined; the record keeps no input name or value from the call. A name
  left out is not checked. `ad-mcp serve-stdio`, with or without a config, and `ad-mcp serve-http`
  list `search_kept_programs` and `describe_kept_program`, which read the
  kept store, return no code and run no program. A description also gives `input_names`, the
  input names the program's code reads, found without running it: a list, empty when it reads
  none, or null with `input_names_determined` false when the code does not settle them (for
  example a name computed at run time), and then no name is given. A search lists first the matches
  `run_kept_program` would start now (`runnable` true); every other match
  follows with `not_runnable_code` and `not_runnable_reason`. Inside each group the match sharing
  the most distinct words with the query comes first, then name order; each match gives that number
  as `shared_word_count`. The
  verdict uses the run path's own approval, pin, read-only and call-total checks. It is made at
  search time, so a later run, or a call inside it, can still be refused. The synthetic-tool
  server has no configured upstream, so it marks no match runnable. No served tool runs new
  model-written code.
- Trusted operator key: the signed approval of a kept program is checked at promotion and again
  before every run of a reviewed program, served or rerun with `--kept`
  (`src/ad_mcp/kept_approval.py`), against one Ed25519 public key: the 32 raw bytes at
  `ad-mcp-operator/approval.pub` under the account's home folder as the password database gives
  it. No argument, setting or `HOME` value moves it. `ad-mcp create-operator-key` puts only the
  public key there and keeps the private key elsewhere (see "Approving a kept program"). The signed approval is kept with the program. The refusal reasons are
  `approval_missing`, `code_hash_mismatch`, `signature_invalid`, `trusted_key_unreadable`,
  `trusted_key_in_store` (the key file resolves inside the kept store) and `trusted_key_invalid`.
  A program marked reviewed before this check existed holds no approval, is refused and must be
  promoted again. At most one agent key may also be trusted, at
  `ad-mcp-operator/non-production-agent.pub` under the same home folder. It is absent by default,
  so no agent is trusted, and an approval signed with any other key is refused. An agent approval
  counts only when every tool the code names is declared `read_only: true` in the operator's
  config, checked at promotion and before every run. A fault of the operator key still refuses
  every approval. The further refusal reasons are `agent_key_unusable`,
  `agent_key_same_as_operator`, `agent_approval_tools_undetermined` and
  `agent_approval_tool_not_read_only`. The promotion event's `approver_kind` is `operator` or
  `agent`, taken from the key that verified (see "Approving a read-only program with an agent
  key"). Not checked in code: who holds the private key, and who can write the key
  file. `ad-mcp promote-operation` is separate and still takes `--public-key`.

## Approving a kept program

Run these in order at an interactive terminal; `ad-mcp list-kept-programs` prints the NAME and
VERSION to use.

1. Create the operator key pair, once. It asks for a passphrase twice, without echo.

   ```
   uv run ad-mcp create-operator-key
   ```

2. View the kept program: its code, pins and run count.

   ```
   uv run ad-mcp show-kept-program NAME VERSION
   ```

3. Sign an approval of its exact code. It shows the program and its code hash again, asks for the
   passphrase, and signs the same loaded copy it showed. It promotes nothing.

   ```
   uv run ad-mcp sign-kept-program NAME VERSION --approval "$HOME/kept-approval.json"
   ```

4. Promote the program with that approval.

   ```
   uv run ad-mcp promote-kept-program NAME VERSION --approval "$HOME/kept-approval.json" --record "$HOME/ad-mcp-records/promotions.jsonl"
   ```

After a change to a tool it calls, a reviewed program is refused (`code_run_pin_mismatch`) until
the tool is re-pinned (see "6. Accept a tool change: re-pin"). The re-pin makes its existing
approval count again with no new signature, because re-pinning is the operator's acceptance of the
change for every program on that upstream. A tool the upstream no longer lists stays refused. A
program whose own code changed still needs its own approval, because an approval names the exact
code.

The private key is kept at `ad-mcp-operator-private/approval.key` under the account's home folder
as the password database gives it, encrypted with the passphrase and readable only by its owner
(mode 0600). The public key goes to `ad-mcp-operator/approval.pub` under the same home folder. No
argument, setting or environment variable moves either file or supplies the passphrase, and a
location that resolves inside the repository is refused (`inside_repository`). Neither an existing
key nor an existing approval file is overwritten: when either half of the pair exists, creation is
refused (`key_exists`) and changes nothing. A forgotten passphrase cannot be recovered.

Limits. A terminal check does not prove that a person is present: another process can open a
pseudo-terminal. Model-written code of a code run cannot read the private key file, because the
Monty sandbox is given no file access. Any other process of the same account can read the
encrypted file, trusted code on the default process executor and an upstream server started over
stdio included; the passphrase is what protects the key from them.

## Finishing the trial

This continues from step 5 of the [README quick start](../README.md#quick-start). Use the same
terminal, with its two settings still exported, and the same trial folder. You review the program
you kept there, approve it with your own key, and let an assistant run it.

**6. Write its review page.** Open the page in a browser and read what you are about to approve: the
need, the code, its hash and the tools it calls.

<!-- quick-start:page:command -->
```
uv run ad-mcp write-kept-program-page kept.get_16ab280a2adca20e55765b2ac6813b2d4cd3ebf8dd34b043425f05b472dc838c 1.0.0 --out "$HOME/ad-mcp-trial/review.html"
```

<!-- quick-start:page:output -->
```
page: $HOME/ad-mcp-trial/review.html
```

**7. Create your operator key.** Skip this step if you already have one; the command never replaces
a key and refuses with `key_exists`. It asks for a new passphrase twice. This is not a trial key: it
becomes the one this account trusts for every later approval, so keep the passphrase.

<!-- quick-start:key:command -->
```
uv run ad-mcp create-operator-key
```

After the two prompts it prints where the key is:

<!-- quick-start:key:output -->
```
private_key: $HOME/ad-mcp-operator-private/approval.key
public_key: $HOME/ad-mcp-operator/approval.pub
```

**8. Approve the program.** This shows the program again, then asks for the last 6 characters of its
code hash, which it prints just above the prompt, and for your passphrase. If it refuses with
`kept_already_reviewed`, the program is approved already; go on to step 9.

<!-- quick-start:sign:command -->
```
uv run ad-mcp review-kept-program 16ab280a2adc --record "$HOME/ad-mcp-trial/record.jsonl"
```

After the last prompt it prints this, with your own number of minutes:

<!-- quick-start:sign:output -->
```
"kept.get_16ab280a2adca20e55765b2ac6813b2d4cd3ebf8dd34b043425f05b472dc838c" "1.0.0" is reviewed and runnable
minutes from shown to passphrase accepted: 0
record: $HOME/ad-mcp-trial/record.jsonl
```

**9. Let a second assistant use it.** Add this server to your MCP client's config file. Put your own
absolute path in place of each `/ABSOLUTE/PATH/TO`: `command -v uv` prints the one for `uv`, `pwd`
in this checkout prints the one for `ad-mcp`, and the other two are the files step 1 of the README
quick start named. Then restart the client.

<!-- quick-start:client:entry -->
```
{
  "mcpServers": {
    "ad-mcp-trial": {
      "command": "/ABSOLUTE/PATH/TO/uv",
      "args": ["--directory", "/ABSOLUTE/PATH/TO/ad-mcp", "run", "ad-mcp", "serve-stdio"],
      "env": {
        "AD_MCP_EXTERNAL_SERVER_CONFIG": "/ABSOLUTE/PATH/TO/ad-mcp-trial/external-server.json",
        "AD_MCP_TOOL_PIN_PATH": "/ABSOLUTE/PATH/TO/ad-mcp-trial/tool-pins.json"
      }
    }
  }
}
```

Ask the assistant to find a kept program about a depot and run it for returned shipments. It makes
two calls; the search lists the program as `runnable`:

<!-- quick-start:use:calls -->
```
search_kept_programs {"word": "depot"}
run_kept_program {"name": "kept.get_16ab280a2adca20e55765b2ac6813b2d4cd3ebf8dd34b043425f05b472dc838c", "version": "1.0.0", "inputs": {"status": "returned"}}
```

The run returns the same answer as step 5 of the README quick start, without the assistant writing or
reading any code:

<!-- quick-start:use:output -->
```
{"value": {"quantity": 9674, "rows_read": 480, "top_depot": "DP-82525"}}
```

**What this leaves behind.** `record.jsonl` in the trial folder lists each command-line run, its tool
calls and the approval, without the arguments or results. Outside the trial folder, ad-mcp wrote:

- `$HOME/ad-mcp-kept`: the kept program, with its need and your approval.
- `$HOME/ad-mcp-spend`: a count of tool calls.
- `$HOME/ad-mcp-operator-private`: your private key, encrypted with your passphrase.
- `$HOME/ad-mcp-operator`: the public key this account trusts for every later approval.
- `$HOME/ad-mcp-records`: the record of the server your MCP client starts.

Your MCP client's config file also keeps the entry you added. To start over, delete
`$HOME/ad-mcp-trial` before you repeat the README quick start, because its step 1 refuses a folder
that already exists.

## Proposing a repair of a kept program

For a kept program stopped by a tool change; `ad-mcp impact-report` lists the affected programs.

```
uv run ad-mcp propose-kept-program-repair NAME VERSION --model MODEL --out "$HOME/kept-repair"
```

It makes one model call, which may spend quota, and sends that model the program's code, any
literal values in it included, and the tool definitions. It writes `proposal.py` and `summary.txt`
under `--out`, a new directory outside the repository, and runs, approves and registers nothing.
Earlier tool definitions are kept only as fingerprints, unless the tool-listing record holds the
pinned schema.

Run it before `ad-mcp repin-tools`: repinning ends the detected change and makes the old program
usable again. The proposal then needs its own `ad-mcp run-attended-code` run and its own approval.

## Approving a read-only program with an agent key

For the non-production test setup only. No command here asks for a passphrase or needs a terminal.

1. Create the agent key pair, once. This trusts nothing.

   ```
   uv run ad-mcp create-agent-key
   ```

2. The operator opts in by installing the public half at the trusted location. Deleting that
   installed file withdraws the trust, for later runs of programs the agent approved as well.

   ```
   install -m 0644 "$HOME/ad-mcp-agent/approval.pub" "$HOME/ad-mcp-operator/non-production-agent.pub"
   ```

3. The agent signs an approval of one kept program's exact code.

   ```
   uv run ad-mcp sign-kept-program-as-agent NAME VERSION --approval "$HOME/agent-approval.json"
   ```

4. Promote the program with that approval, with the external-server config set
   (`AD_MCP_EXTERNAL_SERVER_CONFIG`), since it holds the read-only declarations.

   ```
   uv run ad-mcp promote-kept-program NAME VERSION --approval "$HOME/agent-approval.json" --record "$HOME/ad-mcp-records/promotions.jsonl"
   ```

An operator key must be in place too: without a usable one every approval is refused.

Limits. The agent private key, `ad-mcp-agent/approval.key`, is not encrypted; it is only readable
by its owner (mode 0600). Separate files are not isolation: any process of the same account can
read the agent key, install a trusted agent key or edit the config. The operator private key is
protected by its passphrase. That the setup is non-production is the operator's statement; nothing
verifies it. A served session uses the declarations loaded when it started, so restart it after
changing the config.

## The account binding and the return-size limit's scope

`--account-binding ACCOUNT` is a command-line option, not a setting: it is never read from the
environment and has no `.env.example` entry. It is optional and off by default; without it a run
is unbound. Exactly these commands take it (`_BINDING_COMMANDS` in `src/ad_mcp/cli.py`):
`run-example`, `run-operation`, `run-submitted-code` and `demo`.

What a bound run refuses. The binding is given only to the gateway; the running code cannot set,
replace or clear it. On every tool call (`src/ad_mcp/account_scope.py`,
`src/ad_mcp/gateway.py`):

- a tool with no account-scope declaration is refused with `tool_undeclared`;
- an account-scoped tool whose account argument is not exactly the binding is refused with
  `account_mismatch`; arguments are never rewritten;
- a write tool (a catalog tool that is not `read_only`) is checked against its ownership
  declaration (`WRITE_OWNERSHIP` in `src/ad_mcp/account_scope.py`) after the account check and
  before its consent grant: a write tool with no declaration is refused with `tool_undeclared`,
  and a bound write addressed by a record is refused unless the record belongs to the bound
  account, as the gateway reads it from the backend state. A record of another account and a
  missing record are refused before forwarding and spend no grant; the caller and the running
  code see `response_withheld`, and the `refusal` event keeps `response_foreign_account` or
  `response_unattributable`;
- a response not attributed wholly to the bound account, or a tool error, is withheld whole,
  except where `AD_MCP_DATA_FLOW_CHECK` admits it as the data-flow section describes or one of
  the three rules below says otherwise: the caller and the running code see `response_withheld`,
  and the `refusal` event keeps `response_foreign_account` or `response_unattributable`.

Three rules refine the last one (`pep_response_attribution`, `Gateway._bound_decision` and
`Gateway._refuse_oversize` in `src/ad_mcp/gateway.py`):

- A tool declared `NoAccountResponse` in `RESPONSE_ATTRIBUTIONS` returns no account's data: its
  dict response passes under a binding unchanged, and its tool error is still withheld.
- An explicitly unscoped tool's empty list is withheld with the reason `response_unattributable`,
  so it looks like a withheld foreign list. An explicitly unscoped tool is one whose `ToolScope`
  has `account_argument=None` and whose declared rows name an owner; `AD_MCP_DATA_FLOW_CHECK` may
  admit the empty list as the data-flow section describes.
- An over-limit response that the binding would withhold reports `response_withheld`, not
  `result_too_large`; the `refusal` event keeps its typed reason. The limit here is the
  gateway's per-result size limit (`max_result_bytes`), not `AD_MCP_RETURN_SIZE_LIMIT_BYTES`.

An empty value. `--account-binding ''` makes the command exit 2 with one stderr line,
`ad-mcp: COMMAND: account_binding_empty`, before anything is loaded or run. It also appends one
`refusal` event with error type `account_binding_empty` to the record: the `--record` path or,
for `run-example` without `--record`, `AD_MCP_RECORD_PATH`; with neither, nothing is written.

A bound demo. `demo --account-binding ACCOUNT` validates only that account's examples under the
binding, runs the stored operation once for the bound account instead of twice for two
customers, and makes its refusal run for the same account. The demo output documented below is
the unbound run.

The serving commands are unbound. `serve-stdio` and `serve-a2a` take no `--account-binding`, so
every run started through them is unbound, including every operation submitted through
`serve-a2a`.

The return-size limit's scope. `AD_MCP_RETURN_SIZE_LIMIT_BYTES` overrides a default bound.
`run-example`, `run-operation` and every submitted run (`run-submitted-code`, runs submitted
through `serve-a2a`, and the code and chain runs of `cs-compare`) face
`cli.DEFAULT_SUBMITTED_RETURN_SIZE_LIMIT_BYTES` while the setting is unset, and the setting's value
when it is set. It does not apply to `demo`.

## MCP client demo

This section is held true by `tests/test_setup_doc.py`, which runs every marked command
below and compares its output exactly. The demo is tested locally only: on a macOS or
Linux development machine and on the repository's CI runner, and on no other operating
system. The data is synthetic only: every customer and invoice is invented. The egress
and filesystem-audit gap is open: nothing stops or records network or file access by the
code the demo runs (see the `src/ad_mcp/executor.py` module docstring and CONTRIBUTING.md,
"What is NOT enforced yet").

### 1. Prerequisites

Python 3.11 (`pyproject.toml` declares `requires-python = ">=3.11,<3.13"`; CI uses 3.11)
and `uv`. Check them with `python3 --version` (expect `Python 3.11.x` or `3.12.x`) and
`uv --version` (expect `uv` followed by a version). This step is not machine-checked.

### 2. Clone

Run `git clone https://github.com/pyultrasync/ad-mcp.git`, then `cd ad-mcp`. Expect
`Cloning into 'ad-mcp'...`. This step is not machine-checked.

### 3. Install

Run `uv sync --frozen`. Expect it to finish with no error and create `.venv`. This step
is not machine-checked.

### 4. Run the demo

The command validates and stores `customers.summarize_open_invoices`, starts the
synthetic MCP server itself as a stdio child, runs the stored operation on the Monty
executor, and stops the server before it exits. Start from an empty folder
(`rm -rf "$HOME/ad-mcp-records/demo"`), because a second run appends a second set of events to the
record.

<!-- demo:run:command -->
```
uv run ad-mcp demo --store "$HOME/ad-mcp-records/demo/store" --record "$HOME/ad-mcp-records/demo/record.jsonl"
```

Expected output (one line):

<!-- demo:run:output -->
```
{"refusal": {"reason": "tool_not_in_capability", "task_id": "demo-refusal"}, "runs": [{"task_id": "demo-run-c-001", "value": {"customer_id": "c-001", "name": "Blue Harbor Traders", "open_amount_cents": 134999}}, {"task_id": "demo-run-c-002", "value": {"customer_id": "c-002", "name": "Northfield Supply Co", "open_amount_cents": 250000}}]}
```

### 5. The two runs of the same stored operation

The `runs` list holds two runs of the one stored operation: `demo-run-c-001` runs it for
customer `c-001` (Blue Harbor Traders, `open_amount_cents` 134999) and `demo-run-c-002`
runs it for customer `c-002` (Northfield Supply Co, `open_amount_cents` 250000).

### 6. The refusal

The `refusal` entry is task `demo-refusal`, which runs the same operation for customer
`c-003` with a capability that withholds `ledger/get_customer`. The gateway refuses the
call with `tool_not_in_capability`.

### 7. Read the store and the execution record

The demo leaves `$HOME/ad-mcp-records/demo/store/`, `$HOME/ad-mcp-records/demo/record.jsonl` (the run's record) and
`$HOME/ad-mcp-records/demo/record.server.jsonl` (the server's own record).

<!-- demo:store-files:command -->
```
ls "$HOME/ad-mcp-records/demo/store"
```

<!-- demo:store-files:output -->
```
customers.summarize_open_invoices@1.0.0.json
```

<!-- demo:store:command -->
```
uv run ad-mcp list-operations --store "$HOME/ad-mcp-records/demo/store" --session session-demo
```

<!-- demo:store:output -->
```
[{"name": "customers.summarize_open_invoices", "version": "1.0.0", "summary": "Name a customer and sum the amount_cents of their open invoices."}]
```

<!-- demo:record:command -->
```
uv run python -c "import json; [print(e['task_id'], e['kind'], e['tool'] or '-', e['outcome'] or '-', e['error_type'] or '-') for e in map(json.loads, open('$HOME/ad-mcp-records/demo/record.jsonl'))]"
```

<!-- demo:record:output -->
```
demo-run-c-001 demand - - -
demo-run-c-001 tool_call ledger/get_customer ok -
demo-run-c-001 tool_call ledger/list_invoices ok -
demo-run-c-001 attempt - ok -
demo-run-c-001 result - ok -
demo-run-c-002 demand - - -
demo-run-c-002 tool_call ledger/get_customer ok -
demo-run-c-002 tool_call ledger/list_invoices ok -
demo-run-c-002 attempt - ok -
demo-run-c-002 result - ok -
demo-refusal demand - - -
demo-refusal refusal - refused tool_not_in_capability
demo-refusal attempt - refused tool_not_in_capability
demo-refusal result - error tool_not_in_capability
```

Each line is one event (task, kind, tool, outcome, error type; `-` for none); timestamps
and ids are left out because they differ per run, and counts come only from these typed
events.

## Connecting from Claude Code and Claude Desktop

Both entries start the synthetic stdio server, `ad-mcp serve-stdio`, through `uv` in your
clone. Neither passes a record argument: the server takes its record from
`AD_MCP_RECORD_PATH` when set, else `$HOME/ad-mcp-records/serve-stdio/record.jsonl` (see
Settings). Neither sets `AD_MCP_WRITES_ENABLED`, so writes stay off. Replace
`/ABSOLUTE/PATH/TO/ad-mcp` with the absolute path of your clone and, in the Claude Desktop
entry, `/ABSOLUTE/PATH/TO/uv` with the output of `command -v uv`; change nothing else. Both
entries are held true by `tests/test_setup_doc.py`.
To front your own MCP server instead of the synthetic one, see "Connecting a custom MCP server" below.

### Claude Code

Run once, from any folder:

<!-- clients:claude-code:entry -->
```
claude mcp add --transport stdio ad-mcp -- uv --directory /ABSOLUTE/PATH/TO/ad-mcp run ad-mcp serve-stdio
```

To keep the setup skill in a project of your own, copy `.claude/skills/ad-mcp/SKILL.md` to the same
path there; Claude Code reads project skills from `.claude/skills`.

### Claude Desktop

Claude Desktop starts a server without your shell's PATH or working folder, so both paths
are absolute. Put this in `claude_desktop_config.json`; if the file already has an
`mcpServers` object, add only its `ad-mcp` member, then restart Claude Desktop.

<!-- clients:claude-desktop:entry -->
```
{
  "mcpServers": {
    "ad-mcp": {
      "command": "/ABSOLUTE/PATH/TO/uv",
      "args": ["--directory", "/ABSOLUTE/PATH/TO/ad-mcp", "run", "ad-mcp", "serve-stdio"]
    }
  }
}
```

## Running the stdio server without a clone

Either route below gets the synthetic stdio server, `ad-mcp serve-stdio`, running without a
working copy of the repository. Both need `uv`.
Both install from the dependencies `pyproject.toml` declares, not from `uv.lock`. The server
takes its record as it does in a clone: `AD_MCP_RECORD_PATH` when set, else
`$HOME/ad-mcp-records/serve-stdio/record.jsonl`. Both entries are held true by
`tests/test_setup_doc.py`.

### From the git address

Not on PyPI. The package named ad-mcp there is a different project. Install from this repository.

Install the `ad-mcp` command from the repository's https address:

<!-- no-clone:git:install -->
```
uv tool install git+https://github.com/pyultrasync/ad-mcp.git
```

### From a wheel file

Someone with a clone builds the wheel, from the clone, into a folder outside the repository:

<!-- no-clone:wheel:build -->
```
uv build --wheel --out-dir "$HOME/ad-mcp-wheels"
```

Install the command from that file:

<!-- no-clone:wheel:install -->
```
uv tool install "$HOME/ad-mcp-wheels/ad_mcp-0.0.1-py3-none-any.whl"
```

### Start the server

Both routes end in the same command. An MCP client starts it; run by hand, it waits for a
client on stdin.

<!-- no-clone:start -->
```
ad-mcp serve-stdio
```

### What this route does not cover

Commands that read the repository's `examples/` folder still need a clone: `run-example`,
`demo` and `check-cs-arm-matrix`.

No wheel is published; build one yourself as shown above.

## The stdio server renews its capability per call

`ad-mcp serve-stdio` mints a fresh capability for every tool call. The session-wide 50-call cap
and one-hour session lifetime are retired for the stdio server: a client session may make any
number of calls for as long as it stays connected. The gateway's 50-call cap still applies per
execution on every other path. `--lifetime-s` (default `3600`) now bounds one call's own
capability, from the moment the call arrives; its deadline is checked when that call is
admitted. Every per-call refusal still fires on every call, unchanged: the write gate
(`AD_MCP_WRITES_ENABLED`, off by default), the capability allow list, effect class, schema
hash, argument validation and result size. The ledger tools this server serves are all
read-only, so the write gate never refuses one of them. Call counts are forgotten after each
call, so a long session does not grow the server's memory.

With `AD_MCP_EXTERNAL_SERVER_CONFIG` set, `ad-mcp serve-stdio` opens every configured upstream
at startup and serves only their admitted tools, each named `<server>__<tool>` with the
description, schemas and annotations the upstream listed, plus `search_kept_programs` and
`describe_kept_program`, and `run_kept_program` when an upstream is declared
`code_runs_allowed: true`; the synthetic ledger tools and
`--allow` are not used. A tool is admitted when it is read-only (or `AD_MCP_WRITES_ENABLED`
is on), matches its pin under `AD_MCP_TOOL_PIN_PATH` and has a usable input schema. Two tools
with one exposed name, or a name over 64 bytes, stop startup with
`ad-mcp: serve-stdio: exposed_name_refused: <reason>: "<name>"` and exit 2. Each later
`tools/list` lists every connected upstream again, re-reads the recorded pins (it writes none)
and serves the result, so a tool pinned with `ad-mcp repin-tools NAME` appears without a restart
and a removed or changed tool drops out; calls follow the list last served. An upstream whose
listing fails or does not answer within its read timeout is left out of that list with
`ad-mcp: serve-stdio: upstream_failed: <server>: <kind>`; a new name over 64 bytes or one shared
with another tool is left out with the exposed_name_refused line, the server keeps running, and
a name already served keeps its tool. Every call goes
through the gateway with a capability holding only that tool; any other name is refused
`tool_not_in_capability`. Before forwarding, the gateway checks each call's arguments against the
tool's pinned input schema (`discovered_admission.check_args`), on by default with no setting and
with no network. Arguments that break it are refused `upstream_invalid_args`. When the check names
a failing rule, the client's error text is `upstream_invalid_args: ` followed by compact JSON such
as `{"field":["code"],"rule":"pattern"}` (`field` holds only names the schema declares and array
indexes, or is `null`), and the `refusal` event's `detail` holds the same `rule` and `field`; its
`error_type` stays `upstream_invalid_args`. A tool whose input
schema holds a `$ref` that is remote or relative, names an anchor, or is a local pointer that does
not resolve is refused `upstream_schema_unevaluable` on every call. A check that does not finish within a fixed 3 seconds
(`bounded_validation.ARGS_CHECK_TIME_LIMIT_S`, no setting) is refused
`upstream_args_check_timeout`, whether or not the schema holds a `pattern`, and the process doing
it is killed. A refused call is never sent upstream and writes one `refusal` event holding no
argument values and no validator text. `serve-stdio` and `run-operation` each start one checking
process on their first check, run every later check in it whatever the schema holds, replace it
after a timeout or any unexpected answer, and stop it when the server or the run ends.

## External Streamable HTTP server

The path to an external Streamable HTTP server is off by default. It is switched on only
by setting the environment variable `AD_MCP_EXTERNAL_SERVER_CONFIG` to the path of the
config file, for example
`export AD_MCP_EXTERNAL_SERVER_CONFIG=/path/outside/the/repository/external-server.json`.
It is not in `.env.example`. When the variable is unset or blank, `ad-mcp pin-entries`,
`ad-mcp run-operation` and `ad-mcp repin-tools` print `not_configured` to stderr and exit 2
(`repin-tools` checks its pin path first, see "6. Accept a tool change: re-pin"), and no
other command reads the file.

### 1. Write the local configuration

The file is conventionally `external-server.json` (gitignored) and must sit outside the
repository (`inside_repository` otherwise). It is a JSON object with these required
fields, none with a default: `endpoint` (an https URL; plain http is accepted only when
the host is exactly `127.0.0.1`, `localhost` or `[::1]`, so a local stand-in server still
works, and any other http host is refused as `invalid_endpoint` so a credential never
travels unencrypted), `tools` (tool name to `{"read_only": true|false}`), `error_marker`
(a top-level key that marks a JSON object result as an error, refused as
`error_marker_present`) and `credential` (`{"env": "VAR"}` or
`{"file": "/absolute/path"}` outside the repository). The credential is a reference only
and is sent as `Authorization: Bearer <value>`. Malformed content raises `ConfigError`
with a typed reason, printed as `invalid_config`. An optional `error_detail` field
(`{"code": [...], "status": [...], "retryable": [...]}`, each a list of 1 to 8 keys from
the result's top level) makes `run-operation` report the typed code, status and retry flag
of an `error_marker_present` result on stderr and in that `tool_call` event; a value that
is missing, wrongly typed, out of bounds, not identifier-shaped or holding the credential
is left out with a typed reason. Without it nothing changes.

<!-- external:config -->
```
{
  "endpoint": "https://mcp.example.invalid/mcp",
  "tools": {
    "get_item": {"read_only": true},
    "delete_item": {"read_only": false}
  },
  "error_marker": "error",
  "credential": {"env": "EXAMPLE_EXTERNAL_TOKEN"}
}
```

Every value is a synthetic placeholder, and `EXAMPLE_EXTERNAL_TOKEN` names a variable to
export in the shell, never a token written in this file.

### 2. Print the schema hashes and pin them

<!-- external:pin:command -->
```
uv run ad-mcp pin-entries
```

It prints one JSON object `{"dependencies": [...], "server": "external", "unlisted": [...]}`.
Each dependency entry has `tool` (`external/<name>`), `schema_sha256` and
`effect_class`. A configured tool the server does not list appears under `unlisted` with
reason `tool_not_listed`, and the command then exits 1. A transport failure prints
`transport_failed` and exits 1; an HTTP 401 from the server gives the kind
`credential_rejected` (a missing, wrong or expired credential alike), here and in
`ad-mcp run-operation`'s record and failure line. An HTTP 403 whose `WWW-Authenticate`
challenge carries `error="insufficient_scope"` gives the kind `credential_insufficient_scope`
(the credential lacks scope) in the same places; any other 403 keeps its reason, and no
challenge text is kept. Copy the entries for the tools the
operation calls into the operation's `dependencies`. The operation's code calls
`tools.call("external/get_item", {...})`.

### 3. Run the read-only call

The operation file must sit outside the repository, with `effect_class` `read_only` and a
`trust_tier` other than `generated_unreviewed`; the command refuses otherwise with
`not_read_only` or `model_written`.

<!-- external:run:command -->
```
uv run ad-mcp run-operation /path/outside/the/repository/example.get_item.json --record "$HOME/ad-mcp-records/external/record.jsonl" --arg item_id='"item-001"'
```

The command runs on the Monty executor in a single attempt, whatever
`AD_MCP_MONTY_EXECUTOR` or `AD_MCP_CONTAINER_EXECUTOR` says. Every call goes through
`Gateway.call`. A call is admitted only when the tool is listed, declared `read_only`
true, pinned to its listed hash and given valid args; the refusal reasons are
`external_tool_not_listed`, `external_tool_not_read_only`, `external_pin_missing`,
`external_pin_mismatch`, `external_unevaluable_schema`, `external_invalid_args` and
`external_args_check_timeout`. `external_args_check_timeout`: checking the args against the pinned
schema, with or without a `pattern`, did not finish within a fixed 3 seconds, so the checking
process is killed and the call is refused with nothing sent.
`external_unevaluable_schema`: the pinned input schema cannot be evaluated from the document
alone (a `$ref` that is not a resolvable `#` pointer, a nested `$id`, a ref cycle through no
keyword that consumes the argument, or an invalid keyword value), so every call to the tool is
refused and nothing is fetched. On success the result value is
printed as JSON. On failure the command prints
`ad-mcp: run-operation failed: <error_type>` and exits 1. An invalid contract prints
`contract_invalid` and exits 2. Events go to the `--record` path, under `$HOME/ad-mcp-records`, outside the
repository.

With a `servers` config, an operation's dependencies may name tools on any configured server as `<server>/<tool>`, with entries from `ad-mcp pin-entries <server>`. `run-operation` opens only the servers the operation names, never another, and before any call admits every such dependency: the config must declare the tool `read_only` true (a tool read-only only by its own annotation is refused `discovered_read_only_by_annotation_only`, any other `discovered_write_tool`, whatever `AD_MCP_WRITES_ENABLED` says); the tool must be pinned under `AD_MCP_TOOL_PIN_PATH` by `ad-mcp repin-tools <server>` or a `serve-stdio` start and unchanged since (`discovered_not_pinned`, `discovered_pin_mismatch`, `discovered_description_changed`); its listed hash must equal the declared `schema_sha256` (`discovered_listing_hash_mismatch`); under `--account-binding` a tool with no scope declaration is refused `tool_undeclared`; a tool the server does not list is refused `external_tool_not_listed`. The first refusal prints `ad-mcp: run-operation failed: <reason>`, records one `result` event with that error type, sends no call and exits 1. Each call is recorded as one `tool_call` event whose `tool` is `<server>/<tool>`. An operation that names only `external` runs as above; one that names `external` when the config has none is refused `invalid_config: missing_external_server: external`.

### 4. Keep the record local and delete it after the test

The record of a real read-only run keeps no input or output values:
`run-operation` leaves the `--arg` values out of the `demand` event, the returned value
out of the `result` event and the offending value out of an `invalid_args` refusal. It
still holds the operation name, tool names, outcomes, error types and timings in clear.
When the config names `error_detail`, the `tool_call` event of an `error_marker_present`
result also holds the server's error code, status and retry flag, under `error_detail`.
The file is created owner-only (mode `0600`) and sits outside the repository, but that is
all the protection it has.
Keep the record on the machine that ran the test; do not copy, commit or share it.
Erase it once the test is finished. First run the erase command without `--confirm`: it prints
`{"confirmed": false, "would_erase": [...]}` with the path it would erase and changes nothing.

<!-- external:erase-report:command -->
```
uv run ad-mcp erase-records "$HOME/ad-mcp-records/external/record.jsonl"
```

Then run it with `--confirm` to erase the whole file; it prints
`{"confirmed": true, "erased": [...]}`.

<!-- external:erase:command -->
```
uv run ad-mcp erase-records --confirm "$HOME/ad-mcp-records/external/record.jsonl"
```

The command only removes whole files and never rewrites one. It checks every named path
before it erases any, and when one is refused it erases none, prints
`ad-mcp: erase-records: <reason>: <path>` and exits 2. The reasons are
`record_missing`, `record_is_symlink`, `record_not_a_regular_file`,
`record_inside_repository`, `record_unreadable`, `not_an_execution_record` (including an
empty file or a torn last line) and `record_named_twice`.

### 5. See what a tool change affects

```
uv run ad-mcp impact-report --store "$HOME/ad-mcp-records/demo/store" /path/outside/the/repository/example.get_item.json
```

- The command reads the tool-listing record (`--tool-record` or
  `AD_MCP_TOOL_LISTING_RECORD_PATH`), every operation under `--store` in every session,
  and each named file.
- It prints `{"kept_programs": [...], "problems": [...], "tools": [...]}`. Each tool has `server`, `tool`,
  `changed`, `observed_changes`, `observed_sha256`, `pins` and `changes`. `changes` lists
  each recorded change in record order, oldest first, as `seen` and the changed `fields`.
  Each pin has `source`,
  `file`, `operation`, `pinned_sha256` and `matches`. `matches` uses the same comparison
  that refuses a run with `external_pin_mismatch`.
- `kept_programs` lists every kept program under `$HOME/ad-mcp-kept`, reviewed or not, that a
  rerun would refuse `code_run_pin_mismatch` now. Each has `name`, `version` and `tools`; each of
  its tools has `tool` (`<server>/<tool>`) and `reasons`, the `tool_pin_changed` reasons
  (`tool_removed`: no longer listed; `tool_added`: listed with no recorded pin). `reasons` is
  empty for a tool neither listed nor pinned.
- The check is the one the run makes: the server's current listing against the pins at
  `AD_MCP_TOOL_PIN_PATH`. When kept programs exist, the command lists the tools of each server
  they name that is declared allowed for code runs, and calls no tool.
- A kept program that could not be checked is a problem with source `kept`, its `file`, a
  `reason` (such as `transport_failed`, `discovered_identity_changed` or `not_configured`) and,
  when one server is the cause, `upstream`. A program refused for another reason, such as an
  undeclared server, is not listed.
- With no record it prints `ad-mcp: impact-report: no observed tool record` and exits 0, unless a
  kept program is affected or could not be checked: then it prints the report with empty `tools`
  and the problem `no_observed_tool_record`, and exits 0.
- With a record, a `--store` path that does not exist or is not a directory gives the
  problem `store_absent` or `store_not_a_directory` (exit 0); named files are still read.
- A malformed or unreadable record prints `tool_record_malformed` or
  `tool_record_unreadable` and exits 1.
- A recorded change without a string `seen` and a list of string `fields` makes the record
  malformed.
- It writes nothing and changes no pin. Its own listings are not added to the tool-listing
  record.

### 6. Accept a tool change: re-pin

<!-- external:repin:command -->
```
uv run ad-mcp repin-tools
```

- With `AD_MCP_TOOL_PIN_PATH` naming a JSON file outside the repository, the command lists the
  `external` upstream over its configured transport (Streamable HTTP or stdio), fingerprints its
  configured, listed tools exactly as `ad-mcp run-operation` does, and overwrites only that
  upstream's entries in the pin file. Every other upstream's entries are kept as stored, and the
  file is replaced atomically.
- It prints `{"accepted": [...], "upstream": "external"}`, with one
  `{"reasons": [...], "tool": ...}` per tool whose pin it changed, using the `tool_pin_changed`
  reasons. After it, the next `ad-mcp run-operation` listing prints no `tool_pin_changed` line.
- With the setting unset or blank it prints
  `ad-mcp: repin-tools: not_configured: AD_MCP_TOOL_PIN_PATH is not set` and exits 2.
- A pin path inside the repository (after resolving symlinks and relative paths), or a pin file
  that cannot be read or parsed, prints `ad-mcp: repin-tools: tool_pin_refused: REASON`
  (`inside_repository`, `unreadable` or `malformed`) and exits 2 before the config is read or
  the upstream is listed. Nothing is written.
- A config problem prints `invalid_config` or `not_configured` and exits 2. A transport failure
  prints `transport_failed` and exits 1, and a failed write prints
  `tool_pin_refused: write_failed` and exits 1. None of these changes the pin file.

<!-- external:repin-named:command -->
```
uv run ad-mcp repin-tools NAME
```

- With a configured upstream's name (stdio or Streamable HTTP, with or without a `tools` section), the command lists that upstream and accepts its whole current listing, the same set `ad-mcp serve-stdio` pins for it on first start, overwriting only that upstream's entries. It prints `{"accepted": [...], "upstream": NAME}`. After it, the next `serve-stdio` start admits the accepted tools again.
- A name that is not configured prints `ad-mcp: repin-tools: repin_refused: unknown_upstream` and exits 2 before the pin file is opened or any upstream is listed; nothing is written and no pin file is created.
- The other failures print and exit as for the unnamed form; a pin file that cannot be placed, read or parsed is reported after the config is read. None of them changes the pin file.
- The pin file also records, per upstream, the sha256 of the url, or command and args, its config names, written on its first serve-stdio start and by this command. When that upstream's config later names a different url, command or args, every call to its tools through serve-stdio, run-operation or run-attended-code is refused `discovered_identity_changed` before the upstream is listed or called, until this command is run again for it. An upstream pinned before this record existed is not checked until it is re-pinned with this command.
- After a change to a tool it calls, a reviewed kept program is refused (`code_run_pin_mismatch`) until the tool is re-pinned. The re-pin makes its existing approval count again with no new signature, because re-pinning is the operator's acceptance of the change for every program on that upstream, so look at the change first (see "5. See what a tool change affects"). A tool the upstream no longer lists stays refused. A program whose own code changed still needs its own approval, because an approval names the exact code (see "Approving a kept program").

## Connecting a custom MCP server

This section takes your own MCP server from a config file to a Claude Code or Claude Desktop entry. `ad-mcp serve-stdio` then serves your server's admitted tools, each named `<server>__<tool>`, plus `search_kept_programs` and `describe_kept_program`, and `run_kept_program` when the server is declared `code_runs_allowed: true`. Every call to your server's tools goes through the gateway (see "The stdio server renews its capability per call"). Every block below is held true by `tests/test_setup_doc.py`. Replace each `/ABSOLUTE/PATH/TO/...` placeholder with an absolute path outside the repository (the clone path excepted) and change nothing else.

### 1. Write the config file

Write a JSON file outside the repository (otherwise it is refused `inside_repository`). Its one top-level key is `servers`, which maps each server name (letters, digits, `_` and `-`) to one entry. An entry names its `transport`: either `stdio` with `command` and optional `args` and `env` (the names, never the values, of variables the server receives from ad-mcp's environment), or `streamable_http` with `url` (an https URL, or plain http only on a loopback host). The optional fields are `credential`, `tools` (tool name to `{"read_only": true|false}`, which overrides the server's own `readOnlyHint`), `error_marker`, `error_detail` and `code_runs_allowed` (`true` or `false`, absent meaning not declared; any other value is refused `invalid_code_runs_allowed`). The optional `code_call_bound` (a whole number of at least 1, absent meaning 500; any other value is refused `invalid_code_call_bound`) caps the model-written calls `ad-mcp run-attended-code` forwards to that server across all runs: each such call is counted, before it is sent, in the fixed ledger `$HOME/ad-mcp-spend/ledger.jsonl`, and once the count reaches the bound every further such call is refused `code_call_bound_reached` and not sent. Direct calls and operator-written operations are not counted. Deleting a run's record does not lower the count, and `erase-records` refuses the ledger `not_an_execution_record`; only `ad-mcp reset-code-call-count NAME` (or `--all`) resets it, by appending one reset line. `code_runs_allowed` is read by the per-call gate of `ad-mcp run-attended-code` and shown by `ad-mcp list-upstream-tools`. `ad-mcp run-attended-code` (a code file, `--need` or `--kept`) and the served `run_kept_program` tool, which runs a reviewed kept program only, are the only paths that may run model-written code against a server declared `true`, under the conditions in "Executors and trust"; every other entry refuses model-written code on a configured server `model_code_upstream_joined`, whatever the declaration says.

<!-- custom:config -->
```
{
  "servers": {
    "mine": {
      "transport": "stdio",
      "command": "/ABSOLUTE/PATH/TO/your-mcp-server",
      "args": []
    }
  }
}
```

A tool is admitted only once it is pinned, so also name a pin file. Export both settings in the shell for the dry run:

<!-- custom:shell-env -->
```
export AD_MCP_EXTERNAL_SERVER_CONFIG=/ABSOLUTE/PATH/TO/external-server.json
export AD_MCP_TOOL_PIN_PATH=/ABSOLUTE/PATH/TO/tool-pins.json
```

### 2. Look first: the dry run

<!-- custom:dry-run:command -->
```
uv run ad-mcp list-upstream-tools
```

It lists every configured server's tools and writes nothing: no pin file, no config and no record. It prints one line per tool: `<server> <tool> read_only=true|false read_only_source=config|annotation admission=<decision> input_schema=<sha256> output_schema=<sha256> annotations=<sha256> description=<sha256>`. The `read_only_source=` field appears only when `read_only=true`: `config` when the config's `read_only` value for the tool is `true` (even if the tool's own annotation agrees), `annotation` when the config sets no value and the tool's own `readOnlyHint` annotation is `true`. It reads the same before and after the first pin. A tool whose input schema the per-call check refuses `upstream_schema_unevaluable` from the schema alone gets one more field at the end of its line, `unevaluable_schema=non_local_ref|unresolved_local_ref|nested_id`, whatever its pin state; it shows the reason kind only, never the schema. When `serve-stdio` starts with a config set, it writes one stderr line per connected server, `ad-mcp: serve-stdio: annotation_only_read_only: <server>: <count>`, counting that server's tools that are read-only only by their own annotation; it names no tool. It also writes one stderr line per connected server, `ad-mcp: serve-stdio: unevaluable_input_schema: <server>: <count>`, counting that server's listed tools whose input schema the per-call check will refuse `upstream_schema_unevaluable`, `0` when there are none; it names no tool. A server that fails to connect gets neither line. Until the first `serve-stdio` start has pinned the server, every tool reads `admission=discovered_pin_mismatch`. After that start, a tool that would be served reads `admission=admitted`. A tool that is not read-only reads `admission=discovered_not_read_only` here, whatever `AD_MCP_WRITES_ENABLED` says. It also writes three stderr lines per configured server, whether or not it connects. A server declared `code_runs_allowed: true` gets `ad-mcp: list-upstream-tools: code_runs_declared: <server>: allowed`, `ad-mcp: list-upstream-tools: code_runs_admissible: <server>: run-attended-code` and `ad-mcp: list-upstream-tools: code_runs_refused: <server>: other_entries: model_code_upstream_joined`. Any other server gets `ad-mcp: list-upstream-tools: code_runs_declared: <server>: not_declared`, `ad-mcp: list-upstream-tools: code_runs_refused: <server>: run-attended-code: code_run_upstream_not_declared` and `ad-mcp: list-upstream-tools: code_runs_refused: <server>: other_entries: model_code_upstream_joined`. After every server it writes three closing lines: `ad-mcp: list-upstream-tools: code_runs_checked: declaration derived_list operator_read_only pin_match writes_judged_off cross_run_call_bound call_limit=50 value_free_record`, what the per-call gate of `run-attended-code` checks; `ad-mcp: list-upstream-tools: code_runs_still_refused: write delete publish`, refused on every path; and `ad-mcp: list-upstream-tools: code_runs_unchecked: containment_gate_recorded read_only_declaration_true server_identity sandbox_os_bound`, what is not checked in code for such a run. None of these lines changes the exit status. With `AD_MCP_EXTERNAL_SERVER_CONFIG` unset, the command prints `not_configured` and exits 2.

### 3. Register with Claude Code

When `AD_MCP_TOOL_PIN_PATH` is set, `serve-stdio` pins each server's tools on its first start and never rewrites those pins. With it unset, no tool is admitted. Writes stay refused unless `AD_MCP_WRITES_ENABLED` is set to exactly `1`. Register one of the two entries below, not both. The first serves read-only tools only:

<!-- custom:claude-code:entry -->
```
claude mcp add --transport stdio --env AD_MCP_EXTERNAL_SERVER_CONFIG=/ABSOLUTE/PATH/TO/external-server.json --env AD_MCP_TOOL_PIN_PATH=/ABSOLUTE/PATH/TO/tool-pins.json ad-mcp-custom -- uv --directory /ABSOLUTE/PATH/TO/ad-mcp run ad-mcp serve-stdio
```

The second also turns on writes and upstream call capture:

<!-- custom:claude-code:writes-capture:entry -->
```
claude mcp add --transport stdio --env AD_MCP_EXTERNAL_SERVER_CONFIG=/ABSOLUTE/PATH/TO/external-server.json --env AD_MCP_TOOL_PIN_PATH=/ABSOLUTE/PATH/TO/tool-pins.json --env AD_MCP_WRITES_ENABLED=1 --env AD_MCP_CAPTURE_FILE=/ABSOLUTE/PATH/TO/upstream-capture.jsonl ad-mcp-custom -- uv --directory /ABSOLUTE/PATH/TO/ad-mcp run ad-mcp serve-stdio
```

With writes on, a tool that is not read-only is admitted with no consent grant. Consent is the client's own approval prompt, which nothing verifies, and each forwarded call records one `upstream_write_forwarded` event. With capture on, every upstream call appends one JSON line to the capture file (see `AD_MCP_CAPTURE_FILE` under Settings).

### 4. Register with Claude Desktop

You have the same two choices. Put one of them in `claude_desktop_config.json`, adding only its `ad-mcp-custom` member, then restart Claude Desktop. Read-only tools only:

<!-- custom:claude-desktop:entry -->
```
{
  "mcpServers": {
    "ad-mcp-custom": {
      "command": "/ABSOLUTE/PATH/TO/uv",
      "args": ["--directory", "/ABSOLUTE/PATH/TO/ad-mcp", "run", "ad-mcp", "serve-stdio"],
      "env": {
        "AD_MCP_EXTERNAL_SERVER_CONFIG": "/ABSOLUTE/PATH/TO/external-server.json",
        "AD_MCP_TOOL_PIN_PATH": "/ABSOLUTE/PATH/TO/tool-pins.json"
      }
    }
  }
}
```

With writes and capture on:

<!-- custom:claude-desktop:writes-capture:entry -->
```
{
  "mcpServers": {
    "ad-mcp-custom": {
      "command": "/ABSOLUTE/PATH/TO/uv",
      "args": ["--directory", "/ABSOLUTE/PATH/TO/ad-mcp", "run", "ad-mcp", "serve-stdio"],
      "env": {
        "AD_MCP_EXTERNAL_SERVER_CONFIG": "/ABSOLUTE/PATH/TO/external-server.json",
        "AD_MCP_TOOL_PIN_PATH": "/ABSOLUTE/PATH/TO/tool-pins.json",
        "AD_MCP_WRITES_ENABLED": "1",
        "AD_MCP_CAPTURE_FILE": "/ABSOLUTE/PATH/TO/upstream-capture.jsonl"
      }
    }
  }
}
```

### 5. Read the record

Neither entry sets `AD_MCP_RECORD_PATH`, so the server's execution record is `$HOME/ad-mcp-records/serve-stdio/record.jsonl`. Read it as in "7. Read the store and the execution record":

<!-- custom:record:command -->
```
uv run python -c "import json; [print(e['task_id'], e['kind'], e['tool'] or '-', e['outcome'] or '-', e['error_type'] or '-') for e in map(json.loads, open('$HOME/ad-mcp-records/serve-stdio/record.jsonl'))]"
```

The capture file lives at the path you chose in `AD_MCP_CAPTURE_FILE`. It may contain upstream call arguments and results, unredacted, so you own its retention. This read is plain Python reading JSON lines, not an ad-mcp command:

<!-- custom:capture:command -->
```
uv run python -c "import json; [print(e['tool'], e['outcome']) for e in map(json.loads, open('/ABSOLUTE/PATH/TO/upstream-capture.jsonl'))]"
```

### 6. Erase the record

First run the erase command without `--confirm`. It prints the path it would erase and changes nothing:

<!-- custom:erase-report:command -->
```
uv run ad-mcp erase-records "$HOME/ad-mcp-records/serve-stdio/record.jsonl"
```

Then run it with `--confirm` to erase the whole file. Its output and refusal reasons are those of "4. Keep the record local and delete it after the test".

<!-- custom:erase:command -->
```
uv run ad-mcp erase-records --confirm "$HOME/ad-mcp-records/serve-stdio/record.jsonl"
```

The capture file is erased by its own command, `erase-capture`, which takes the path you chose in `AD_MCP_CAPTURE_FILE`. First run it without `--confirm`. It prints `{"confirmed": false, "would_erase": [...]}` and changes nothing:

<!-- custom:capture-erase-report:command -->
```
uv run ad-mcp erase-capture /ABSOLUTE/PATH/TO/upstream-capture.jsonl
```

Then run it with `--confirm` to erase the whole file; it prints `{"confirmed": true, "erased": [...]}`.

<!-- custom:capture-erase:command -->
```
uv run ad-mcp erase-capture --confirm /ABSOLUTE/PATH/TO/upstream-capture.jsonl
```

It never rewrites the file. When it refuses, it erases nothing, prints `ad-mcp: erase-capture: <reason>: <path>` and exits 2. The reasons are `record_missing`, `record_is_symlink`, `record_not_a_regular_file`, `record_inside_repository`, `record_unreadable` and `not_a_capture_file` (an empty file, a torn last line, or any line that is not one capture line as described under `AD_MCP_CAPTURE_FILE`). `erase-records` still refuses the capture file as `not_an_execution_record`.

## Serving the upstream tools over local Streamable HTTP

`ad-mcp serve-http` serves the configured upstreams to MCP clients on the same machine:

<!-- serve-http:command -->
```
uv run ad-mcp serve-http --port 8931
```

- It serves the admitted upstream tools, named `<server>__<tool>`, plus `search_kept_programs` and `describe_kept_program`. A search marks which matches `run_kept_program` would start; to check tool pins it lists the tools of each upstream its approved matches name, at most once per search, and calls none.
- It is local only: it binds `127.0.0.1` only. Any other `--host` is refused `bind_host_not_loopback` with exit 2, before a socket is opened.
- It needs `AD_MCP_EXTERNAL_SERVER_CONFIG` (unset: `not_configured`, exit 2), and it admits no upstream tool without `AD_MCP_TOOL_PIN_PATH`.
- With no `identity_provider` entry in the config, it prints one JSON line with `url` and `token`. Every request needs the header `Authorization: Bearer <token>` and a local Host. A missing or wrong credential gets 401 `credential_missing_or_wrong`; a foreign Host gets 403 `host_not_local`. The token is minted per start, is never written to a file, record or log by ad-mcp, and is refused after a restart. It does not identify a caller.
- When a configured server is declared `code_runs_allowed: true`, it also lists and answers `run_kept_program`, with no setting for it, through the same run path as `ad-mcp serve-stdio`. Only a reviewed kept program whose tools match their recorded pins runs; anything else gets the same typed refusal as over stdio. The rules allow this tool here for the gateway demo in the non-production test setup only; that limit is a policy, not a check in code.
- It runs no new model-written code: no tool that ad-mcp adds here takes code.
- Its refusals, masking and value-free record are the same as those of `ad-mcp serve-stdio`. With `AD_MCP_WRITES_ENABLED=1` it forwards upstream writes too, so leave that off unless every credential holder may write.
- The record path is `--record`, then `AD_MCP_RECORD_PATH`, then `$HOME/ad-mcp-records/serve-http/record.jsonl`. Its events carry the session_id `mcp-http`. There is no `--account-binding`.
- Its stderr lines start `ad-mcp: serve-http:`, except the bind refusal, which reads `ad-mcp: serve-http refused: bind_host_not_loopback`.

### Checking an identity provider's access tokens

By default the credential printed at start is the only one admitted. To admit only access tokens issued by your identity provider, add one top-level entry to the file named by `AD_MCP_EXTERNAL_SERVER_CONFIG`, beside `servers` (or beside the single-server fields), and start the face on the port it names:

<!-- serve-http:identity-provider -->
```
"identity_provider": {
  "issuer": "https://idp.example.invalid",
  "resource": "http://127.0.0.1:8931/mcp"
}
```

- The entry is the only selector; there is no separate setting. `ad-mcp serve-stdio` and every other command ignore it.
- `issuer` is the provider's issuer exactly as its metadata and tokens state it (https, or http on a loopback host). `resource` is this face's own address and the audience a token must name exactly, so `--port` is needed: any other address is refused `resource_not_this_face`.
- A blank, malformed or incomplete entry stops the face with `invalid_config` and exit 2; it never falls back to the start credential.
- No start credential is minted. The start-up line holds `url` and `authorization_server` and no `token`, so a client set up with a start credential is refused.
- Every request needs a signed token (RS, PS or ES 256/384/512, or EdDSA) from that issuer with `exp`, `aud` and `sub`, whose key id is among the provider's published keys. Anything else, and any token while the provider's metadata or keys cannot be read, gets 401 with a `WWW-Authenticate: Bearer` challenge naming `/.well-known/oauth-protected-resource/mcp`, which is served without a token. The Host and Origin checks still apply to both.
- A key published after the last fetch can take up to 30 seconds to be accepted. Opaque tokens, scopes and roles are not supported.
- Every event of a call carries the token's `sub` claim as its `caller`, as the provider issued it (never masked). The token and its other claims are not written to the record. With the start credential and no `host_gateway` entry, and in `ad-mcp serve-stdio` and every other command, `caller` stays `local`.

### Naming the caller behind a host gateway

When a host gateway of your own sits in front of this face and has already signed its users in, it can name the caller of each tool call in a claim it signs. Add one top-level entry to the file named by `AD_MCP_EXTERNAL_SERVER_CONFIG`, beside `servers` (or beside the single-server fields):

<!-- serve-http:host-gateway -->
```
"host_gateway": {
  "audience": "ad-mcp-demo-face",
  "secret": {"env": "HOST_GATEWAY_SECRET"}
}
```

- The entry is the only selector; there is no separate setting. `ad-mcp serve-stdio` and every other command ignore it.
- `secret` is a reference, `{"env": "NAME"}` or `{"file": "/absolute/path"}`, never a literal. Use at least 32 random bytes, shared only with the host; the length is not checked.
- It cannot be combined with `identity_provider`: the two together are refused `host_gateway_with_identity_provider`. That, or a malformed or incomplete entry or a secret that cannot be read, stops the face with `invalid_config` and exit 2.
- Three optional settings of the entry say where the claim is and which of its fields is the caller. Each has its own default, and an empty or non-string value stops the face with `invalid_config`:
  - `claim_header`: the header that holds the claim, in any letter case. Default `Ad-Mcp-Host-Claim`; a header named here replaces it.
  - `claim_meta`: the place of the claim inside the call's `_meta`, as a JSON Pointer: `/` separates keys, dots do not, and `~1` stands for a `/` in a key. By default `_meta` is not read. When set, it is read as well as the header.
  - `caller_field`: the claim field that names the caller. Default `sub`; `exp`, `nbf`, `iat`, `aud`, `iss` and `jti` are refused. Choose a field whose value is unique to each user: two users with the same value are recorded as one caller. Nothing checks this.
- For example, for ContextForge 1.1.4 set `claim_header` to `X-Forwarded-User-Claims-Signature`, `claim_meta` to `/user/claims_signature` and `caller_field` to `id`. There `id` holds the user's email, which is written unmasked into every event of an accepted call. To keep emails out of events, name a non-email field such as `full_name` instead; display names are not unique, so two users can share one and be recorded as one caller.
- The start credential is still sent on every request, as above. Each tool call also needs a claim in at least one place being read: the header `Ad-Mcp-Host-Claim`, or the one `claim_header` names, and the `_meta` place `claim_meta` names. The claim is a JWT signed HS256 with the shared secret and these fields: `aud` (one string, exactly the entry's `audience`), `exp` (whole seconds, with no allowance for clock difference) and the caller field (the caller). No other field is read. The host must drop whatever its own client sent in those places.
- Every claim present in a place being read must pass, or the call is refused. When both fail, the header's reason is the one reported. Unsigned headers and `_meta` fields are never read as the caller.
- Every event of an accepted call, a reviewed program's included, carries the claim's caller field as its `caller`, unmasked.
- A refused call returns one of seven reasons and is not forwarded:
  - `host_claim_missing`: no place being read holds a claim, or the claim in one is empty;
  - `host_claim_forged`: the claim is not a JWT signed HS256 with the shared secret, the header is repeated, or the `_meta` value is not text;
  - `host_claim_expired`: `exp` has been reached, is absent or is not a whole number;
  - `host_claim_other_audience`: `aud` is absent or is not exactly the entry's `audience`; a list is refused;
  - `host_claim_empty_subject`: the caller field is absent, empty or not a string;
  - `host_claim_local_subject`: the caller field is `local`, the name kept for calls with no named caller;
  - `host_claim_disagreement`: two valid claims name different callers.
- Each such refusal writes one `refusal` event with the caller `host-gateway` and the reason, and nothing of the claim or the call.
- The handshake and the tool listing need only the start credential.
- A valid claim is not tied to one call and can be replayed until it expires, so keep `exp` short. This is accepted because the caller is a record field the host asserts, which no decision reads.

## Personal data masking in direct results

Every direct result and every error text from every configured upstream is masked before the agent sees it, both in `ad-mcp serve-stdio` and in the direct arm (`ad-mcp run-direct-arm` and the direct arm of `ad-mcp run-two-arm-trial`). There is no setting for it. Five kinds are masked, each value replaced by its placeholder:

- payment card numbers: `<CREDIT_CARD>`;
- email addresses: `<EMAIL_ADDRESS>`;
- international bank account numbers: `<IBAN_CODE>`;
- phone numbers: `<PHONE_NUMBER>`;
- US social security numbers: `<US_SSN>`.

`ad-mcp serve-stdio` with an external-server config and `ad-mcp serve-http` start loading the detector in the background when they start, with no setting for it. The handshake and the tool listing do not wait for it. Every tool call does, before anything is forwarded, so a call whose client disconnects or cancels over stdio during the load is not forwarded. If the load fails, every call returns `result_masking_failed` and nothing is forwarded until the command is restarted. The first load can still take longer than a client's time limit. Over serve-http, an older-protocol client that sends only a cancel notice and keeps its connection open is not detected.

The record gets one `result_masked` event per kind per result, naming the tool and the kind and never the value. When detection fails, the call returns `result_masking_failed` and no result. Detection runs offline and loads no language model.

The value the served `run_kept_program` tool returns is masked the same way, in its text and its structured form, with no setting for it. Its `result_masked` events name the tool `ad-mcp/run_kept_program`, and when detection fails the call returns `result_masking_failed` and no value. The value printed by `ad-mcp run-attended-code` and the answers the comparison commands score are not masked.

An agent cannot reuse a masked value in a later call: it holds only the placeholder.

Limits, stated plainly:

- names, addresses and other kinds of personal data are not masked, and neither are the results of Code Mode programs, except the value the served `run_kept_program` tool returns;
- JSON numbers are never masked;
- a digit-only string that passes the card checksum is masked as a card, even when it is an id;
- a digit-only phone number is not masked, nor is a non-US number without its `+` country code;
- a social security number without separators is not masked;
- an email address whose domain has no public suffix (for example `.test`) is not masked;
- a placeholder may break a pattern in the upstream's output schema, and a client that checks that schema may then reject the result;
- `AD_MCP_CAPTURE_FILE`, when set, still holds unmasked results.

## Writing the invented database and its tasks

`ad-mcp write-invented-database` takes a seed and an output directory outside the repository and writes exactly two files there: `database.sql`, an invented database as one plain load script, and `tasks.json`, read-only tasks whose expected answers are computed from the same rows. The same seed gives byte-identical files; another seed keeps the task ids and wording and changes the data and the answers.

<!-- invented-database:command -->
```
uv run ad-mcp write-invented-database --seed 1 --out "$HOME/ad-mcp-comparison/seed-1"
```

The script targets PostgreSQL, which is a working assumption and not an owner decision. The tests check it by loading it into SQLite; it has not been loaded into a live PostgreSQL server. The command starts, connects to and loads no database server.

Every task names the upstream `database`, so the config named by `AD_MCP_EXTERNAL_SERVER_CONFIG` must declare a server named `database` with `code_runs_allowed` `true`; otherwise `ad-mcp check-real-upstream-tasks` refuses the file `real_task_upstream_not_code_runs_allowed`. The command changes no config.

When it refuses, it writes neither file, prints `ad-mcp: write-invented-database: <reason>` and exits 2. The reasons are `output_inside_repository` (symlinks and relative paths resolved first), `output_exists` (either file is already there) and `output_unwritable`.

## Serving the invented database over stdio

`ad-mcp serve-invented-database` takes the path of a written `database.sql` and serves it over MCP stdio with one tool, `query`, annotated read-only. The tool declares an output schema: `columns`, a list of text names, and `rows`, a list of rows whose cells are null, a number or text. A folder pinned before the tool declared it is reported `output_schema_changed`; `ad-mcp repin-tools database` accepts it. The server needs no database installation, credential or setting.

<!-- serve-invented-database:command -->
```
uv run ad-mcp serve-invented-database "$HOME/ad-mcp-comparison/seed-1/database.sql"
```

The script is loaded into in-memory SQLite at start, so queries use the SQLite dialect and the file is never changed. SQLite itself refuses every statement that is not a plain read, including `ATTACH`, `VACUUM INTO` and `PRAGMA`. More than 1000 rows or over 5 seconds is an error; rows are never dropped silently. A file that cannot be read or loaded prints `ad-mcp: serve-invented-database: cannot load: <error>` and exits 2.

## Writing a ready read-only trial folder

`ad-mcp write-trial-folder` takes a new folder outside the repository and writes three files there: `database.sql` and `tasks.json`, as `ad-mcp write-invented-database --seed 1` writes them, and `external-server.json`, a config that starts `ad-mcp serve-invented-database` on that database as the server `database`, declares its `query` tool read-only and allows code runs.

<!-- trial-folder:command -->
```
uv run ad-mcp write-trial-folder "$HOME/ad-mcp-trial"
```

It prints two `export` lines, for `AD_MCP_EXTERNAL_SERVER_CONFIG` and `AD_MCP_TOOL_PIN_PATH`. Run them as printed. The pin file does not exist yet: `ad-mcp repin-tools database` writes it, and this command pins nothing, starts no server and calls no model. The config holds absolute paths to this checkout and its Python, so write a new folder if the checkout moves.

When it refuses, it prints `ad-mcp: write-trial-folder: <reason>`, prints no setting and exits 2. `output_inside_repository` (symlinks and relative paths resolved first) and `output_exists` (anything is already at that path) write nothing. `output_unwritable` means a write failed: the command deletes nothing, so the folder may be left incomplete; use another path.

## Running the Code Mode arm of a task file

`ad-mcp run-code-arm` asks a model for one program per task of a real-upstream task file, saves it, runs it on Monty through the `ad-mcp run-attended-code` path under every check listed in "Executors and trust", and takes the value the program returns as the task's answer. A program can reach only its own task's upstream. When a tool declares an output schema, the model is shown it beside the tool's input schema, as the server declares it, here and in the Code Mode arm of `ad-mcp run-two-arm-trial`; it describes `structuredContent` of a successful call. A tool that declares none is offered without one. When a successful call returns no structured result and its only content item is text that is valid JSON, every program, this arm's and a kept one alike, finds the parsed value in `structuredContent`; the text stays in `content`, and a direct tool call is unchanged.

<!-- code-arm:command -->
```
uv run ad-mcp run-code-arm "$HOME/ad-mcp-comparison/seed-1/tasks.json" --non-production --cap 30 --model MODEL_ID --out "$HOME/ad-mcp-comparison/code-arm-1"
```

`--out` is a new directory outside the repository. It gets:

- `answers.json` and `report.json`, in the form `ad-mcp run-direct-arm` writes, with one more task status, `program_failed`;
- `programs/`, every program that was started, and `programs.json`, one row per program asked for: its task, attempt, file, code hash, outcome, error type and kept name;
- `record.jsonl`, the execution record, which keeps no argument or result value.

`--cap` is required and counts every model call of the whole run, retries and failures included. A task gets at most 3 programs. Only a failed program is retried, and the model is told only its error type and, when the sandbox names one, the line of the program where it failed and, when the interpreter itself raised a recognised wrong-shape error, the built-in kinds of the values involved (for example that a list was indexed with str); a returned answer is never retried, right or wrong, and a failed model call is not retried. A finished program is in `programs/` and is also kept under `$HOME/ad-mcp-kept`, matched through its `kept_name` in `programs.json`. The command exits 0 when every task is answered, 1 when any is not, and 2 on a refusal or a run that had to stop. `ad-mcp run-attended-code`, `ad-mcp run-submitted-code` and `ad-mcp run-session-code` report the same line beside the error type, and never those kinds, the error message or source text.

The command does not score the answers. Score them afterwards:

<!-- code-arm:score:command -->
```
uv run ad-mcp check-real-upstream-tasks "$HOME/ad-mcp-comparison/seed-1/tasks.json" --answers "$HOME/ad-mcp-comparison/code-arm-1/answers.json"
```

Stated plainly: `--non-production` is the operator's statement that the configured server is a test server, not production; without it the command refuses `non_production_not_stated`, and nothing verifies it. Do not mark a metered upstream allowed for code runs; nothing in the code checks that.

## Running both arms under one cap, with the verdict

`ad-mcp run-two-arm-trial` runs a real-upstream task file through both arms, scores the answers and gives the verdict. It goes task by task: each task runs in the direct arm, then in the Code Mode arm, before the next task starts.

<!-- two-arm-trial:command -->
```
uv run ad-mcp run-two-arm-trial "$HOME/ad-mcp-comparison/seed-1/tasks.json" --non-production --cap 200 --model MODEL_ID --out "$HOME/ad-mcp-comparison/trial-1"
```

`--cap` is required, a whole number from 1 to 200, and counts every model call of both arms together, retries and failures included. A missing or other value is refused `cap_invalid` before any model call. The cap bounds one run only. Nothing in the code tracks calls across runs of this command.

The command prints one JSON line per arm and task, with a `result` of `correct`, `wrong` or `unfinished`, then the two-arm report with its `verdict`, decided by the same rule as `ad-mcp cs-compare-verdict`:

- a task whose programs all failed is finished and `wrong`;
- a task stopped by the cap or by a failed model call, or with no token count, is `unfinished` and is not compared;
- when the cap stops the run, the report's `stopped_at_cap` is `true` and the command prints `cap_reached` on stderr.

`--out` is a new directory outside the repository. It gets `report.json`, the printed report with the result lines under `results`, and one directory per arm, `direct/` and `code_mode/`, each holding that arm's own files.

The command exits 0 when every task finished in both arms, whatever the verdict, 1 when any did not, and 2 on a refusal or a run that had to stop. A run that had to stop gives no verdict; each arm's `report.json` keeps the model calls it spent.

What the Code Mode arm section above says about `--non-production`, and about the policies that nothing verifies, holds here too.

## The read-only trial, step by step

Run these seven steps in order to try a real MCP server without enabling writes. The example server is a database MCP server holding the invented database, in the non-production test setup of `CONTRIBUTING.md` rule 11. Leave `AD_MCP_WRITES_ENABLED` unset for the whole trial.

To try it with the bundled server instead of your own, run `ad-mcp write-trial-folder` ("Writing a ready read-only trial folder") and the two lines it prints. That replaces writing the config in step 1 and all of step 2; use the new folder's `tasks.json` in the later steps.

What read-only means here: the comparison offers the model only pinned tools that your config declares `"read_only": true`, and it forwards no call to any other tool. Nothing checks that a tool declared read-only does not write, so also give the server a database account that can only read.

| Step | Contacts the server | Contacts a model |
| --- | --- | --- |
| 1. First look and pin | yes, lists tools and calls none | no |
| 2. Invented database | no | no |
| 3. Check the task file | no | no |
| 4. One model step | no | yes, unless the model is `dry-run` |
| 5. Two-arm comparison | yes | yes |
| 6. Judge the comparison | no | no |
| 7. Read the record | no | no |

### Step 1. Look at the server's tools

Write the config file outside the repository. Replace the command, and replace `query` with the name of your server's read tool:

<!-- read-only-trial:config -->
```
{
  "servers": {
    "database": {
      "transport": "stdio",
      "command": "/ABSOLUTE/PATH/TO/your-database-mcp-server",
      "args": [],
      "tools": {"query": {"read_only": true}},
      "code_runs_allowed": true
    }
  }
}
```

Export `AD_MCP_EXTERNAL_SERVER_CONFIG` and `AD_MCP_TOOL_PIN_PATH` as in "Connecting a custom MCP server", then list the tools:

<!-- read-only-trial:look:command -->
```
uv run ad-mcp list-upstream-tools
```

Expect one line per tool. Before the first pin, the read tool shows `read_only=true read_only_source=config admission=discovered_pin_mismatch`. Read the list, then accept it:

<!-- read-only-trial:pin:command -->
```
uv run ad-mcp repin-tools database
```

Expect one JSON line with `accepted` and `"upstream": "database"`. List the tools again: the read tool now shows `admission=admitted`, and a tool that is not read-only shows `admission=discovered_not_read_only`.

### Step 2. Write the invented database

<!-- read-only-trial:database:command -->
```
uv run ad-mcp write-invented-database --seed 1 --out "$HOME/ad-mcp-comparison/seed-1"
```

Expect no output and two new files, `database.sql` and `tasks.json`. Load `database.sql` into the server's database with that database's own tool; ad-mcp does not load it. A folder that already holds either file is refused `output_exists`.

### Step 3. Check the task file

<!-- read-only-trial:check-tasks:command -->
```
uv run ad-mcp check-real-upstream-tasks "$HOME/ad-mcp-comparison/seed-1/tasks.json"
```

Expect exit 0 and one line per task, eight for this file. `result` is `null` because no answer was given. The first line is:

<!-- read-only-trial:check-tasks:output -->
```
{"result": null, "task": "top-depot-by-quantity", "upstream": "database"}
```

A refusal prints `ad-mcp: check-real-upstream-tasks: <reason>` and exits 2. The reason `real_task_upstream_not_code_runs_allowed` means the config does not declare `database` with `code_runs_allowed` `true`.

### Step 4. Ask a model for one step

Save a JSON list of MCP tool objects as `$HOME/ad-mcp-comparison/tools.json`:

<!-- read-only-trial:tools-file -->
```
[
  {
    "name": "query",
    "description": "Run one read-only SQL query.",
    "inputSchema": {
      "type": "object",
      "properties": {"sql": {"type": "string"}},
      "required": ["sql"]
    }
  }
]
```

Try the command first with `dry-run`, which calls no model:

<!-- read-only-trial:model-step:command -->
```
uv run ad-mcp model-step --model dry-run --tools "$HOME/ad-mcp-comparison/tools.json" --request "How many depots are there?"
```

It prints exactly:

<!-- read-only-trial:model-step:output -->
```
{"answer": null, "kind": "answer", "usage": {"cache_creation_input_tokens": null, "cache_read_input_tokens": null, "input_tokens": null, "output_tokens": null}}
```

With a model id in place of `dry-run`, it makes one model call through the local `claude` command. Expect one JSON line whose `kind` is `tool_call`, with `tool` and `arguments`, or `answer`. It never sends the tool call and writes no record. Count each such call against the approved 200 yourself. A failed model call prints `ad-mcp: model-step: <outcome>` and exits 1.

### Step 5. Run the two-arm comparison

<!-- read-only-trial:compare:command -->
```
uv run ad-mcp run-two-arm-trial "$HOME/ad-mcp-comparison/seed-1/tasks.json" --non-production --cap 200 --model MODEL_ID --out "$HOME/ad-mcp-comparison/trial-1"
```

Lower `--cap` by the model calls already spent. Expect one line per arm and task, then the report line with its `verdict`. The refusal `no_admitted_tools` means step 1 left no pinned tool that the config declares read-only. "Running both arms under one cap, with the verdict" gives the cap, the exit codes and the output files.

### Step 6. Judge the comparison

Step 5 already judged it. The `verdict` in `trial-1/report.json` covers only the tasks finished in both arms:

- `pass`: Code Mode has at least as many correct answers and at most half the input tokens;
- `fail`: it does not;
- `no_compared_tasks`: no task finished in both arms.

When `partial` is `true`, a task was left out or the cap stopped the run. To check one arm's answers again, with no model call:

<!-- read-only-trial:score:command -->
```
uv run ad-mcp check-real-upstream-tasks "$HOME/ad-mcp-comparison/seed-1/tasks.json" --answers "$HOME/ad-mcp-comparison/trial-1/direct/answers.json"
```

Expect a `result` of `pass`, `fail` or `missing` per task, and exit 1 unless every task passes. Use `trial-1/code_mode/answers.json` for the other arm.

`ad-mcp cs-compare-verdict` applies the same rule to the reports of two separate `ad-mcp cs-compare` runs, one with `--arm direct` and one with `--arm code`. Those runs use the invented customer-service tools and no real server. It refuses this trial's reports `arm_report_invalid`. For two such runs:

<!-- read-only-trial:verdict:command -->
```
uv run ad-mcp cs-compare-verdict "$HOME/ad-mcp-comparison/cs-direct-1/report.json" "$HOME/ad-mcp-comparison/cs-code-1/report.json" --cap 60 --out "$HOME/ad-mcp-comparison/cs-verdict-1.json"
```

Expect one line such as `{"verdict": "pass"}`, and the full report in the `--out` file. `--cap` is from 1 to 60 and covers both runs together.

### Step 7. Read the record the run must leave

Everything the trial leaves stays outside the repository. Keep these files under `$HOME/ad-mcp-comparison/trial-1`:

- `report.json`: the cap, the model calls, one result per arm and task, and the verdict;
- `code_mode/record.jsonl`: for each program that ran, one `attempt` event with `code_origin` `model_written` and one `result` event, plus one `tool_call` event per forwarded call;
- `direct/record.jsonl`: one `tool_call` event per forwarded call, and one `result_masked` event per kind of personal data masked in a result. The file is absent when the direct arm made no tool call.

Both records are value-free: they hold no argument and no result value. The `answers.json` in each arm's folder does hold the answers, and `code_mode/programs/` holds the code the model wrote. Count a record's events by kind:

<!-- read-only-trial:record:command -->
```
uv run python -c "import collections, json; print(dict(collections.Counter(json.loads(line)['kind'] for line in open('$HOME/ad-mcp-comparison/trial-1/code_mode/record.jsonl'))))"
```

Do the same for `direct/record.jsonl`. Neither may show `upstream_write_forwarded`, the event written before ad-mcp forwards a write. Its absence shows that ad-mcp forwarded no call to a tool it treats as a write, not that the server wrote nothing. When you no longer need a record, erase it with `ad-mcp erase-records`.
