<h1><img src="https://raw.githubusercontent.com/Isagoge-Labs/LeanWarp-SDK/main/docs/assets/leanwarp-banner.svg" alt="LeanWarp by Isagoge Labs" width="960"></h1>

LeanWarp is hosted Lean 4 for formal verification. It checks and verifies proofs
on workers that stay warm between edits, against Mathlib or the exact libraries
your Lake project pins, private GitHub repositories included. This SDK is how you
and your agents use it: the `leanwarp` command, an MCP server and a Python
library.

On [LeanLoopBench](https://github.com/Isagoge-Labs/LeanLoopBench), 10 real agent sessions across multiple real-world Lean projects, replayed three times each, took an average of 1:07:15 on LeanWarp against 2:32:10 with a warm local lean-lsp-mcp (2.26×).

**[Get started](https://isagoge.in/leanwarp/docs/getting-started)** · [Agent setup](https://isagoge.in/leanwarp/docs/agents) ·
[Reference](https://isagoge.in/leanwarp/docs/reference) · [HTTP API](https://isagoge.in/leanwarp/docs/http-api) ·
[Documentation](https://isagoge.in/leanwarp/docs) · [Website](https://isagoge.in/leanwarp)

<!-- mcp-name: io.github.Isagoge-Labs/leanwarp -->

## What it does

| Operation | What you get | CLI |
| --- | --- | --- |
| Check | Lean's errors and warnings for a file. While you edit, `--draft` goes on from your edit instead of starting over, and `--draft --through edit` answers as soon as the proof you changed is checked. | `leanwarp check` |
| Inspect | Lean’s goals and hypotheses at a tactic or proof hole. | `leanwarp inspect` |
| Try tactics | Several tactics at a `sorry` or `?_`, each on its own: which close it, which fail, and, with `--goals`, the goals each leaves. The file is not edited. | `leanwarp try-tactics` |
| Verify | Whether a declaration proves exactly the statement you give, checked by Lean's kernel. | `leanwarp verify` |
| Holes | Every `sorry` and `?_` in a file, with its position, and the goals of the first 16. | `leanwarp holes` |
| Proof states | Every tactic in a file with its goals before and after, a page at a time, in one call instead of one `inspect` per tactic. | `leanwarp proof-states` |
| Suggest | A tactic that closes a hole, found by LeanWarp and accepted only if nothing else changes and the proof gains no unproved lemma or extra axiom. `apply` writes it into the file. | `leanwarp suggest`, `leanwarp apply` |
| Sorry to lemma | The proof of each theorem that still has a `sorry` moved into a new named lemma the theorem then uses; the lemma keeps its `sorry`. `apply` writes it. | `leanwarp sorry2lemma` |
| Have to lemma | Each named `have` in a theorem's proof moved into its own lemma, which the `have` then uses. `apply` writes it. | `leanwarp have2lemma` |
| Simplify proofs | Theorem proofs replaced by shorter tactic proofs that still check. `apply` writes it. | `leanwarp simplify-proofs` |
| Repair proofs | Try tactics on `sorry` holes within the repair limit and time budget. If `source_changed` is true, run `apply`, then `check` to see what remains. | `leanwarp repair-proofs` |
| Declarations | The declarations a file adds, with their types and dependencies; for those you name, also how each dependency is used, the module that provides it, and the axioms behind it. | `leanwarp declarations` |
| Check files | Up to 64 files checked in one operation. | `leanwarp check-files` |
| Verify batch | Up to 64 inline proofs checked in one operation, without uploading them as files; each result keeps its `custom_id`. | `leanwarp verify-batch` |
| Analyze | A Lean program of yours, or LeanWarp's `exports`, run over the built modules of the project or its packages (such as Mathlib), its records kept as JSON Lines on your machine; a rerun continues where it stopped. | `leanwarp analyze` |
| Verify a dataset | Every proof in a dataset verified against its own statement, over several workspaces, with verdicts streamed to a file and a rerun resuming where it stopped. | Python `verify_many` |

For a hole-free proof in `Main.lean`, inspect the start of `exact` on line 2.

```lean
example (h : True) : True := by
  exact h
```

`leanwarp inspect Main.lean --line 2 --column 3` shows the goal `True` and
the hypothesis `h : True`. A `goal_status` of `no_goals` means the selected
tactic state has no remaining goals. With `omitted`, the goals did not fit
and `context_omitted.goal_contexts` gives their count.

`--tactic-timeout` (`timeout_ms` in MCP, Python and the HTTP API) bounds each tactic:
30,000 ms by default, and at most 60,000.
Tactic trials default to 30 seconds plus the sum of those tactic
budgets and 1 second, rounded up and bounded to 120–600 seconds. An explicit
operation limit shorter than the sum scales down the per-tactic budgets.

The [reference](https://isagoge.in/leanwarp/docs/reference#commands)
lists every command and option; `leanwarp skill --reference` prints it.

LeanWarp returns a rewritten file only after checking it: no errors, every
statement unchanged, nothing added but the reported lemmas, and every theorem a
repair or simplification edits complete, with no axiom beyond Lean's own.

## Set up in three steps

New connections require LeanWarp SDK 0.2.24 or later.

**1. Install.** In a terminal, with [uv](https://docs.astral.sh/uv/getting-started/installation/):

```sh
uv tool install leanwarp && leanwarp setup
```

This installs the `leanwarp` command and its MCP server from
[PyPI](https://pypi.org/project/leanwarp/). `leanwarp setup` adds the LeanWarp
skill and MCP server to Claude Code, Codex, Cursor and Antigravity where they are
installed, and the skill to `~/.agents/skills` if that folder exists; `leanwarp
setup --remove` takes them out again. It runs on Linux, macOS and WSL, with Python
3.10 to 3.14. You don't need Lean installed: LeanWarp runs Lean and Mathlib for
you.

Or paste this into your agent:

> Install LeanWarp: run `uv tool install leanwarp && leanwarp setup`, then ask me
> to sign in.

Already have LeanWarp 0.2 from GitHub? Its `leanwarp-sdk` tool owns the
`leanwarp` command, so replace it instead:

```sh
uv tool uninstall leanwarp-sdk && uv tool install leanwarp && leanwarp setup
```

**2. Sign in**, in your own terminal:

```sh
leanwarp auth login
```

It opens the dashboard to create an API key; paste the key at the hidden prompt.
Never paste it into an agent conversation. Then restart your agent.

**3. Connect**, in your Lean project's folder:

```sh
leanwarp connect
```

When a new release is out, results include `update_available`; run
`leanwarp update` to upgrade and refresh the installed skills. An MCP server
launched with the installed `leanwarp` command picks up compatible updates between
calls. A separate `uvx` installation has its own version.

## Quick start

Save [LeanWarpExample.lean](https://github.com/Isagoge-Labs/LeanWarp-SDK/blob/main/examples/lean-4.35/LeanWarpExample.lean) by itself in a
folder outside any Lake project and run these commands there. Plain files build
nothing. Checking them, and the worker `connect` starts, use prepaid credit.

```sh
leanwarp doctor              # which environment this project runs on
leanwarp connect             # create the project's workspace
leanwarp check LeanWarpExample.lean
```

If a command returns `success: null` (exit `3`), run `leanwarp wait` until it
finishes before submitting another operation. Then verify:

```sh
leanwarp verify LeanWarpExample.lean \
  --declaration add_zero_example --target '∀ n : Nat, n + 0 = n'
```

Wait for that operation to finish too, then run `leanwarp stop` when you are done.

A terminal shows a short result. Piping output or passing `--json` prints one
JSON object. Automatic builds and busy workspaces count toward `--wait`. If that time
runs out before submission, repeat the command to rejoin a build or retry.
If it was submitted, use `leanwarp wait`.

JSON results start with `success`: `true` when
the check passed or the proof was verified (a draft check passes even with `sorry`),
`false` when it did not, and `null`
while the work is still running, in which case run `leanwarp wait`. `decided` is
`false` when there was no verdict (a timeout, or a check LeanWarp could not
complete): retry it when `failure.retryable` is true, rather than changing the
proof. For `lean_crash`, Lean crashed while checking the file. Inspect the
latest edits before checking again. For `missing_lake_input`, build locally or
move the data into a Lean module. For `incomplete_reading`, Lean stopped reading
the source before its end (for example at `#exit` or an `import` after the
header). For `resource_limit`, follow `failure.message` (when
the file's imports did not fit the worker's disk, the proof is not the cause, and
the message says how to check it again).
The exit code says the same thing: `0` passed, `1` did not pass, `2` the command
failed, `3` still running, `4` no verdict. For `connect`, exit `3` means only its
wait ended: run `connect` again, not `wait`.

In CI, `leanwarp connect --ephemeral`, which uses the base you already built,
`leanwarp check --all --no-cache` and, always last,
`leanwarp stop --delete` check the project's libraries and every file changed
since its base, and leave nothing behind; see the
[GitHub Actions recipe](https://isagoge.in/leanwarp/docs/getting-started#6-check-a-project-in-ci).

## Use with an agent

Give your agent the project directory and this instruction:

> Run `leanwarp skill` and follow it. Use LeanWarp to check this Lean project
> and verify proofs against their intended statements. Reuse the workspace
> while you edit, and run `leanwarp stop` when all the work is done, not after
> each round.

For MCP clients, add the server `leanwarp --project /absolute/path/to/project mcp`,
or `uvx leanwarp --project /absolute/path/to/project mcp`
without installing. It uses the same key and project state as the CLI. See [agent setup](https://isagoge.in/leanwarp/docs/agents).
Keep API keys out of prompts, source files and tool arguments.

## Your project and its environment

An **environment** is the Lean toolchain and built libraries your proofs compile
against. You don't pick one from a list: your project defines it.

- **Plain `.lean` files** outside any Lake project run on a ready-built Mathlib
  on the newest stable Lean version LeanWarp serves with Mathlib, or the version a
  `lean-toolchain` beside them names. Nothing to build. A Lean version marked
  "(no Mathlib)" on the environments page runs plain files only with
  `--no-mathlib`. Use `leanwarp connect --no-mathlib` for core Lean alone
  (`Init`, `Std` and `Lean`). The choice is never read from
  the files' imports.
- **A Lake project** runs against the Lean toolchain and libraries it pins:
  `leanwarp connect` sends its `lean-toolchain`, lakefile, `lake-manifest.json`
  and any path dependencies, LeanWarp builds the pinned libraries once, and
  every later `connect` with the same inputs reuses them while the environment
  exists.
  Run LeanWarp from the project's main folder, where its lakefile is, and give
  file paths from there, such as `sub/A.lean`. If a session is open in a folder
  inside the project, run `leanwarp stop` there, then `leanwarp connect` from the
  main folder.
  Lake never runs on your machine. The project's own files are built too, as its
  [base](#the-base-of-a-lake-project). A path dependency sends its files except
  what its own `.gitignore` and `.leanwarpignore` leave out, build outputs,
  version control and credential files; `leanwarp files --dependencies` lists
  them. Its libraries are the ones its lockfile pins, so `--no-mathlib` is
  refused there: for some libraries but not Mathlib, make a Lake project that
  requires only those.
- **Private GitHub dependencies** are built like the rest once you connect them
  in the [dashboard](https://isagoge.in/dashboard), under Private repositories,
  with a GitHub account that administers them. Until then `connect` stops with
  `grant_required`; once access is connected, run `leanwarp connect --retry`.

`connect` waits up to four hours for a build; `--timeout SECONDS` changes that.
If the wait ends first (exit `3`, `connect_timeout`), run `connect` again with
the same inputs: if a build is under way, it rejoins it and answers any files
it asks for.
If a build fails, the error names the package or file; fix it locally and run
`leanwarp connect --retry`. `leanwarp environments` lists your environments.
An environment that has had no workspace for 7 days is deleted; connecting again rebuilds it. A stopped or disconnected workspace still keeps its environment.

A workspace stays on its environment. To switch plain files between Mathlib and
core Lean, run `leanwarp stop`, `leanwarp disconnect`, then `leanwarp connect`
with or without `--no-mathlib`; results from one environment are not reused in
the other.

Only your `.lean` files are uploaded to the workspace. `leanwarp files` lists
what the next command would upload; patterns in `.gitignore` and
`.leanwarpignore` leave files out.

### The base of a Lake project

The first `leanwarp connect` uploads every `.lean` file of a Lake project once and
builds it. That is the project's **base**; it never changes. A workspace holds only
what differs from it, so you can edit, add, rename and delete files, or switch Git
branches, and only the differences are sent.

- `leanwarp connect` uses the base there is, or builds the first one.
- `leanwarp connect --new-base` builds a new one from the files as they are, for
  every folder that uses that base. Run it when you are asked to, or when many files
  differ. Workspaces that are open keep the base they have.
- `leanwarp connect --base NAME` uses a separate base, such as for a pull request's
  code. It never changes the default one.
- `leanwarp connect --no-build` builds nothing. `--ephemeral`, for CI, implies it
  unless `--base` names a separate base.

After dependency or toolchain changes the next proof command or sync tries to
reuse a matching base for free. Otherwise a lasting connection made with builds
enabled rebuilds by default within prepaid credit and any shared limit. The
command announces when a rebuild starts, and deletes the replaced workspace, if
this folder created it with builds enabled, once the new one exists and no other
checkout has used it since. A workspace
limit prevents automatic switching. If asked to authorize a rebuild, use `leanwarp connect --new-base`.
The replacement gets a separate cap no higher than the old remainder. The old
workspace keeps its allowance.

Bases belong to your account and are found by the project's package name, so a
base may have been built from another project of the same name. If a dependency,
the configuration or a file the build read differs from the base, `connect` stops
with `base.changed`, names what differs and builds nothing. A separate or a new base
is charged from prepaid credit; [Getting started](https://isagoge.in/leanwarp/docs/getting-started#2-choose-a-project)
gives the steps for each, and for when `changed` names only `LeanWarp`.

A base holds up to 4,096 `.lean` files and 128 MiB, 8 MiB each. The differences are
limited to 1,024 paths and 4 MiB. For more, email contact@isagoge.in.

`leanwarp cancel` stops a base build of this project while it runs, also from another
terminal while `connect` waits for it. `leanwarp delete-environment ID` shows what
deleting an environment (its built libraries and base, from `leanwarp environments`)
takes with it: the workspaces that use it. It deletes them only when run again with
`--confirm-workspaces N`. A later `connect` builds a new one, charged from prepaid credit.

In a Lake project, a draft check (`check --draft`, `check-files --draft`), `inspect`,
`try-tactics`, `holes` and `proof-states` may
reuse an older build of an imported file that reads another file as text (such as
with `include_str`). A strict check, `verify` and every other operation never do.
Files that Lean reads while compiling, such as with `include_str`, are not
uploaded, so a check that needs one fails with a message saying so. The
[reference](https://isagoge.in/leanwarp/docs/reference#the-base) says which imports
a strict check or `verify` builds again after an edit.

### What a build reads

If your lakefile reads files outside the project, `connect` answers those reads
while the build runs, so keep it running until it finishes. It answers only
inside your path dependencies, except what their ignore files leave out, and the
directories listed in `.leanwarpread` at the project's top level, one per line
relative to it (such as `../shared`); any other read stops the connect and names
the file. A sibling path dependency such as `../shared` can be built. If the configuration
needs to read outside the project when a worker loads it, or the build observes a
named input two or more levels up, the build stops with
`configuration_not_reproducible` and names the path.

Each dependency's default libraries are built. Name another with `--library
package/Target` (repeatable; `libraries=["mathlib/Archive"]` in Python), such as
`leanwarp connect --library mathlib/Archive`. Other libraries change the base:
run `leanwarp stop` and `leanwarp disconnect`, then `leanwarp connect --library
package/Target --new-base`, repeating the original `--base` and every other
`--library`. The new workspace counts spending from zero: for a total the user gave
for the whole task, pass `--max-spend` with what is left of it. The
[reference](https://isagoge.in/leanwarp/docs/reference#environments) covers local
Git dependencies, `copy = true` and the configuration files a build seals.

### Lean versions

LeanWarp serves the Lean 4 stable versions and release candidates from
v4.26.0-rc1 that `leanwarp versions` lists, no nightlies, and adds new versions
once they pass its checks. A Lake
project's `lean-toolchain` must name one; `connect` refuses any other with
`unsupported_toolchain` before anything is built or charged. `leanwarp doctor`
shows whether your project's toolchain is supported. The ready-built Mathlib
environments are
[listed on the website](https://isagoge.in/leanwarp/docs/environments). To start
a new Mathlib project, copy one of the
[examples](https://github.com/Isagoge-Labs/LeanWarp-SDK/tree/main/examples). If
you need a Lean version that isn't supported,
[open an issue](https://github.com/Isagoge-Labs/LeanWarp-SDK/issues) with your
project's `lean-toolchain`.

## Python

Install the library in your application's environment with `uv add leanwarp`
(or `pip install leanwarp`). To verify a dataset, give each proof its own
statement:

```python
from leanwarp_cloud import load_client

items = [
    {
        "id": "sq-1",
        "proof": "import Mathlib\ntheorem t (x : ℝ) : 0 ≤ x ^ 2 := by positivity",
        "target": {
            "context": "import Mathlib",
            "statement": "∀ x : ℝ, 0 ≤ x ^ 2",
            "declaration": "t",
        },
    },
]
with load_client() as client:
    # The ready Mathlib environment. Save its ID and pass the same one to resume.
    environment_id = client.toolchain_environment()["environment_id"]
    summary = client.verify_many(
        items, output="verdicts.jsonl", environment_id=environment_id
    )
```

Each verdict is written to `verdicts.jsonl` as it arrives. If the run stops,
run it again with the same `output` and `environment_id`: finished items are
skipped, and a chunk that was running is recovered from the `.journal` file
beside it where it can be (the reference says when). Proofs may
import the environment's packages but not a project's own modules; for a Lake
project's libraries, use its `environment_id` from `leanwarp environments`.
`ProjectSession` drives a project the way the CLI does,
and `AsyncLeanWarpCloud` offers every client method as a coroutine; see the
[Python reference](https://isagoge.in/leanwarp/docs/reference#python).

## Billing

You pay from prepaid credit, billed by the second while a worker runs. Run
`leanwarp resources` to see the published worker's starting minute price, whether
charges depend on usage, startup credit hold and idle timeout. LeanWarp selects
the worker. In the [dashboard](https://isagoge.in/dashboard), the account owner
sets one LeanWarp spending limit that every key, workspace and build shares, or
chooses Unlimited: then any agent can use all available credit, including credit
added later. `leanwarp budget` shows what new work can still spend and who can
change each limit. Use `leanwarp connect --max-spend 2` to give a new workspace a
$2 limit of its own, which only the owner changes; an agent can set a task limit
with `leanwarp budget set 2`. Building a Lake project's environment and base
counts toward the shared limit, not a workspace's. Reusing a ready environment
or base is free. Reconnecting without `--max-spend` keeps the saved limit.

When the worker uses usage billing, CPU and RAM charges increase independently
above their reserved baselines. The starting rate is a paid minimum while the
worker runs, including idle time.
Otherwise, the listed minute rate applies for the time the worker runs. Existing
workspaces keep their saved billing terms.

Connecting usually starts your project's worker, except in CI or with
`LEANWARP_EARLY_START=off`. Shared checks use that worker. A verification that
needs a worker of its own stops the unused one first. A shared worker stays warm
between calls and stops when left unused. Run `leanwarp stop` when finished;
closing the SDK client or your terminal does not stop it. Unused held credit is
released once shutdown and final usage are confirmed. Stopping keeps your uploaded
files and completed results; the next operation reconstructs the worker.

LeanWarp is in beta. For larger workers, higher limits or a custom
setup for your team, email contact@isagoge.in or tell us with `leanwarp feedback`.

## Concepts

| Term | Meaning |
| --- | --- |
| Environment | The Lean toolchain and libraries a workspace uses, and a Lake project's base. Plain Lean files use a ready environment with Mathlib, or core Lean alone with `--no-mathlib`. |
| Workspace | Your project's files on LeanWarp. One per folder, so each Git worktree has its own. |
| Worker | The machine that runs Lean for a workspace. It starts when you connect or run an operation, and stays warm. |
| Operation | One request, such as a check or a verification, and its result. |
| Revision | A numbered version of the workspace's files. Each result names the one it checked. |
| Receipt | The part of a verification result that records exactly what was checked. |

## Documentation

| Start here | Reference |
| --- | --- |
| [Verify your first proof](https://isagoge.in/leanwarp/docs/getting-started) | [Commands](https://isagoge.in/leanwarp/docs/reference#commands) |
| [Set up an agent with the CLI or MCP](https://isagoge.in/leanwarp/docs/agents) | [Results and exit codes](https://isagoge.in/leanwarp/docs/reference#results) |
| [Use the Python library](https://isagoge.in/leanwarp/docs/reference#python) | [Recover an interrupted request](https://isagoge.in/leanwarp/docs/reference#recovery) |
| [Call the HTTP API directly](https://isagoge.in/leanwarp/docs/http-api) | [Credentials, credit and limits](https://isagoge.in/leanwarp/docs/reference#credentials-credit-and-limits) |

The agent instructions ship with the package: `leanwarp skill` prints the
workflow and `leanwarp skill --reference` the full reference. Run
`leanwarp --help` or `leanwarp COMMAND --help` for arguments.
