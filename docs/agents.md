# Use LeanWarp with an agent

An agent uses LeanWarp through the `leanwarp` command or its MCP server. Both use
the same key and the same project state in `.leanwarp/`, so the agent can switch
between them. [Install and sign in](getting-started.md) first, then choose the
Lean project the agent may work in.

## Set up your agents

```sh
leanwarp setup
```

This does two things for each agent installed on this machine:

- It installs the LeanWarp skill: the instructions an agent follows. It goes in
  `~/.claude/skills` for Claude Code, `~/.codex/skills` for Codex,
  `~/.cursor/skills` for Cursor, `~/.gemini/config/skills` for Antigravity and
  `~/.agents/skills` for other agents.
- It adds the MCP server to Claude Code (with `claude mcp add`), Codex
  (`~/.codex/config.toml`), Cursor (`~/.cursor/mcp.json`) and Antigravity
  (`~/.gemini/config/mcp_config.json`).

Setup only touches agents whose configuration folder already exists, `~/.agents`
included. Use `--agent NAME` to set up one anyway, or `--no-mcp` to install only
the skills. It never replaces your own skill file or an existing `leanwarp` MCP
entry; a skill file it leaves is listed under `skill_files_left`.

If your agent is not one of these, install the skill the way that agent usually
installs skills: save `leanwarp skill` as its `SKILL.md` and
`leanwarp skill --reference` as `references/usage.md` beside it. An agent that
has read the skill can do this itself.

`leanwarp setup --remove` undoes what setup added, and only what is still exactly
as setup wrote it; anything you have changed since stays and is reported. Add
`--agent NAME` to remove one agent's.

Then run `leanwarp auth login` yourself and restart the agent. Later,
`leanwarp update` upgrades the command and refreshes the installed skills; a
running MCP server started from the installed command picks up compatible
updates between calls. After an upgrade by other means, such as
`uv tool upgrade leanwarp`, the next `connect` refreshes the skill files setup
installed and you haven't changed.

## The instruction

Open the agent in your Lean project and give it this instruction:

> Run `leanwarp skill` and follow it. Use LeanWarp to check this Lean project
> and verify proofs against their intended statements. Reuse the workspace
> while you edit, and run `leanwarp stop` when all the work is done, not after
> each round.

`leanwarp skill` prints the workflow the agent follows: connect, check, read
results, verify against a fixed statement, recover from lost responses and stop
the worker. `leanwarp skill --reference` prints the full reference. Neither needs
a key or costs anything.

Give each agent its own folder, such as a Git worktree: agents in one folder
share one workspace, and each one's edits reach the other's checks. An MCP server
works only in the folder it was started for, so subagents that share one session's
MCP server should run the `leanwarp` command in their own folders instead. The agent
should use LeanWarp for all Lean work and never run Lean locally (`lean`, `lake build`).

The skill also asks the agent to report real problems with LeanWarp itself
through `leanwarp feedback`, and to tell you when it does. A report sends the
summary and details the agent writes, with this project's workspace and its latest
operation, or the one `--operation ID` (MCP `operation_id`) names; a later command
changes which operation is the latest. No source file is attached, but the text is
sent as written, so the skill tells the agent to leave out your source, proofs and
secrets. To turn reports off, set
`LEANWARP_FEEDBACK=off` in the agent's environment: the command then sends
nothing and the MCP server offers no `feedback` tool.

Connecting usually also starts the project's worker, so the first check is quicker. An
unused worker stops after the idle timeout, and is billed until then. To start
the worker with the first check instead, set `LEANWARP_EARLY_START=off`.
Connecting never starts one in CI (when `CI` is set to anything but empty, `0` or `false` (ignoring case and spaces)).

Sign in yourself with `leanwarp auth login`, or give the agent's environment a
`LEANWARP_API_KEY`. Never put the key in the instruction.

If the project depends on a private GitHub repository, connect it yourself in
the [dashboard](https://isagoge.in/dashboard), under Private repositories, with
a GitHub account that administers it. The agent can't do that step; without it,
its `connect` stops with `grant_required` and asks you to, then builds again
with `connect --retry`.

## Agents with shell access

The command line is built for agents:

- Use `--json` in a terminal. A pipe receives JSON automatically.
- On `connect_timeout` (exit 3), repeat the same command to rejoin the build.
  No proof operation has started. For an automatic build you can also run
  `leanwarp sync` until ready, then retry the proof command.
- Proof commands print a JSON result with `success`: `true`, `false`, or `null`
  while the operation is still running. On `null`, run `leanwarp wait` for the
  same operation; don't submit it again.
- Exit codes tell apart "did not pass" (`1`), "could not run" (`2`), "still
  running" (`3`) and "no verdict" (`4`: the check timed out or could not be
  completed; retry it when `failure.retryable` is true instead of changing the
  proof; two failure kinds need a change instead: for
  `incomplete_reading` remove the `#exit` or the `import` after the header, and for
  `resource_limit` do what `failure.message` says).
  For `connect`, `3` means only its wait ended: run `connect` again with the
  same inputs, which rejoins any build under way.

