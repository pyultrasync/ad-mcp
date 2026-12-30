---
name: ad-mcp
description: Set up the ad-mcp gateway on a developer machine with its invented trial data, run one sample program in the sandbox, then hand the key, the approval and the MCP client entry to the person. Use when the user asks to install, set up, try or remove ad-mcp, or to put a gateway with tool checks and kept programs between an MCP client and an MCP server. Not for production servers, real data or write tools.
license: Apache-2.0
---

# Set up ad-mcp with its invented trial data

ad-mcp is a gateway between an MCP client and an MCP server. It checks every tool call, runs short
programs that call tools (Code Mode) and keeps a program that finished without error, so it can be
run again by name with no model call. It is a prototype. This skill sets it up on the invented
database that ships with the repository. No server of the user's, no credential and no model call
is needed.

## Use it when

- The user wants to try ad-mcp, and the machine has `uv` and can run Python 3.11 or 3.12.
- The user has a checkout of `https://github.com/pyultrasync/ad-mcp`, or agrees to clone one.
- The user later wants a server of their own behind the gateway, and that server is not a
  production server. Do the trial before that. See "After the trial".

## Do not use it when

- The user wants it on production data or a production server. Say that ad-mcp is a prototype and
  change nothing.
- The user needs a sandbox for code they do not trust. The executor is not one: code in it can
  still open a socket or a file.
- The user needs write tools. Writes are off by default and this skill never turns them on.
- The assistant makes a few small tool calls and nothing more. Connecting the server to the MCP
  client directly is simpler. Say so.
- You cannot run commands or edit files. Then give the steps as text and say nothing was done.

## Never on your own

- Never run `uv run ad-mcp create-operator-key` or `uv run ad-mcp create-agent-key`, and never
  enter, create, print or read a key or a passphrase. Never open `.env` files or the folders
  `$HOME/ad-mcp-operator-private` and `$HOME/ad-mcp-operator`.
- Never sign or approve a program. That covers `review-kept-program`, `sign-kept-program`,
  `sign-kept-program-as-agent`, `promote-kept-program` and `promote-operation`. The approval is the
  person's own check of the code, so an agent that gives it defeats it.
- Never run `pip install ad-mcp` or `uv tool install ad-mcp`. ad-mcp is not on PyPI: the package
  named ad-mcp there is a different project. Install from this repository, as step 3 shows.
- Never set `AD_MCP_WRITES_ENABLED`, in a shell, a file or an MCP client entry.
- Never set `AD_MCP_MONTY_RUNS_GENERATED_UNREVIEWED`.
- Never point ad-mcp at a production server, and never put a credential in a config file.
- Never run `erase-records`, `erase-capture` or `reset-code-call-count`, and delete no folder,
  unless the user asked for that removal and saw the list in "Undo".

If the user wants one of these, give the command and let the user run it.

## Steps

1. Look, and change nothing. Run `uv --version`. Find the ad-mcp checkout: a folder whose
   `pyproject.toml` has `name = "ad-mcp"`. Check whether `$HOME/ad-mcp-trial` exists. Without
   `uv`, stop and say so. Until the user's yes in step 2, install nothing, clone nothing and write
   nothing.
2. Show it and wait. Tell the user:
   - each command you would run, from steps 3 to 7 below, and that all of it uses invented data;
   - what would be written: the checkout if you clone one, `.venv` inside the checkout, the folder
     `$HOME/ad-mcp-trial`, and `$HOME/ad-mcp-kept` and `$HOME/ad-mcp-spend`, which hold the kept
     program and a count of tool calls;
   - that uv caches packages in its own cache folder (`uv cache dir` prints it), and that on an
     Intel Mac uv builds `cryptography` from source and downloads a Rust toolchain of about
     600 MB into `~/Library/Caches`;
   - what you will not do: the operator key, the approval and the MCP client entry stay with the
     user (steps 8 and 9);
   - that the executor is not a sandbox against hostile code, and that the sample program is the
     one printed in the README, not one you wrote. Every program run with `run-attended-code` is
     labelled `model_written` and `generated_unreviewed`, whoever wrote it.

   Wait for the user's yes. After it, do nothing that was not on this list. If `$HOME/ad-mcp-trial`
   already exists, ask the user for another new folder name and use it in every command below:
   the command in step 4 refuses a folder that exists, and you delete nothing.
3. Install. If there is no checkout and the user agreed, clone it:

   ```
   git clone https://github.com/pyultrasync/ad-mcp.git
   cd ad-mcp
   ```

   Then, inside the checkout:

   ```
   uv sync --frozen
   ```

   Run every later command from inside the checkout.
4. Write the trial folder. It holds the invented database and a config that starts its server.

   ```
   uv run ad-mcp write-trial-folder "$HOME/ad-mcp-trial"
   ```

   It prints two `export` lines, for `AD_MCP_EXTERNAL_SERVER_CONFIG` and `AD_MCP_TOOL_PIN_PATH`.
   Both settings must be present for every later command, so set them in the same shell call as
   each command if your shell does not keep them.
5. Accept the trial server's one tool, `query`. The server is the invented database.

   ```
   uv run ad-mcp repin-tools database
   ```

