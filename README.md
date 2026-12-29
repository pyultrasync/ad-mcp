<p align="center">
  <img src="assets/logo.png" width="128" height="128" alt="ad-mcp logo">
</p>

<h1 align="center">ad-mcp</h1>

<p align="center">
  <strong>A gateway that checks every MCP tool call, and keeps the programs that worked.</strong>
</p>

<p align="center">
  Your assistant calls tools through it, or runs a short program that calls them. You review a kept
  program once, and it runs again by name with no model call.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/licence-Apache--2.0-blue" alt="Licence: Apache-2.0"></a>
  <img src="https://img.shields.io/badge/python-3.11%20%7C%203.12-blue" alt="Python 3.11 or 3.12">
</p>

<p align="center">
  <a href="#set-it-up-with-your-ai-coding-agent"><img src="https://img.shields.io/badge/Set_it_up_with_your_AI_agent-copy_one_prompt-8633fe?style=for-the-badge" alt="Set it up with your AI agent: copy one prompt"></a>
</p>

> **A prototype, run on invented data.** **The executor is not a sandbox against hostile code:** it
> keeps out code that does not try to get around it, and nothing more. Every tool, customer and
> database in this repository is made up. Do not use it in production. Read
> [SECURITY.md](SECURITY.md) before you point it at anything real.

ad-mcp sits between an MCP client and an MCP server you already have. You name the server in one
config file. From then on every tool call passes one gateway, which refuses a tool whose definition
has changed since you accepted it, and refuses a tool that is not declared read-only unless you turn
writes on. Each refusal is written to a record.

It also runs Code Mode: a short program calls your read-only tools inside a sandbox, and what
comes back is the value the program returns, not every row it read. A program that finishes without
error is kept, and you can run it again by name with new inputs and no model call.