For an agent that `leanwarp setup` doesn't know, point its skill installer at
the [skill folder](../src/leanwarp_cloud/skills/leanwarp), including
`references/`.

## MCP

Add this server to your MCP client, with the absolute path of your project:

```json
{
  "mcpServers": {
    "leanwarp": {
      "command": "leanwarp",
      "args": ["--project", "/absolute/path/to/lean-project", "mcp"]
    }
  }
}
```

For a Lake project, use its main folder, where its lakefile is. If a session is
open in a folder inside the project, run `leanwarp stop` there, then
`leanwarp connect` from the main folder.

If the client can't find `leanwarp`, use its absolute path. To run the server
without installing the command, let
[uv](https://docs.astral.sh/uv/getting-started/installation/) fetch it from PyPI:

```json
{
  "mcpServers": {
    "leanwarp": {
      "command": "uvx",
      "args": ["leanwarp", "--project", "/absolute/path/to/lean-project", "mcp"]
    }
  }
}
```

That copy comes from uv's cache, so `leanwarp update` does not reach it; a server
started from the installed command picks up compatible updates between calls.

The server starts even before you sign in, so the agent can read its guides.
Tools that need LeanWarp then explain how to sign in.

The agent should first read the resources `leanwarp://guide` and
`leanwarp://reference`. The tools match the CLI commands:

- **Setup:** `doctor`, `files`, `environments`, `connect`.
- **Proofs:** `check`, `inspect`, `try_tactics`, `verify_target`, `holes`,
  `proof_states`, `suggest`, `sorry2lemma`, `have2lemma`, `simplify_proofs`, `repair_proofs`,
  `extract_decls`, `check_files`, `verify_batch`, and `apply` to write a result
  into its file.
- **Data:** `analyze` runs a Lean program over the project's built modules, and
  `analysis_records` reads what it returned.
- **Control:** `wait`, `status`, `cancel`, `stop`, `recover`.
- **Workspaces and account:** the rest.

The [MCP reference](../src/leanwarp_cloud/skills/leanwarp/references/usage.md#mcp)
lists every tool and its arguments. While editing, an agent mostly needs two:
`check` with `draft: true` and `through: "edit"`, which says whether the proof it just
changed works, and `try_tactics` with `goals: true`, which shows a hole's goals and what
each tactic would leave. Neither usually waits for the rest of the file; a draft
that cannot reuse the worker's earlier check of the file reads all of it, and its
`coverage` says so. Proof tools wait up to 20 seconds for their
result by default; set `wait_seconds` up to 40. Every operation tool returns its
`operation_id`, and `wait`, `status` and `cancel` accept one. A project runs one
operation at a time. A submission waits for the workspace within `wait_seconds`.
An agent can batch files or proofs with `check_files` or `verify_batch`. Results are compact, with
errors first and `omitted` counting what was left out; `detail: "full"` returns
everything.

### Spending limits

A change to Lake inputs can switch a connected project to a matching build.
If no build matches, a lasting connection made with builds enabled rebuilds
within prepaid credit and any shared limit. The command announces when a
rebuild starts, and deletes the replaced workspace, if this folder created it
with builds enabled and no other checkout has used it since, once the new one
exists. Through MCP, the next tool result lists these events in `notices`. A workspace limit prevents the switch. Ask before
authorizing `connect(new_base=True)`.

Every key, workspace and build of your account shares one LeanWarp spending
limit, which you set in the dashboard (or choose Unlimited). An agent reads what
new work can spend with the `budget` tool before long or parallel work. If you
give the agent a stricter limit for its workspace, it passes it to `connect` as
`max_spend_microusd` ($1 is 1,000,000), on the first connect: only you change it
then, in the dashboard. An agent can set an optional task total for a workspace
with `set_budget`. It reserves no credit. When a limit stops work, the
agent keeps finished results, says which limit stopped it and asks whoever
controls that limit; it never switches keys or folders to continue.
