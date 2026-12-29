# Authentication and fine-grained authorization (deferred workstream)

Status: DEFERRED. This milestone reserves the enforcement points and applies basic access boundaries. No policy engine is built now.

## Basic boundaries that apply now

0. The process and container executors run only developer-written code; model-written code runs only under the narrow, default-off Monty exception in CONTRIBUTING.md rule 11. Boundaries 1 and 2 hold by design; v0 does not enforce them against code that tries to bypass them.
1. Generated code never holds a credential. An upstream credential is held only by the ad-mcp process that hosts the gateway and its transports (CONTRIBUTING.md rule 2, owner decision of 2026-11-27); generated code, the execution record and the client never hold one. The v0 executor gives child code an empty environment; it cannot stop child code from reading files on disk.
2. Every tool call from executing code is meant to go through the gateway (by design; see boundary 0) and is refused unless the tool is in the executing operation's declared dependencies (a capability scoped to one execution).
3. Only `read_only` tools exist in the first study; the gateway refuses any tool whose effect class, as recorded in the gateway's own catalog, is not in the execution's allowed set. An operation's own declaration is checked against the catalog and never trusted.
4. A generated operation is visible only to the session that generated it until a recorded promotion event.
5. Every refusal is a typed event in the execution record.

## Enforcement points reserved in the architecture

| Point | Where | Decides | v0 behaviour |
|---|---|---|---|
| PEP-1 ingress | caller interface, before any request is served | who the caller is; whether the token is valid, unexpired and for this service | single local caller, fixed identity `local`; the hook exists and records the caller on every event |
| PEP-2 discovery | catalog and store reads | which tools and operations a caller may see | static visibility: session-private plus promoted |
| PEP-3 execution | executor, before code runs | whether this caller may run this operation, with these arguments, now | allow-all for `local`, with limits enforced |
| PEP-4 tool call | gateway, per call | whether this execution may call this tool with these arguments on this resource | dependency allowlist plus effect-class check |
| PEP-5 registration | store writes and promotion | who may add, promote or retire an operation | manual promotion only |

Each point is a single function call with a typed decision (`allow` or `deny` with a reason), so a later policy decision point replaces the body without moving the call.

## Questions for the workstream

1. **Caller identity.** Who are callers: a human through a client, an agent acting for a human, another service? How is identity represented on every event?
2. **Tokens.** How tokens are verified (signature, issuer, audience bound to this service), what scopes they carry, how expiry and revocation are handled. The MCP authorization specification (revision 2026-07-28, https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization.md) models a protected MCP server as an OAuth 2.1 resource server, requires audience-bound tokens (RFC 8707) and protected resource metadata (RFC 9728), and forbids accepting or passing through tokens issued for another resource. stdio servers take credentials from the environment instead. Consequence here: the gateway is an OAuth client toward each upstream server with its own audience-bound token, never forwards the caller's token, and becomes a resource server itself only if it is served over HTTP.
3. **Tool and action permissions.** Which tools and which operations a caller may discover and execute, at what effect class.
4. **Argument, resource and context restrictions.** Rules over argument values (for example only one customer's records), resources reached, time and rate, and data-flow rules: output of a tool that returns untrusted content must not flow into a write or send without a check.
5. **Inheritance across composite operations.** An operation that calls three tools: is the caller's permission the intersection over all dependencies, checked once at execution or per call? Default proposal: checked per call at PEP-4 against the caller's rights, so an operation can never do more than its caller could do directly.
6. **Delegation.** An agent acting on behalf of a person: how the delegation is expressed, bounded and expired.
7. **Audit.** What is recorded per decision, retention, and who can read the audit.

## What belongs here and what belongs upstream

| Concern | This layer | Upstream or backend |
|---|---|---|
| Authenticating the caller to this layer | yes | |
| Mapping caller rights to tools, operations, arguments | yes | |
| Holding upstream credentials and minting per-call access | yes (gateway) | |
| Enforcing data-level rules inside a backend (row level, tenant isolation) | no; never relied on as the only control | yes |
| Business rules of a backend action | no | yes |
| Auditing decisions taken here | yes | backend audits its own |

The layer must not become the only line of defence for data a backend owns, and a backend's permissive behaviour must not be assumed safe because this layer filtered the call.
