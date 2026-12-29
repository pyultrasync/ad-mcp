# Initial insight

Status: DRAFT 2026-10-22. Each claim cites a source read on 2026-10-22; preprints are marked.

## 1. Code Mode's published savings are not the library's savings

Read together, the published Code Mode sources point to two mechanisms behind their savings: loading tool definitions on demand instead of all at once (a search and execute surface, https://blog.cloudflare.com/dynamic-workers/, and a file tree or `search_tools`, https://www.anthropic.com/engineering/code-execution-with-mcp), and keeping intermediate data out of the model's context (both posts, and https://blog.cloudflare.com/code-mode/). This two-mechanism reading is a synthesis of those sources, not a statement either makes. Conditions B, C, C+v and D of the demonstrator all use Code Mode, so they all get both mechanisms. A structured library can only add savings on top of that from avoiding regeneration of code and avoiding failed attempts. On short, simple tasks that margin is small. The demonstrator needs intent families whose code is long enough, or fails often enough when written fresh, for regeneration cost to matter; otherwise a null result says little about the premise.

## 2. The cache is the real competitor

Tool-making work describes its own mechanism as a "functional cache" (LATM, arXiv 2305.17126, preprint). Published gains from reuse sit mostly where the library is verified or curated and the environment is closed and repetitive (TroVE arXiv 2401.12869, preprint; ReGAL arXiv 2401.16467, ICML 2024). Of three 2026 preprints, two report null results for self-generated or agent-synthesized reuse (SkillsBench arXiv 2602.12670: "self-generated Skills provide no benefit on average", with the caveat that those skills were written before solving, not distilled from verified successful runs, so the result is adjacent rather than decisive for this design; arXiv 2609.11999: persistent agent-synthesized tools add "no detectable pooled score gain"), and one reports gains from skills mined from production traces that depend on the domain, differing by a few percentage points (arXiv 2610.05777). The contract's case against a cache is therefore expected to rest on verification: lower false-positive reuse, and detection of incompatibility when an upstream schema changes. This is why false-positive reuse rate is the registered rescue dimension and why promotion requires a behavioural pass.

## 3. Contracts alone may not help

A peer-reviewed 2026 result found typed contracts plus concrete action templates beat a prose baseline, while "the contract alone falls below the prose baseline" (Skill-as-Pseudocode, arXiv 2605.27955, EMNLP Findings 2026 per its arXiv comment). The contract in this repository therefore carries examples and executable code, not only a typed signature, and the demonstrator must not credit the contract for what the stored code does.

## 4. Safety comes from the gateway, not the sandbox

The MCP specification says tool annotations must be considered untrusted unless they come from trusted servers (this design never trusts them) and forbids passing a caller's token through to upstream servers (https://modelcontextprotocol.io/specification/2026-07-28/server/tools.md, https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization.md). Sandbox maintainers say their isolates need a second layer (workerd, isolated-vm), and the language-level interpreter on the shortlist states its memory budget is not a process limit (https://pydantic.dev/docs/monty/concepts/resource-limits/). The design that holds up is one where the gateway owns effect classes, scopes each execution to its declared dependencies, and holds every credential, so a sandbox weakness does not widen tool access. Network and filesystem confinement still have to come from the sandbox.

## 5. What would change the plan

- Family difficulty is declared before the pilot, never tuned after it. If the pilot on throwaway families shows fresh snippets almost never fail and are short, that is recorded as a limitation of the study design, and the families are not changed to favour the premise.
- If the naive cache matches the library on cost and on false-positive reuse, the premise is falsified for that workload and the next stages move to caching.
- If the shortlisted sandbox's language subset causes generation failures that differ by condition, the sandbox is switched to the container option before the demonstrator, since that would confound the comparison.
