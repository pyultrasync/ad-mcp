<p align="center">
  <img src="assets/logo.png" width="128" height="128" alt="ad-mcp logo">
</p>

<h1 align="center">ad-mcp</h1>

<p align="center">
  <strong>A gateway that checks every MCP tool call, and keeps the programs that worked.</strong>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-Apache--2.0-blue" alt="Licence: Apache-2.0"></a>
  <img src="https://img.shields.io/badge/python-3.11%20%7C%203.12-blue" alt="Python 3.11 or 3.12">
</p>

<p align="center">
  <a href="#set-it-up-with-your-ai-coding-agent"><img src="https://img.shields.io/badge/Set_it_up_with_your_AI_agent-copy_one_prompt-8633fe?style=for-the-badge" alt="Set it up with your AI agent: copy one prompt"></a>
</p>

ad-mcp sits between an AI assistant and an MCP server, the program that gives the assistant its
tools. It refuses a tool that changed since you accepted it, and a tool that can write unless you
allow writes.

It also runs short programs that call those tools. For example, a program reads 480 shipment rows
and returns one line: the depot with the largest total. ad-mcp keeps that program, so you can run it
again for another shipment status with no model call. Once you approve it, your assistant can run it
too.

It is a prototype for developers with a test server. Do not use it in production.

## Quick start

