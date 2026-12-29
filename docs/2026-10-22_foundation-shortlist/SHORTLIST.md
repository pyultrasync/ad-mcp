# Foundation shortlist (time-boxed, provisional)

Status: DRAFT 2026-10-22. Time box: one research pass on 2026-10-22, about an hour; the arXiv search was partly rate-limited, so the prior-art search is not exhaustive. Sources were read on 2026-10-22; versions are the ones published that day. Picks are provisional and chosen for spike speed. The operation contract (JSON Schema 2020-12) and the execution record (JSON events) do not depend on any pick, so a swap does not invalidate stored operations or data.

Markers: **vendor claim** is a number published by the party that ships the thing, with no independent replication found. **GAP** is something not verified in the time box.

## Facts the picks rest on

- MCP specification, current revision 2026-07-28 (https://modelcontextprotocol.io/specification/2026-07-28). Relevant changes from 2025-11-25: the protocol is stateless (no `initialize`, no protocol sessions; cross-call state uses server-minted handles), `tools/list` results carry `ttlMs` and `cacheScope`, `inputSchema` and `outputSchema` accept any JSON Schema 2020-12 keyword (changelog: https://modelcontextprotocol.io/specification/2026-07-28/changelog.md).
- Tool names are unique per server only; an aggregating client or proxy should disambiguate, for example with a server prefix, and this design uses a server prefix (https://modelcontextprotocol.io/specification/2026-07-28/server/tools.md). The contract's `<server>/<tool>` form follows this.
- Tool annotations must be considered untrusted unless they come from trusted servers (same page). This design never trusts them: the gateway catalog owns effect classes.
- Authorization: a protected MCP server is an OAuth 2.1 resource server, clients must send audience-bound tokens (RFC 8707), and token passthrough is forbidden; stdio implementations take credentials from the environment instead (https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization.md).
- Code Mode as published: MCP tool schemas become a typed API, the model writes code that runs in an isolate whose only way out is bindings back to a supervisor holding the tokens (https://blog.cloudflare.com/code-mode/). The same idea with discovery as a file tree or a `search_tools` tool and a claimed reduction from 150,000 to 2,000 tokens in one illustrative scenario (vendor claim; https://www.anthropic.com/engineering/code-execution-with-mcp).
- No published comparison of fresh Code Mode snippets against a naive snippet cache and a contract-bearing library under paired conditions was found.

## Containment floor (required of any sandbox before the demonstrator runs model-written code)

| Id | Requirement |
|---|---|
| F1 | the sandbox holds no secrets |
| F2 | every tool call goes through the gateway |
| F3 | network access is blocked or limited to a grant |
| F4 | filesystem access is blocked or limited to a grant |
| F5 | a wall-clock time limit is enforced |
| F6 | a memory limit is enforced |
| F7 | cancellation stops the run and cleans up |

## S1. MCP SDK

| Candidate | For | Against | Swap cost |
|---|---|---|---|
| **Python `mcp` 2.3.0** (MIT) | in-memory client for hermetic tests; server handler cancellation; local Python 3.11 and uv present | v2 line is about three months old; argument validation needs `jsonschema` | low: only the gateway adapter and test fixtures touch the SDK |
| TypeScript `@modelcontextprotocol/server` and `client` 2.3.1 (Apache-2.0) | in-process testing through `handler.fetch`; same language as isolate sandboxes | about three months old; the published Code Mode library still targets v1 | low to medium |
| TypeScript `@modelcontextprotocol/sdk` 1.32.1 | needed only to adopt the published Code Mode library unchanged | legacy line with a limited support window | medium |

Provisional pick: Python `mcp` 2.3.0. Counter-view: the TypeScript v2 SDK puts host, generated code and the published Code Mode library in one ecosystem, which is better if the sandbox pick moves to an isolate.

## S2. Code Mode approach

| Candidate | For | Against | Swap cost |
|---|---|---|---|
| **Own thin host: `search`, `describe`, `execute` over typed stubs generated from MCP schemas, operations listed in the same search** | the shape both published designs converged on; the search surface is where conditions C and D differ, so owning it keeps the comparison clean; no experimental dependency | stub generation and search must be written (a few hundred lines) | low |
| `@cloudflare/codemode` 0.5.5 with a custom executor | ready-made type generation, search and saved snippets | marked experimental; targets MCP TypeScript SDK v1; an outside library would define part of the control | medium |
| Hosted programmatic tool calling from a model vendor | no local sandbox | hosted only, so not hermetic; ties every condition to one vendor API | high for the experiment |

Provisional pick: own thin host, with a file-tree discovery surface kept as a cheap alternative.

## S3. Sandbox

| Candidate | F1 | F2 | F3 | F4 | F5 | F6 | F7 | Notes |
|---|---|---|---|---|---|---|---|---|
| **Monty 1.2.0** (Python subset interpreter, https://pydantic.dev/docs/monty/concepts/security/) | yes on paper: no environment access exists | yes: only host functions | yes: no network exists | yes: none unless mounted | yes | partial: allocator budget, not process memory; an OS backstop is advised (https://pydantic.dev/docs/monty/concepts/resource-limits/) | yes on timeout; GAP: external cancel API not confirmed | language-level isolation, worker process; startup claim is a vendor claim; no independent security review found (GAP) |
| **Docker container**: `--network none`, read-only root, no mounts, default seccomp, `--memory`, `--cpus`, pids limit, empty environment, tool calls over stdin and stdout only (https://docs.docker.com/engine/security/seccomp/, https://docs.docker.com/engine/containers/resource_constraints/) | yes if nothing is passed in | yes if the pipe is the only channel | yes | yes | yes, host-side kill | yes (cgroup) | yes | the only OS-level boundary available locally; full CPython; startup not measured here |
| workerd with Worker Loader (TypeScript) | yes | yes | yes | yes | yes | GAP locally | GAP locally | its maintainers state it is not a hardened sandbox on its own |
| QuickJS compiled to WebAssembly (TypeScript after transpile) | yes | yes | yes | yes | yes | yes | yes | in-process; GAP: no security statement found |

Ruled out for model-written code by their own documentation: Node `vm`, the Node permission model, and Pyodide used alone.

Swap cost: low if the executor interface stays "code in; result, error and logs out; tool calls as host requests", which both Monty and the container option fit; the containment checks must be re-run on any swap.

Provisional pick: Monty for generated code, with the Docker option as the documented backstop if the memory gap matters or if Monty's language subset shows up as a confound between conditions. The gateway, not the sandbox, enforces dependency scoping and effect class, so an interpreter bug does not by itself widen tool access.

**The v0 executor in this repository is neither of these.** It is a CPython child process (`-I -S`, empty environment, fresh temporary directory, own process group) with a wall-clock limit, cancellation, and CPU and memory limits on Linux. Against the floor it meets F1 for the environment only (not for files on disk), F2 only for code that does not bypass it, F5 only while no tool call is in flight (between tool calls the executor function returns within its time limit, even if a descendant has placed itself outside the child's own process group and kept the child's pipes open; a slow call to a synthetic tool can run past the deadline, while an upstream tool call over stdio or HTTP ends at the capability deadline), F6 on Linux only, F7 for the child's own process group, and does NOT meet F3 or F4. The kill behind F5 and F7 only reaches that process group: a descendant that escapes it (for example by starting its own session) is not killed and can keep running past the limit, as `tests/test_executor_containment.py`'s double-fork test shows. While such a descendant holds the child's pipes open, the run keeps its reader threads and pipe descriptors until that descendant exits. It exists to prove the round trip and the record, and it keeps the executor interface (code in; result, error and logs out; tool calls as host requests) that both shortlisted sandboxes fit.

## S4. Language

| Candidate | For | Against |
|---|---|---|
| **Python host and Python generated code** | the most published evidence for code-as-action is in Python (CodeAct, ICML 2024, arXiv 2402.01030: up to 20 percent higher success than JSON or text actions across 17 models); Tier 1 SDK; JSON Schema 2020-12 validation available | the fast sandbox is a subset; full Python needs a container |
| TypeScript host and generated code | the published Code Mode design and library; several in-process engines | the engines carry maintainer warnings or are not hardened; no TypeScript accuracy evidence was found (the only published figure is a token claim) |
| Python host, TypeScript generated code | tests the TypeScript hypothesis while keeping Python tooling | two runtimes; only as the cheap second-language comparison |

Swap cost: medium. Contracts and records are language-neutral, but stored operation code, stub generation and the executor's child bootstrap are per language; switching means regenerating stubs and re-generating or porting stored operations.

Counter-view: TypeScript is where the shipped Code Mode work is. A Python condition B is not the published Code Mode design, so a null result for D against B could be blamed on the language of the control. If the demonstrator's aim includes replicating the strongest public baseline for B, TypeScript in workerd or QuickJS is the more faithful control. This risk to the validity of condition B is recorded and is one reason the cheap second-language comparison stays on the list.

Provisional pick: Python for both. This is chosen on containment and spike cost, not because the delivery pipeline's readiness check currently proves Python only. No head-to-head comparison of Python and TypeScript for model-written tool-calling code was found (GAP); generation accuracy is measured in the demonstrator, with failures from unsupported subset constructs logged as their own error kind.

## Toolchain checks on this machine (2026-10-22)

| Tool | Present | Checked how |
|---|---|---|
| Python 3.11, uv | yes | version commands |
| Node 26, npm | yes | version commands |
| Docker | yes (daemon in a Linux VM) | version command; containment not exercised |
| Deno, Bun | no | not installed |
| Monty | not installed | not exercised; all Monty properties above are from its documentation |
| workerd, QuickJS-wasm | not installed | not exercised |
| Readiness check of the delivery pipeline | covers Python repositories only | its own header text ("Scope: python repositories. A repository with no python project ... is reported NOT PROVEN"); a TypeScript seed would be reported NOT PROVEN |

## Requirements traced to demonstrator needs

| Requirement | Demonstrator need |
|---|---|
| MCP SDK with an in-memory client | hermetic, repeatable runs of every condition against the same tools |
| Own search, describe and execute surface | conditions C, C+v and D differ only in what is indexed, so the retrieval surface must be under control |
| JSON Schema 2020-12 contracts | typed inputs, outputs and errors validated the same way in every condition |
| Sandbox meeting F1 to F7 | model-written code in B, C, C+v and D runs without widening tool access; containment incidents are detectable |
| Gateway-owned effect classes and capabilities | safety does not depend on the sandbox or on untrusted annotations |
| Language with code-generation evidence and a local sandbox | generation error is measurable and not dominated by sandbox limitations |

## Deferred to the survey after the demonstrator

1. Build, extend or wrap against the published Code Mode library once its status settles.
2. Licence review of the final picks, per file at adoption.
3. Measured startup and teardown on this machine for Monty, Docker and workerd.
4. TypeScript against Python on generation accuracy, measured in the demonstrator.
5. Which components need a model and which can be deterministic (search ranking, stub generation, validation, promotion checks).
6. Independent security review of Monty; whether local workerd enforces CPU and memory limits and can hard-kill.
7. The MCP skills extension as a later export channel for promoted operations.
