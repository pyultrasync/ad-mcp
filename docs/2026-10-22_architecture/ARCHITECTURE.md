# Architecture: component map and thin v0

Status: DRAFT 2026-10-22. The map names every component the full system needs. The v0 column says what exists in this repository now, current to pull request #47; everything else is a seam or a later stage.

## Component map

```
caller (model client)
   |
[1 caller interface]--PEP-1-->[2 identity and policy (deferred PDP)]
   |
   +--search/describe--PEP-2-->[3 catalog and retrieval]---reads--->[4 operation store]
   |                                                                     ^
   +--register/promote--PEP-5-->[5 contract validator]--writes----------+
   |                                   |
   +--execute code or operation--PEP-3-->[6 sandbox executor]
                                          |  (no credentials, limits, cancellation)
                                          | tool requests over a pipe only
                                          v
                               [7 tool gateway]--PEP-4--> [8 upstream connectors]--> MCP servers
                                  | holds credentials via [9 credential store]
                                  v
                           [10 execution record (append-only events)]
                                  |
             [11 evaluation harness]   [12 maintenance agent (deferred)]   [13 promotion console]
```

| # | Component | Responsibility | v0 in this repository |
|---|---|---|---|
| 1 | Caller interface | Serve the model: search tools and operations, describe one, execute code, execute an operation. Also exposed as an MCP server. | CLI commands `ad-mcp run-example`, `ad-mcp list-operations`, `ad-mcp promote-operation` and `ad-mcp serve-stdio` (`src/ad_mcp/cli.py`); the MCP stdio server face serves the synthetic tools, every call through `Gateway.call` (`src/ad_mcp/mcp_server.py`, pull request #24) |
| 2 | Identity and policy | Authenticate callers, decide permissions (see `docs/2026-10-22_authz-workstream/AUTHZ.md`) | no policy decision point, and no enforcement point asks who the caller is. PEP-1: no decision function; each command passes a fixed caller string (`local`, or `demo` for `ad-mcp demo`) that is recorded on its events. PEP-2: `store._visible_to`, a true-or-false rule: promoted, or this session's own. PEP-3: `gateway.pep_execute` returns a typed `Decision` and refuses past the capability's deadline (`deadline_passed`), checked by the runner at the start of every attempt and by the gateway before each `external/` call. PEP-4: the functions `gateway.pep_tool_call` (deadline, capability, catalog, effect class, schema hash), `pep_write_setting` and, only with an account binding, `pep_account_binding`, `pep_record_ownership` and `pep_response_attribution`, each returning a typed `Decision`; plus the consent-grant check on calls to tools that are not read-only; for `external/` tools `external_admission.admit` takes the place of `pep_tool_call`; the gateway also caps call count and result size. PEP-5: no decision function; manual promotion only (`ad-mcp promote-operation`, `src/ad_mcp/promotion.py`) |
| 3 | Catalog and retrieval | List raw tools with schema hashes and effect classes; retrieve operations for a request | catalog built from the synthetic server; operation listing by exact name or by a case-insensitive word in the name or summary (`store.find`, `ad-mcp list-operations`, pull request #17); a lexical stand-in retriever in the proof-of-concept harness only (`poc/lexical_retriever.py`, #31); no embedding retrieval |
| 4 | Operation store | Hold operations with contracts, versions, visibility, provenance | JSON files on disk |
| 5 | Contract validator | Static and behavioural validation (CONTRACT.md) | static checks (`contract.validate`, steps 1 to 6; the promotion-event rule only when `events=` is passed) plus example runs (`contract.validate_behaviour`) |
| 6 | Sandbox executor | Run model-written code with no credentials, mediated tool access, time and memory limits, cancellation, cleanup | separate process (`-I -S`, empty environment, fresh temporary directory, own process group) with a wall-clock limit, cancellation and a pipe to the gateway; CPU and memory limits on Linux only; network confinement, filesystem confinement and the macOS memory limit NOT enforced (see shortlist); plus the opt-in Monty executor (`src/ad_mcp/monty_executor.py`, pull request #11; the only executor that may run `generated_unreviewed` code, under CONTRIBUTING.md rule 11) and the opt-in container executor (`src/ad_mcp/container_executor.py`, #7), both default off |
| 7 | Tool gateway | The only intended path to tools: per-execution capability from declared dependencies, schema-hash check, effect class from its own catalog, result-size and call-count caps, recording | yes |
| 8 | Upstream connectors | Talk to MCP servers (stdio, HTTP), recorded replay for tests | in-process synthetic servers (`ledger`, `customer_service`) called by the gateway directly; a real MCP client over Streamable HTTP (`src/ad_mcp/http_transport.py`, official `mcp` SDK, no policy inside it) used by `ad-mcp pin-entries` and `ad-mcp run-operation` for one configured external server, only once the config named by `AD_MCP_EXTERNAL_SERVER_CONFIG` is loaded; `run-operation` hands it to the gateway as an `ExternalServer`, whose `external/` calls go through `Gateway.call` and `src/ad_mcp/external_admission.py` and run on Monty only; a real MCP client over stdio to the synthetic server child (`src/ad_mcp/stdio_transport.py`), used by `ad-mcp run-example --stdio-transport` and `ad-mcp demo` |
| 9 | Credential store | Upstream credentials, never visible to the executor | no store: the external server's credential is named by an `env` or `file` reference (a file must sit outside the repository) in the config `AD_MCP_EXTERNAL_SERVER_CONFIG` names, and `src/ad_mcp/external_config.py` resolves it into a redacted `Secret` (never in an error message, a repr or `dump()`); `ad-mcp run-operation` and `ad-mcp pin-entries` reveal it to open the HTTP session, which keeps it as the `Authorization` bearer header, so it is held outside the gateway too; the gateway's `ExternalServer` also holds the `Secret`, and the gateway refuses a result containing it verbatim (`result_contains_credential`); the record, the executor's child and operation code never receive it; the synthetic tools need none; the executor-side check that no secret is visible exists |
| 10 | Execution record | Append-only typed events: demand, attempt (with attempt_kind first, retry or reask), tool_call, reuse_hit, generation, promotion, refusal, incident, result (the one list in EXPERIMENT.md section 6). Correctness lives in a separate ground-truth record written by the harness (EXPERIMENT.md section 7) | JSON lines validated against `src/ad_mcp/schemas/event.schema.json`; attempt events carry the optional `executor` (#19) and `code_origin` fields |
| 11 | Evaluation harness | Conditions A, B, C, C+v, D (and E if included), task stream, checkers, ground-truth record, the study-only mechanical promotion rule (EXPERIMENT.md section 8), paired replays | built as a proof of concept under `poc/`, not the pre-registered Stage 3.5 demonstrator: `poc/scale_harness.py` runs conditions A, B, C, C+v and D (`poc/condition_d.py`) over parameterised task families with per-family checkers, a seeded task stream, a separate ground-truth record (`ground_truth.jsonl`, #45), proof-of-concept session-boundary promotion (#37) and independent replays (#44); `poc/scale_summarize.py` summarises runs. Condition E is not built; only A, B and C have been measured in a recorded run |
| 12 | Maintenance agent | Clustering, consolidation, versioning, retirement from evidence | not built; seam is the event schema and the promotion event |
| 13 | Promotion console | Manual promotion with evidence | built as a CLI command, with no separate console: `ad-mcp promote-operation` (`src/ad_mcp/promotion.py`, pull request #18) promotes one session-private operation for a named owner and records a `promotion` event |

## Request flow for one execution (v0)

1. Caller asks to run operation `name@version` with `args`.
2. PEP-3 (`gateway.pep_execute`) refuses an attempt once the capability's deadline has passed; it makes no per-caller decision. Store loads the operation; validator checks hash, dependency hashes and input schema.
3. Gateway issues a capability for this execution: the set of declared dependency tools, the allowed effect classes, a deadline.
4. Executor starts a child process with an empty environment, sends the code and args, and serves tool requests from the child by forwarding them to the gateway. The child never holds a tool object or credential, only a proxy that writes requests to its pipe.
5. Gateway checks each request against the capability (PEP-4), calls the connector, records the call, returns the result.
6. On finish, timeout or cancellation the executor kills the child and its process group and records the outcome. Output is validated against the output schema.
7. Every step writes events to the execution record with the caller, session, operation record identity, provenance reference, timings and outcome.

## Fixed now

- Protocol-level cancellation in MCP is best effort (https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/cancellation.md), so hard cancellation of generated code is the executor's job: it kills the whole process group and records the outcome.
- The MCP revision targeted is 2026-07-28: stateless requests, and any state that spans calls travels as explicit handles in tool arguments, which the gateway treats like any other argument.

- The contract and the event record are independent of SDK, sandbox and language.
- Tools are reached only through the gateway by design. The v0 executor enforces this only against code that does not try to bypass it: generated code cannot import the project package or site-packages and holds no tool object, but without network and filesystem confinement it could still open sockets or read files. The production sandbox must close that gap before the demonstrator runs model-written code.
- Model identifiers never appear in shared records; an opaque provenance reference does.

## Deferred, with the stage that decides it

- Upstream connectors: the MCP client connectors are built (component 8: Streamable HTTP for one configured external server, stdio to the synthetic server). The MCP server face of the caller interface is built (pull request #24).
- Sandbox for the demonstrator: the provisional pick (Monty, with the container option as backstop). The opt-in Monty executor is checked by `tests/test_monty_sandbox_boundary.py`; the v0 process executor is still the default stand-in, and its own checks do not count as the floor check on the pick. Final sandbox selection: after the demonstrator verdict.
- The process and container executors run only developer-written code; model-written code runs only under the narrow, default-off Monty exception stated in CONTRIBUTING.md rule 11.
- Model changes: a change of any model identifier starts a new session and run (EXPERIMENT.md section 8); the opaque provenance reference changes with it.
- Similarity retrieval in the product store: Stage 3.5. Listing by exact name or by word is built (`store.find`), and the proof-of-concept harness has a lexical stand-in retriever (`poc/lexical_retriever.py`); the registered embedding retriever is not built.
- Policy decision point: authorization workstream.
- Maintenance: Stage 6.