6. Save the sample program and run it in the sandbox. Copy the program from step 3 of the README
   quick start to `$HOME/ad-mcp-trial/top_depot.py` without changing it. Then:

   ```
   uv run ad-mcp run-attended-code --need "Which depot has the largest total quantity for one shipment status?" "$HOME/ad-mcp-trial/top_depot.py" --arg 'status="delivered"' --record "$HOME/ad-mcp-trial/record.jsonl"
   ```

   The output is one JSON line with `"outcome": "completed"` and a `value`. The program is now
   kept. Compare the value with the one the README shows for this step.
7. Find the kept program and write its review page.

   ```
   uv run ad-mcp list-kept-programs
   uv run ad-mcp write-kept-program-page NAME VERSION --out "$HOME/ad-mcp-trial/review.html"
   ```

   `NAME` and `VERSION` come from the output of `list-kept-programs`. The page shows the need, the
   code, its hash and the tools it calls.
8. Stop and hand over. Give the user these two commands to run in their own terminal, and say
   what each asks for. Do not run them.

   ```
   uv run ad-mcp create-operator-key
   uv run ad-mcp review-kept-program PART --record "$HOME/ad-mcp-trial/record.jsonl"
   ```

   - `create-operator-key` asks for a new passphrase twice. It is not a trial key: it becomes the
     key this account trusts for every later approval. If a key exists it refuses with
     `key_exists`, and the user skips it.
   - `PART` is a part of the kept program's name that matches one program, such as the 12
     characters after `kept.get_`. The command shows the program, then asks for the last 6
     characters of its code hash and for the passphrase.
   - Tell the user to open the review page and read the code before approving.
9. Give the user the MCP client entry from "Finishing the trial" in `docs/SETUP.md`, with the real
   absolute paths filled in: `command -v uv` prints the path of `uv`, and the checkout and the two
   files from step 4 give the rest. The entry sets `AD_MCP_EXTERNAL_SERVER_CONFIG` and
   `AD_MCP_TOOL_PIN_PATH` and nothing else. Add it to the client's config file yourself if the
   user names the file and says yes to that edit. Otherwise leave it with the user.
10. Report: what was written and where, the output of step 6, what is left for the user (steps 8
    and 9), how to undo, and the limits below.

## Check that it works

These commands write nothing and call no model:

```
uv run ad-mcp list-kept-programs
uv run ad-mcp list-upstream-tools
uv run ad-mcp show-kept-program NAME VERSION
```

- `list-upstream-tools` prints one line per tool on stdout. The `code_runs_` lines on stderr
  describe which tools Code Mode admits, and are expected. After step 5 the trial's `query` tool reads
  `read_only=true` and `admission=admitted`.
- After the user's approval, an assistant in the MCP client can call `search_kept_programs` with
  `{"word": "depot"}`. The program is listed as `runnable`, and `run_kept_program` runs it.
  Before the approval it is listed with `"runnable": false` and the reason `kept_not_reviewed`.
- The file `record.jsonl` in the trial folder lists each run, its tool calls and the approval,
  without the arguments or results.

## After the trial: a server of the user's own

Do this when the user asks for it, and never for a production server. Follow "Connecting a
custom MCP server" in `docs/SETUP.md` in the checkout. The same rules hold:

- Show the config file you would write, outside the repository, and wait for the user's yes.
- Run the dry run, which writes nothing, and show its output to the user:

  ```
  uv run ad-mcp list-upstream-tools
  ```

- ad-mcp takes the config's word for which tools are read-only. Mark a tool read-only when the
  user tells you it is, and never because its name suggests it.
- If the server needs a credential, the user supplies it by the way `docs/SETUP.md` describes.
  You do not read it, type it or write it into a file.
- Leave `code_runs_allowed` out of the config unless the user asks for Code Mode on that server.

## Known limits

- The executor is not a sandbox against hostile code. It stops code that does not try to get
  around it. There is no network or filesystem confinement.
- Read-only is taken on the config's word. Nothing checks that such a tool writes nothing.
- The user's own command line can run a kept program before it is approved. The approval gates
  an MCP client.
- Results of the invented demo tools are not masked for personal data. Results from a configured
  server and the values of kept programs are, before they reach an MCP client.
- Memory limits are enforced on Linux, not on macOS. A slow tool call can run past the time limit.
- Version 0.0.1. Commands, settings and file formats can change. `SECURITY.md` in the checkout
  has the full list.

## Undo

Show this list and let the user decide. Delete a folder yourself after the user's yes for that
folder, and never the two key folders.

1. Remove the `ad-mcp-trial` entry from the MCP client's config file, if one was added.
2. Delete `$HOME/ad-mcp-trial`: the invented database, the config, the pin file, the sample
   program, the review page and the record.
3. Delete `$HOME/ad-mcp-kept` and `$HOME/ad-mcp-spend`: the kept program with its approval, and
   the count of tool calls. Delete `$HOME/ad-mcp-records` if the MCP client started the server.
4. The key folders `$HOME/ad-mcp-operator-private` and `$HOME/ad-mcp-operator` are the user's to
   keep or delete. They hold the key this account trusts for approvals.
5. Delete the checkout, with its `.venv`, if the user no longer wants it. `uv cache clean`
   empties uv's cache; on an Intel Mac the Rust toolchain uv downloaded is in `~/Library/Caches`.
