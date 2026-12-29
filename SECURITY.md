# Security

ad-mcp is a prototype. Every tool, fixture and dataset in this repository is invented. Do not
use it in production or on data you cannot afford to expose.

## What it does enforce

- Every tool call goes through one gateway function, which refuses a call outside the run's
  capability, of a disallowed effect class, past its deadline, or whose tool definition has
  changed since you accepted it. Every refusal is a typed event in an append-only record.
- A tool that is not declared read-only is refused unless `AD_MCP_WRITES_ENABLED` is on.
- Programs never hold a credential, only a proxy whose calls go to the gateway. A program run in
  a child process gets an environment scrubbed of the parent's secrets; a program run on the
  Monty executor is given no access to the environment.
- An MCP client can run a kept program only after you approve it with your operator key, and
  only while its code still matches the hash you approved. On a non-production setup you opt
  into, a trusted agent key can approve instead, for programs that call only read-only tools.
- Your own command line can run a kept program you have not approved. Once you approve it, the
  command line checks that approval on every run too.
- Results from your configured servers, and the values of kept programs, are masked for common
  kinds of personal data before they reach an MCP client. Results of the invented demo tools are
  not masked.

## What it does not enforce

- **The executor is not a sandbox against hostile code.** It stops code that does not try to
  get around it. Code in the child process can still open a socket or a file. There is no
  network or filesystem confinement.
- **Read-only is taken on your word.** The gateway trusts the config's statement of which tools
  are read-only.
- **Model-written code** is kept out only by a label and a default-off setting. It runs only on
  the Monty executor, and only when `AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED` is exactly `1`.
- **Memory limits** apply on Linux only; macOS accepts the call but does not enforce it.
- **Descendant processes** that start their own session are not killed at the time limit.
- **The time limit** is checked between tool calls, so a slow tool call can run past it.
- **There is no real policy decision point.** The enforcement points exist, but every decision
  is a fixed allow for the single local caller.
- **Promotion is not atomic.** A crash between two writes can leave a promoted program with no
  promotion event.

The project's hard rules and the full list are in [CONTRIBUTING.md](CONTRIBUTING.md).

## Reporting a problem

Please report security problems privately through GitHub's "Report a vulnerability" on this
repository, rather than in a public issue.
