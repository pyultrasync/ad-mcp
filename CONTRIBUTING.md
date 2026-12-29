# Contributing to ad-mcp

ad-mcp is a prototype. It is a gateway that keeps a library of small programs over MCP tools and
runs them through Code Mode. Every tool and record in this repository is invented. Read
[README.md](README.md) for what it does and [SECURITY.md](SECURITY.md) for what it does not
protect against.

## The checks

A change is ready when exactly these three commands pass:

```
uv sync --frozen
uv run ruff check . --no-cache
uv run pytest -q
```

`.github/workflows/ci.yml` runs the same three, and `tests/test_setup_doc.py` keeps
[docs/SETUP.md](docs/SETUP.md) in step with them.

## Rules every change keeps

1. **Tools are reached only through the gateway.** Operation code never holds a tool object or a
   credential. It holds a proxy, and every call goes through `gateway.Gateway.call`. This holds
   only against code that does not try to get around it.
2. **Only the ad-mcp process holds an upstream credential.** Generated code, the execution record
   and the client never hold one. The executor's child process and a stdio upstream child get a
   reduced environment that leaves out the parent's secrets (`upstream_session._child_env`).
3. **Every refusal is a typed event.** A refused call raises a typed `Refused` and is recorded as a
   `refusal` event with its reason.
4. **Counts come only from typed events.** Every count is read from the append-only record
   (`src/ad_mcp/record.py`, checked against `src/ad_mcp/schemas/event.schema.json`), never from
   parsing text.
5. **The contract and the record name no foundation.** The operation and event schemas name no MCP
   SDK, sandbox or language, so changing one does not invalidate a stored operation or event.
6. **No model identifiers in committed files.** Provenance fields carry opaque references.
7. **Hermetic tests.** No network, device or external service; the suite runs the same in a fresh
   clone.
8. **Invented data only.** Every tool, fixture, customer and invoice is made up. A fixture may
   instead be verbatim public specification text, in a folder that names its source, version and
   licence.
9. **New behaviour ships on, with tests.** A setting that is off by default is kept only for a
   change that spends money or quota, publishes outward or deletes irreversibly, with a test that
   proves it does nothing until switched on.
10. **Changes land by pull request.**
11. **Model-written code runs only on the Monty executor.** The runner refuses an operation whose
    `trust_tier` is `generated_unreviewed` (`model_written_code`) on the process and container
    executors. On Monty it runs against the invented tools when `monty_runs_generated_unreviewed`
    is on (off by default).

    It reaches a configured upstream only through `ad-mcp run-attended-code` or the served
    `run_kept_program` tool, where every call first passes `upstream_code_run_gate.decide_call`:
    - the upstream is declared allowed for code runs;
    - the tool is in the list derived from the code and is declared read-only in the config;
    - the tool matches its pin;
    - writes are judged off;
    - the run makes at most 50 calls.

    Every other entry joined to a configured upstream is refused (`model_code_upstream_joined`).
    Writes, deletes and publishing stay refused on every path.

## What is not enforced yet

- **Model-written code is kept out only by a label and a default-off setting.** The executors and
  the gateway are not tested here against code written to defeat them. The upstream gate does not
  check that a tool declared read-only does not write, or which server stands behind a config name.
- **Gateway-only tool access** holds only against code that does not try to bypass it.
- **Network and filesystem confinement** of the executor's child process are not provided; see the
  docstring of `src/ad_mcp/executor.py`.
- **Memory containment on macOS**: `RLIMIT_AS` is enforced on Linux only (`src/ad_mcp/_child.py`).
  The Monty worker has only Monty's own language-level limits.
- **Killing every descendant**: a descendant that leaves the child's process group outlives the
  wall-clock limit (`tests/test_executor_containment.py`).
- **A real policy decision point.** No policy decision point exists; each enforcement point decides
  by fixed rules for the single local caller.
  - PEP-3 is `gateway.pep_execute`.
  - PEP-4 is `gateway.pep_tool_call`, with its parts `gateway.pep_write_setting`,
    `gateway.pep_account_binding`, `gateway.pep_record_ownership` and
    `gateway.pep_response_attribution`.
  - PEP-2 is `store._visible_to`.
  - PEP-5 is the manual `promotion.promote`.
  - PEP-1 (ingress) has no function.

  `tests/test_contributing_enforcement_points_doc.py` holds this list to the code.
- **Account binding**:
  - it is optional and is set only by `--account-binding` on `run-example`, `run-operation`,
    `run-submitted-code` and `demo`;
  - the serving commands are unbound;
  - only each record's top-level owner field is checked;
  - another account's record and a missing one look the same, but their timing is not made the same.
- **Real consent to a write.** Every write tool is refused while `AD_MCP_WRITES_ENABLED` is off.
  - With it on, a call to an invented write tool of the `customer_service` example also needs a
    single-use consent grant for that tool and those arguments, issued through
    `Gateway.issue_consent_grant`. A refund is granted only for a quote the backend minted.
  - The only command that issues a grant is `ad-mcp cs-compare`, at its scripted user's consent
    point. No person is asked.
  - A write discovered on a configured upstream is forwarded with only the MCP client's own
    approval prompt as consent, which nothing here verifies.
- **The data-flow check** (`AD_MCP_DATA_FLOW_CHECK`) is a lint, not a defence. With the shipped
  catalog it watches values from only two invented multi-account tools.

## Where things live

- `src/ad_mcp/gateway.py`: the tool gateway and its enforcement points.
- `src/ad_mcp/account_scope.py`: the account-binding and write-ownership declarations.
- `src/ad_mcp/synthetic_tools.py`, `src/ad_mcp/fixtures/ledger.json`: the invented `ledger` server and its data.
- `src/ad_mcp/customer_service_tools.py`, `src/ad_mcp/fixtures/customer_service/`: the invented customer-service example, with read tools and write tools the gateway refuses unless writes are on.
- `src/ad_mcp/catalog.py`: each tool's effect class.
- `src/ad_mcp/contract.py`, `src/ad_mcp/schemas/`: the operation contract and event schemas.
- `src/ad_mcp/record.py`: the append-only record.
- `src/ad_mcp/executor.py`, `src/ad_mcp/_child.py`, `src/ad_mcp/monty_executor.py`: the executors.
- `src/ad_mcp/runner.py`: runs one task and writes its events.
- `src/ad_mcp/kept_programs.py`: search, describe and run of kept programs.
- `src/ad_mcp/mcp_server.py`, `src/ad_mcp/http_face.py`: the stdio and local HTTP servers.
- `src/ad_mcp/upstream_session.py`, `src/ad_mcp/http_transport.py`, `src/ad_mcp/external_config.py`: configured upstreams.
- `src/ad_mcp/cli.py`: the `ad-mcp` command.
- `examples/operations/`: the worked example operation.
- `tests/`: the hermetic suite.
