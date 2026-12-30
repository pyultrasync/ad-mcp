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

ad-mcp sits between an AI assistant and an MCP server, the program that gives the assistant its
tools. It refuses a tool that changed since you accepted it, and a tool that can write unless you
allow writes.

It also runs short programs that call those tools. For example, one reads 480 shipment rows and
returns the depot with the largest total. ad-mcp keeps it, so you can run it for another status with
no model call.

It is a prototype for developers with a test server. Do not use it in production.

## Quick start

This uses an invented database and no account, key or model. You need macOS or Linux,
[uv](https://docs.astral.sh/uv/), and Python 3.11 or 3.12.

```
git clone https://github.com/pyultrasync/ad-mcp.git
cd ad-mcp
uv sync --frozen
```

The package named ad-mcp on PyPI is a different project. On an Intel Mac this can download about 600 MB of
Rust tools.

**1. Write a trial folder.**

<!-- quick-start:folder:command -->
```
uv run ad-mcp write-trial-folder "$HOME/ad-mcp-trial"
```

Run the two lines it prints (`$HOME` is your home folder):

<!-- quick-start:folder:output -->
```
export AD_MCP_EXTERNAL_SERVER_CONFIG=$HOME/ad-mcp-trial/external-server.json
export AD_MCP_TOOL_PIN_PATH=$HOME/ad-mcp-trial/tool-pins.json
```

**2. Accept its tool.**

<!-- quick-start:accept:command -->
```
uv run ad-mcp repin-tools database
```

<!-- quick-start:accept:output -->
```
{"accepted": [{"reasons": ["tool_added"], "tool": "query"}], "upstream": "database"}
```

**3. Save a program.**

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

**4. Run it.**

<!-- quick-start:run:command -->
```
uv run ad-mcp run-attended-code --need "Which depot has the largest total quantity for one shipment status?" "$HOME/ad-mcp-trial/top_depot.py" --arg 'status="delivered"' --record "$HOME/ad-mcp-trial/record.jsonl"
```

<!-- quick-start:run:output -->
```
{"session_id": "session-...", "need": "Which depot has the largest total quantity for one shipment status?", "outcome": "completed", "value": {"rows_read": 480, "top_depot": "DP-86449", "quantity": 9578}}
```

**5. Run it again with another input.**

<!-- quick-start:rerun:command -->
```
uv run ad-mcp run-attended-code --kept kept.get_16ab280a2adca20e55765b2ac6813b2d4cd3ebf8dd34b043425f05b472dc838c 1.0.0 --arg 'status="returned"' --record "$HOME/ad-mcp-trial/record.jsonl"
```

<!-- quick-start:rerun:output -->
```
{"rows_read": 480, "top_depot": "DP-82525", "quantity": 9674}
```

To undo, delete `ad-mcp-trial`, `ad-mcp-kept` and `ad-mcp-spend` in your home folder. The last two also
hold your other ad-mcp work.

Next, [approve the program](docs/SETUP.md#finishing-the-trial) or
[connect your own server](docs/SETUP.md#connecting-a-custom-mcp-server).

## Setup prompt for your AI agent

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
    <img src="assets/how-it-works-light.svg" width="560" alt="Tool calls pass through ad-mcp to your server">
  </picture>
</p>

- **Tool checks.** Calls to a tool whose stored fingerprint changed are refused.
- **Programs.** You start them from the command line. They run in
  [Monty](https://github.com/pydantic/monty), a restricted Python interpreter, without credentials or
  tools that write, and make at most 50 tool calls per run.
- **Approval.** You read a kept program and sign it with your own key. Your assistant can then run it,
  but cannot submit code.
- **A record.** Runs, `--need` text, tool calls and refusals go to a local file, without arguments or results.
- **Masking.** Card numbers, email addresses and
  [some other personal data](docs/SETUP.md#personal-data-masking-in-direct-results) are masked in your
  server's results.

## Limits

- The sandbox is not safe for hostile code. Read a program before you run it.
- ad-mcp trusts your config, or the server's own label, on which tools are read-only.
- A new server's tools are all accepted when your MCP client starts ad-mcp. To look before that, run
  `uv run ad-mcp list-upstream-tools`.
- With `AD_MCP_WRITES_ENABLED=1`, the one consent check is your MCP client's own prompt.
- Your command line can run a program you have not approved.
- Program code, `--need` text and command line results are not masked.
- Commands and settings can change in any release.

[SECURITY.md](SECURITY.md) lists what is enforced, the [setup reference](docs/SETUP.md) every setting,
and [Results](docs/RESULTS.md) one small test.
[Open an issue](https://github.com/pyultrasync/ad-mcp/issues) or
[report a vulnerability in private](https://github.com/pyultrasync/ad-mcp/security/advisories/new).

## Licence

[Apache-2.0](LICENSE). [NOTICE](NOTICE) lists the third-party material.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/family-badge-dark.png">
    <img src="assets/family-badge.png" width="234" height="28" alt="from the pyultrasync family">
  </picture>
</p>