It is for developers who connect an assistant to an MCP server and want to try these checks and
kept programs on a non-production server. It is not for production data, not for running code you
do not trust, and not for a team that needs a hosted gateway with users and policies. See
[When you do not need this](#when-you-do-not-need-this).

## Set it up with your AI coding agent

**Copy this prompt, paste it into your agent, and it does the setup.** It starts with the invented
trial folder, shows you what it would run and write, and waits for your yes.

```text
Set up ad-mcp on this machine with its invented trial data. Read this skill file and follow it:
https://raw.githubusercontent.com/pyultrasync/ad-mcp/main/.claude/skills/ad-mcp/SKILL.md
If you cannot read it, stop.

1. Check that uv is installed and find the ad-mcp checkout, or tell me there is none.
2. Show me each command you would run and each folder and file it would write. Run nothing and
   change nothing before my yes.
3. After my yes: install the dependencies, write the invented trial folder, accept its one tool,
   run the sample program in the sandbox and write its review page.
4. Stop there. Give me the commands for my operator key and my approval, and the entry for my
   MCP client's config file. I run those myself.
5. Report what was written and where, and how to remove it.

Rules: invented trial data and nothing else. Never enter, create or read a key or a passphrase.
Never turn writes on. Never sign or approve a program. Never point ad-mcp at a production server.
Never set AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED. If a step fails, say so and stop.
```

Works with Claude Code, GitHub Copilot, Cursor, or any agent that can run commands and edit files. A
plain chat window can give instructions and nothing more. Prefer to do it yourself? Go to the
[quick start](#quick-start).

To keep the skill in your own project, copy
[`.claude/skills/ad-mcp/SKILL.md`](.claude/skills/ad-mcp/SKILL.md) to the same path there. Claude
Code reads project skills from `.claude/skills`, and GitHub lists it as a
[Copilot skill location](https://docs.github.com/en/copilot/concepts/agents/about-agent-skills),
with support that depends on the Copilot surface.

## See it work

These three outputs come from the [quick start](#quick-start), which runs on an invented database
with no credential.

A program reads 480 shipment rows inside the sandbox. One line comes back:

```
{"session_id": "session-...", "need": "Which depot has the largest total quantity for one shipment status?", "outcome": "completed", "value": {"rows_read": 480, "top_depot": "DP-86449", "quantity": 9578}}
```

The program is now kept. You run it again by name with another input, and no model is called:

```
{"rows_read": 480, "top_depot": "DP-82525", "quantity": 9674}
```

After you approve it with your own key, a second assistant finds it through your MCP client and
runs it. It gets the same answer without writing or reading any code:

```
{"value": {"quantity": 9674, "rows_read": 480, "top_depot": "DP-82525"}}
```

<p align="center">
  <a href="#set-it-up-with-your-ai-coding-agent">Agent setup</a> |
  <a href="#quick-start">Quick start</a> |
  <a href="#how-it-works">How it works</a> |
  <a href="#when-you-do-not-need-this">When you do not need this</a> |
  <a href="#measured-results">Measured results</a> |
  <a href="#known-limits">Known limits</a> |
  <a href="#security">Security</a> |
  <a href="docs/SETUP.md">Setup reference</a>
</p>

Version 0.0.1. This is a prototype: commands, settings and file formats can change in any release.

## Quick start


This runs on an invented database that comes with the repository. It needs
[uv](https://docs.astral.sh/uv/) and Python 3.11 or 3.12, but no server of your own, no credential
and no model call until the last step, where an assistant in your MCP client uses the program.

Not on PyPI. The package named ad-mcp there is a different project. Install from this repository.

Clone the repository and install the dependencies:

```
git clone https://github.com/pyultrasync/ad-mcp.git
cd ad-mcp
uv sync --frozen
```

On an Intel Mac, `uv sync` builds `cryptography` from source and downloads a Rust toolchain of
about 600 MB into `~/Library/Caches` before it installs.

**1. Write a trial folder.** It holds the invented database and a config that starts its server.

<!-- quick-start:folder:command -->
```
uv run ad-mcp write-trial-folder "$HOME/ad-mcp-trial"
```

It prints two settings, with your own home folder in place of `$HOME`:

<!-- quick-start:folder:output -->
```
export AD_MCP_EXTERNAL_SERVER_CONFIG=$HOME/ad-mcp-trial/external-server.json
export AD_MCP_TOOL_PIN_PATH=$HOME/ad-mcp-trial/tool-pins.json
```

Run those two lines in the same terminal.

**2. Accept the server's tools.** This starts the server, lists its one tool, `query`, and records
it as accepted.

<!-- quick-start:accept:command -->
```
uv run ad-mcp repin-tools database
```

<!-- quick-start:accept:output -->
```
{"accepted": [{"reasons": ["tool_added"], "tool": "query"}], "upstream": "database"}
```

**3. Save a small program.** It reads every shipment and adds up the quantities per depot. A model
would normally write it; here it is written for you.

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

**4. Run it in the sandbox, saying what it is for.** The program reads every row; you get one line
back. The text after `--need` is stored with the program, and another assistant finds the program
by its words. Every program run this way is labelled `model_written` and `generated_unreviewed`,
whoever wrote it.

<!-- quick-start:run:command -->
```
uv run ad-mcp run-attended-code --need "Which depot has the largest total quantity for one shipment status?" "$HOME/ad-mcp-trial/top_depot.py" --arg 'status="delivered"' --record "$HOME/ad-mcp-trial/record.jsonl"
```

<!-- quick-start:run:output -->
```
{"session_id": "session-...", "need": "Which depot has the largest total quantity for one shipment status?", "outcome": "completed", "value": {"rows_read": 480, "top_depot": "DP-86449", "quantity": 9578}}
```

Your `session_id` is a new one on every run. The need is stored at the moment a program is kept and
not on a later run: if the command also prints `need_not_stored`, the program was already kept, and
step 9 finds it if it was kept with this need.

**5. Run the kept program again by name, with another input.** Its name comes from its code;
`uv run ad-mcp list-kept-programs` lists every kept program.

<!-- quick-start:rerun:command -->
```
uv run ad-mcp run-attended-code --kept kept.get_16ab280a2adca20e55765b2ac6813b2d4cd3ebf8dd34b043425f05b472dc838c 1.0.0 --arg 'status="returned"' --record "$HOME/ad-mcp-trial/record.jsonl"
```

<!-- quick-start:rerun:output -->
```
{"rows_read": 480, "top_depot": "DP-82525", "quantity": 9674}
```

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
in this checkout prints the one for `ad-mcp`, and the other two are the files step 1 named. Then
restart the client.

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

The run returns the same answer as step 5, without the assistant writing or reading any code:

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
`$HOME/ad-mcp-trial` before you repeat step 1, because step 1 refuses a folder that already exists.

To connect your own server, follow "Connecting a custom MCP server" in
[docs/SETUP.md](docs/SETUP.md).

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/how-it-works-dark.svg">
    <img src="assets/how-it-works-light.svg" width="560" alt="An MCP client and a Code Mode program both send their tool calls to the ad-mcp gateway. The gateway refuses a changed tool until you accept it, refuses a tool that is not read-only while writes are off, and writes each refusal to the record. Calls that pass go to your MCP server. A program that ends without error is kept, runs again by name with no model call, and an MCP client runs it once you approve it.">
  </picture>
</p>

**Direct tool calls.** `ad-mcp serve-stdio` offers your server's tools to your MCP client. Every
call goes through one gateway function. A tool that is not declared read-only is refused unless
you turn `AD_MCP_WRITES_ENABLED` on.

**A check for changed tools.** ad-mcp records each tool's definition when it initially connects
to your server. If a definition changes later, calls to that tool are refused until you accept the
new one with `ad-mcp repin-tools`.

**Code Mode.** You start a program from your command line with `ad-mcp run-attended-code`. It runs
in the sandbox and holds no tool and no credential. It holds a proxy, and each call the proxy makes
goes to the gateway. The value the program returns is what comes back.

**Reuse.** A program that finishes without error is kept under a name taken from its code. Your
command line can run it again by name at once. An MCP client can run it after you approve it with
your operator key, and while its code still matches the hash you approved.

**The record.** Each run, tool call and refusal is one typed event in a file that is appended to
and never rewritten. In the quick start it lists each run, its tool calls and the approval, without
the arguments or results.

Results from your configured servers, and the values of kept programs, are masked for five common
kinds of personal data before they reach an MCP client. Results of the invented demo tools are not
masked.

To connect your own server, follow "Connecting a custom MCP server" in
[docs/SETUP.md](docs/SETUP.md). That file is the reference for every command and setting.

## When you do not need this

- **Your assistant makes a few small tool calls.** Connect the server to your MCP client directly.
  A gateway adds a config file, a pin file and a record to look after.
- **You need a sandbox for code you do not trust.** This is not one. See
  [Known limits](#known-limits).
- **You work on production data, or you need writes.** ad-mcp is a prototype, tested mostly on
  invented data. Writes are off by default and should stay off.
- **You want the same answer again without asking the server.** A kept program calls your tools
  again on every run. If a stored answer is good enough, a cache is simpler.
- **You need users, roles or policies.** Every decision here is a fixed rule for one local caller.
- **You want a figure for what it saves.** This page gives none. Measure it on your own work.

## Measured results

Two measurements, both on invented data and small samples. Neither is a benchmark.

- **A stored program answered 15 of 15 repeated questions with no model call, in 21 to 63 ms each**
  (October). A new process loaded the programs an earlier run had stored, one for each of five
  question templates, and ran each with three sets of inputs. Each answer was checked against a
  known answer.

  What it does not show: that a model writes a correct program for your question, since these 15
  questions came from five templates on one invented ledger. The times are local, with an
  in-process invented tool, so they say nothing about a real server.

- **A second assistant found, described and ran a signed kept program three times, each in 0.15 to
  0.25 seconds** (December). It used the three kept-program tools that `ad-mcp serve-stdio` offers.

  What it does not show: that an assistant picks the right program among many, or words its search
  well. This was one program and three runs, on invented data.

## Known limits

These are stated plainly, not hidden. [SECURITY.md](SECURITY.md) and
[CONTRIBUTING.md](CONTRIBUTING.md) have the full list.

- **The executor is not a sandbox against hostile code.** It stops code that does not try to get
  around it. Code in the child process can still open a socket or a file. There is no network or
  filesystem confinement.
- **Read-only is taken on your word.** ad-mcp trusts the config's statement of which tools are
  read-only. It does not check that such a tool writes nothing, or which server stands behind a
  config name.
- **Model-written code is kept out by a label and a setting, and nothing else.** The setting is
  `AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED`, off by default. Leave it off. Your own command line
  can still run a code file with `ad-mcp run-attended-code`, whoever wrote it.
- **Your command line can run a kept program you have not approved.** Until you approve it, the
  check stops an MCP client and not you.
- **The account binding is optional.** A few commands take `--account-binding`. The serving
  commands set none.
- **Memory limits** are enforced on Linux, not on macOS.
- **A descendant process** that leaves the child's process group can outlive the time limit.
- **The time limit** is checked between tool calls, so a slow tool call can run past it.
- **There is no real policy decision point.** Each enforcement point decides by fixed rules for the
  single local caller.
- **Consent to a write is not verified.** With writes on, a write to a configured server is
  forwarded with nothing but the MCP client's own approval prompt as consent.
- **Promotion is not atomic.** A crash between two writes can leave a promoted program with no
  promotion event.
- **The data-flow check** (`AD_MCP_DATA_FLOW_CHECK`) is a lint, not a defence.

## Security

[SECURITY.md](SECURITY.md) says what ad-mcp enforces and what it does not. In short, it enforces
these:

- every tool call goes through one gateway, and every refusal is a typed event in the record;
- a tool not declared read-only is refused unless `AD_MCP_WRITES_ENABLED` is on;
- a program holds no credential, just a proxy whose calls go to the gateway;
- an MCP client runs a kept program after your approval, and while its code matches the hash you
  approved. On a non-production setup you opt into, a trusted agent key can approve instead, for
  programs whose tools are all read-only.

## Report a problem or send a change

Report a security problem in private, through GitHub's "Report a vulnerability" on this repository,
and not in a public issue. For anything else, open an issue.

[CONTRIBUTING.md](CONTRIBUTING.md) has the rules every change keeps. A change is ready when these
three commands pass, the same three that CI runs:

```
uv sync --frozen
uv run ruff check . --no-cache
uv run pytest -q
```

## Licence

Apache-2.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE). The A2A specification samples under
`tests/fixtures/a2a/` are the A2A project's work, also under Apache-2.0, copied without change with
attribution in their own README.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/family-badge-dark.png">
    <img src="assets/family-badge.png" width="234" height="28" alt="from the pyultrasync family">
  </picture>
</p>