This example uses an invented database that comes with the repository. It needs no account, key or
model. You need macOS or Linux, [uv](https://docs.astral.sh/uv/), and Python 3.11 or 3.12.

Not on PyPI. The package named ad-mcp there is a different project. Install from this repository.

Clone the repository and install the dependencies:

```
git clone https://github.com/pyultrasync/ad-mcp.git
cd ad-mcp
uv sync --frozen
```

On an Intel Mac this can download a Rust toolchain of about 600 MB.

**1. Write a trial folder.** It holds the invented database and the config that starts its server.

<!-- quick-start:folder:command -->
```
uv run ad-mcp write-trial-folder "$HOME/ad-mcp-trial"
```

It prints two settings, with your own home folder in place of `$HOME`. Run both lines in the same
terminal:

<!-- quick-start:folder:output -->
```
export AD_MCP_EXTERNAL_SERVER_CONFIG=$HOME/ad-mcp-trial/external-server.json
export AD_MCP_TOOL_PIN_PATH=$HOME/ad-mcp-trial/tool-pins.json
```

**2. Accept the server's one tool.**

<!-- quick-start:accept:command -->
```
uv run ad-mcp repin-tools database
```

<!-- quick-start:accept:output -->
```
{"accepted": [{"reasons": ["tool_added"], "tool": "query"}], "upstream": "database"}
```

**3. Save a small program.** A model would normally write it.

<!-- quick-start:program:command -->
```
cat > "$HOME/ad-mcp-trial/top_depot.py" <<'EOF'
def run(tools, args):
    sql = "SELECT depot_code, status, quantity FROM shipments JOIN depots USING (depot_id)"
    reply = tools.call("database/query", {"sql": sql})
    rows = reply["structuredContent"]["rows"]
    totals = {}
    for depot, status, quantity in rows:
        if status == args["status"]:
            totals[depot] = totals.get(depot, 0) + quantity
    top = max(totals, key=lambda depot: totals[depot])
    return {"rows_read": len(rows), "top_depot": top, "quantity": totals[top]}
EOF
```

**4. Run it, and say what it is for.**

<!-- quick-start:run:command -->
```
uv run ad-mcp run-attended-code --need "Which depot has the largest total quantity for one shipment status?" "$HOME/ad-mcp-trial/top_depot.py" --arg 'status="delivered"' --record "$HOME/ad-mcp-trial/record.jsonl"
```

<!-- quick-start:run:output -->
```
{"session_id": "session-...", "need": "Which depot has the largest total quantity for one shipment status?", "outcome": "completed", "value": {"rows_read": 480, "top_depot": "DP-86449", "quantity": 9578}}
```

**5. Run the kept program again with another input.**
`uv run ad-mcp list-kept-programs` shows its name.

<!-- quick-start:rerun:command -->
```
uv run ad-mcp run-attended-code --kept kept.get_16ab280a2adca20e55765b2ac6813b2d4cd3ebf8dd34b043425f05b472dc838c 1.0.0 --arg 'status="returned"' --record "$HOME/ad-mcp-trial/record.jsonl"
```

<!-- quick-start:rerun:output -->
```
{"rows_read": 480, "top_depot": "DP-82525", "quantity": 9674}
```

To remove the trial, delete `ad-mcp-trial`, `ad-mcp-kept` and `ad-mcp-spend` in your home folder. The
last two also hold your other ad-mcp work, if any.

Next, [approve a kept program](docs/SETUP.md#approving-a-kept-program) or
[connect your own server](docs/SETUP.md#connecting-a-custom-mcp-server). To run programs on your own server, set `code_runs_allowed` to `true` for it in the
config, and `read_only` to `true` for each tool they call.

## Set it up with your AI coding agent

Paste this prompt into an agent that can run commands:

```text
Set up ad-mcp on this machine with its invented trial data. Read this skill file and follow it:
https://raw.githubusercontent.com/pyultrasync/ad-mcp/main/.claude/skills/ad-mcp/SKILL.md
If you cannot read it, stop. Show me each command you would run and each file it would write.
Wait for my yes before you run or change anything.
Never create or read a key, approve a program, turn writes on or use a production server.
```

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/how-it-works-dark.svg">
    <img src="assets/how-it-works-light.svg" width="560" alt="An MCP client and a Code Mode program both send their tool calls to the ad-mcp gateway. The gateway refuses a changed tool until you accept it, refuses a tool that is not read-only while writes are off, and writes each refusal to the record. Calls that pass go to your MCP server. A program that ends without error is kept, runs again by name with no model call, and an MCP client runs it once you approve it.">
  </picture>
</p>

1. **Connect.** You name your MCP server in a config file, and add ad-mcp to your assistant's MCP
   client.
2. **Check.** ad-mcp stores a fingerprint of each tool's description and schemas. If one changes,
   calls to that tool are refused until you accept it with `repin-tools`.
3. **Run a program.** You start it from the command line. It runs in
   [Monty](https://github.com/pydantic/monty), a restricted Python interpreter, and holds no
   credential. Its tool calls pass through the gateway.
4. **Keep and approve.** A program that finishes without error is kept. You read its code and sign
   it with your own key. Your assistant can then find it and run it, but cannot submit new code.

## Features

- **Read-only by default.** Direct calls to other tools need `AD_MCP_WRITES_ENABLED=1`. Programs are
  always refused them.
- **Call limits.** A program makes at most 50 tool calls per run, and all programs together 500 per
  server until you reset the count. You can change the 500.
- **A record.** Runs, tool calls and refusals go to a local file, without arguments or results.
- **Masking.** Card numbers, email addresses, IBANs, phone numbers and US social security numbers are
  masked in what your server returns to the assistant.
  [Names, postal addresses and some formats are missed](docs/SETUP.md#personal-data-masking-in-direct-results).

## Results

In one small test on invented data, five stored programs answered 15 questions correctly, with no
model call, in 15 to 87 ms each. The tools ran inside the test process, not on a real server.
[Raw results](docs/2026-10-25_poc-scale-and-reuse/run2_persisted/rows.jsonl).

## When to use it

It fits questions you repeat with different inputs, where the answer needs many rows or several tool
calls. For a few small calls, connect your server directly. There are no users, roles or policies.

## Limits

- The sandbox is not a safe place for hostile code. Read a program before you run it.
- ad-mcp does not check that a tool marked read-only really is. It trusts your config or, for direct calls, the server's own
  label.
- When your MCP client first starts ad-mcp, every tool a new server lists is accepted as it is. Run
  `uv run ad-mcp list-upstream-tools` before that to look.
- With writes on, the only consent check is your MCP client's own prompt.
- Your command line can run a kept program you have not approved.
- A program's code and `--need` text are stored unmasked in your
  home folder, and the `--need` text also in the record. Keep personal data out
  of both. Results on the command line are not masked either.
- Commands, settings and file formats can change in any release.

[SECURITY.md](SECURITY.md) lists what is enforced and what is not.

## Documentation

- [Setup reference](docs/SETUP.md): commands and settings
- [Contributing](CONTRIBUTING.md): the checks and rules for a change

Found a problem? [Open an issue](https://github.com/pyultrasync/ad-mcp/issues). To report
a vulnerability in private, [use this form](https://github.com/pyultrasync/ad-mcp/security/advisories/new).

## Licence

[Apache-2.0](LICENSE). [NOTICE](NOTICE) lists the third-party material.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/family-badge-dark.png">
    <img src="assets/family-badge.png" width="234" height="28" alt="from the pyultrasync family">
  </picture>
</p>
