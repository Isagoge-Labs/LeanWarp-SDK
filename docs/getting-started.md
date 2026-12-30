# Getting started

This guide takes you from an API key to a verified proof in a few minutes. You
need the `leanwarp` command, but you don't need Lean on your machine. Install it
with [uv](https://docs.astral.sh/uv/getting-started/installation/), on Linux,
macOS or WSL with Python 3.10 to 3.14:

```sh
uv tool install leanwarp && leanwarp setup
```

If your shell can't find `leanwarp` after you install it, run
`uv tool update-shell` and open a new terminal.

You can check whether a project will run on LeanWarp before you sign up: run
`leanwarp doctor` in the project's folder. Without a key, it compares your
project with the environments LeanWarp offers. It uploads nothing.

New connections require LeanWarp SDK 0.2.24 or later. Check your installed version with `leanwarp --version`, and run `leanwarp update` if it is older.

## 1. Sign in

Run this in your own terminal:

```sh
leanwarp auth login
```

It opens the [dashboard](https://isagoge.in/dashboard?section=keys), where you
create an API key. Paste the key at the prompt; it stays hidden as you type. Add
`--no-browser` to print the link instead of opening it.

In CI or other automation, set `LEANWARP_API_KEY` from your secret manager
instead. Never put a key in a source file or in a conversation with an agent.

Commands that run Lean use prepaid credit, which you add in the dashboard.

## 2. Choose a project

LeanWarp uploads only your `.lean` files to a workspace. It runs them in your
project's own **environment**, built once from what a local `lake build` reads:
`lean-toolchain`, the lakefile, `lake-manifest.json`, any path dependencies and the
project's own `.lean` files.
A path dependency sends its files except what its own `.gitignore` and
`.leanwarpignore` leave out, build outputs, version control and credential
files; `leanwarp files --dependencies` lists them. LeanWarp fetches pinned Git
dependencies itself and never runs Lake on your machine. To see the supported
Lean toolchains:

```sh
leanwarp versions
```

For a first proof, create an empty folder outside any Lake project. Save this as
`LeanWarpExample.lean` in that folder:

```lean
theorem add_zero_example (n : Nat) : n + 0 = n := by
  rfl
```

From that folder run:

```sh
leanwarp connect
```

Plain Lean files use a ready environment with Mathlib. Connecting them
builds nothing. It starts a worker, so the first check is quicker. A worker uses
prepaid credit while it runs, and stops when left unused. If your files
need only core Lean (`Init`, `Std` and `Lean`), `leanwarp connect --no-mathlib`
connects them without Mathlib instead, and the worker starts faster. LeanWarp
does not read this choice from your imports: in such a workspace, `import
Mathlib` fails with Lean's `unknown module prefix 'Mathlib'`. To switch later,
run `leanwarp stop`, `leanwarp disconnect` and `leanwarp connect` again.

**Using your own Lake project?** Run LeanWarp from its main folder, where its
lakefile is, and give file paths from there, such as `sub/A.lean`. If a session is
open in a folder inside the project, run `leanwarp stop` there, then
`leanwarp connect` from the main folder. A Lake project connected with an SDK
before 0.2.15 must connect again: run `leanwarp stop`, `leanwarp disconnect`,
then `leanwarp connect`. Run `leanwarp doctor` to check
the toolchain. `leanwarp connect` uses prepaid credit to build the project's
environment and base, and reuses a matching ready one for free. An environment that has had no workspace for 7 days is deleted; connecting again rebuilds it. A stopped or disconnected workspace still keeps its environment. The build counts
toward the account's shared spending limit and credit, not a workspace's limit;
`leanwarp budget` shows what new work can spend.
`--no-mathlib` is refused on a
Lake project, whose libraries are the ones its `lake-manifest.json` locks; for
some libraries but not Mathlib, make a Lake project that requires only those.

A Lake project needs a `lake-manifest.json`, except one whose lakefile requires no
other package: LeanWarp supplies that one's. For any other, use the manifest the
project keeps, or ask its maintainer for one: making a new one can move the versions
it pins. Git dependencies use pinned commits. To use a private GitHub repository,
connect it in the dashboard with a GitHub account that administers it. If access
is paused, reconnect it there to use your existing workspaces again. Disconnecting the
repository, removing LeanWarp's access to it on GitHub, or suspending or uninstalling the
LeanWarp GitHub App deletes the environments built with that repository and the workspaces
that use them. Path dependencies are sent by content. If a build fails, fix the reported
problem and run `leanwarp connect --retry`.

Each dependency's default libraries are built. To use a module from another of
its libraries, name that library when connecting, such as
`leanwarp connect --library mathlib/Archive` (repeatable). Other libraries change
the base: run `leanwarp stop` and `leanwarp disconnect`, then connect with the
`--library` options you need and `--new-base`.

`.leanwarp/` holds this project's connection. It has a `.gitignore` of its own, so
git leaves it out.

The first connect also uploads every `.lean` file of a Lake project and builds it.
That is the project's **base**, and it never changes. The workspace holds only what
differs from it, so a sync sends only the files you edit, add or delete, on any Git
branch. A module that does not compile is left unbuilt: the connect reports how many
were built (`project`).

| Command | Base |
| --- | --- |
| `leanwarp connect` | Uses the project's base, or builds the first one. |
| `leanwarp connect --new-base` | Builds a new one from the files as they are, for every folder that uses it. Open workspaces keep theirs. |
| `leanwarp connect --base NAME` | Uses the separate base of that name, or builds it from the files as they are if there is none, such as for a pull request's code. The default one is untouched. |
| `leanwarp connect --no-build` | Uses the base there is, and builds nothing. |

After a change to the toolchain, lakefile, manifest or path dependencies, the next
sync or proof command reuses a matching base for free when one exists.
Otherwise a lasting connection made with builds enabled prepares a separate
base by default. Prepaid credit and any shared limit apply. If either cannot
cover the start, check `leanwarp budget` before retrying. The command announces
when a rebuild starts. Other folders keep their bases.
A switch stops the old worker only when idle, creates a workspace, and then
deletes the old workspace with its files and results, if this folder created it
on a connection with builds enabled and no other checkout has used it since (then
it stays, and the command says so). One this folder attached to with `connect
--workspace ID` stays. Another folder attached to a deleted workspace gets
`workspace_gone` and runs `leanwarp disconnect`, then `leanwarp connect`. If the
new workspace cannot be created, the old one stays. If the deletion fails, the
command says so and goes on. A workspace limit, including one set by an agent,
prevents an automatic switch because the limit belongs to that workspace.

If the command stops with `base.changed`, it names the changed inputs. To authorize
a build and replace the named base, run `leanwarp connect --new-base`. On a connected
Lake project with changed inputs this keeps the selected libraries and caps the
new workspace at the old limit's available remainder, if any. The two limits
are independent. Reopening the old workspace can spend its remainder too.
Temporary workspaces stay on their original base.

Automatic preparation counts toward `--wait`. On `connect_timeout` (exit 3),
repeat the command to rejoin the build. You can also run `leanwarp sync`
until it finishes, then retry the proof command.

Bases belong to your account and are found by the project's package name, so a
base may have been built from another project of the same name. If a dependency,
the configuration or a file the build read differs from the base, `connect` stops
with `base.changed`, names what differs and builds nothing.
When connecting a fresh folder, choose which base to build. `leanwarp connect --base NAME` builds a separate base and leaves the other as
it is. `leanwarp connect --new-base`, with `--base NAME` for a base other than
`default`, replaces that base for every folder that uses it, another project's of
the same name included. If `base.changed` names only `LeanWarp`, LeanWarp was updated
and your files did not change, so there is nothing to choose: after `leanwarp stop` and
`leanwarp disconnect` if connected, rebuild the base with `leanwarp connect --new-base`
(with `--base NAME` for a base other than `default`).
Give your `--max-spend` if you set one, and repeat every
`--library PACKAGE/TARGET` from the original connect. A connect without `--base`
always means `default`. End an `--ephemeral` workspace with `leanwarp stop --delete`
instead. It stays on its original base.

A base holds at most 4,096 `.lean` files and 128 MiB, 8 MiB each. The differences are
at most 1,024 paths and 4 MiB; plain files, which have no base, have the same limit.
If too many files differ, build a new base. For more, email contact@isagoge.in.

In a Lake project, a draft check (`check --draft`, `check-files --draft`), `inspect`,
`try-tactics`, `holes` and `proof-states` may
reuse an older build of an imported file that reads another file as text (such as
with `include_str`). A strict check, `verify` and every other operation never do.
Files that Lean reads while compiling, such as with `include_str`, are not
uploaded, so a check that needs one fails with a message saying so. The
[reference](../src/leanwarp_cloud/skills/leanwarp/references/usage.md#the-base) says which imports a strict check or `verify` builds
again after an edit.

The Lean options your `lakefile` sets, such as `maxSynthPendingDepth`, apply to
every check and verification, as Lake would apply them, when LeanWarp supports them.
Others, including options that could weaken checking such as `debug.*` and
`warn.sorry`, are not applied: `leanwarp status` lists them under
`lean_options_ignored`. Each file is checked with the options of
the library or executable that holds it, so `check-files` and `check --all` run
files whose options differ as separate operations, and the first file after a
change of options loads its imports again. A file that no library holds, that
several hold with different options, or whose library the lakefile does not name
plainly (as with computed `globs`) gets only the options all your libraries share.
A result names the options your lakefile sets that a file was checked without in
`lean_options_ignored` (for a batch, on that file's row): such a file's result can
differ from `lake build` in either direction, passing where Lake fails it or failing
where Lake passes it, as with a test that expects a specific message.
Where a file's library sets `warningAsError`, a check that Lean accepts with a warning
fails, as `lake build` fails it: the file is `rejected` with `failure.kind`
`warning_as_error`, and the command exits non-zero. A draft check's "declaration uses
`sorry`" warning does not count. A file whose own source names `warningAsError` keeps
Lean's verdict, and `lean_options_ignored` names the option for it. This verdict is
the SDK's, made in the folder that submitted the check: the stored result, the HTTP API
and another folder's client keep Lean's `ok`. A `lakefile.lean`
must write its options as literal lists, or earlier `Array LeanOption` definitions of them,
for the SDK to read them from your local file. An option set as `-Dname=value` in
`moreLeanArgs` or `weakLeanArgs` is read as Lake reads it, and `leanOptions` win over it.
If LeanWarp cannot read every option the lakefile sets, such as a `-D` written apart from
its value, it applies none and lists `leanOptions` there, and every check's
`lean_options_note` says so, on stderr too, with how to write them.

`leanwarp files` lists the files the next command would upload: before a Lake project's
first connect, all of them; after it, those that differ from its base. Environment inputs are sent separately. Files listed in `.gitignore` are left
out. To leave out more, such as an archive folder, list it in
`.leanwarpignore` in the project's root, using the same syntax as `.gitignore`
(`archive/`).

## 3. Check and verify

Check the file from step 2:

```sh
leanwarp check LeanWarpExample.lean
```

The CLI shows text on a terminal. Use `leanwarp --json check FILE` for the same
JSON a pipe receives. If the workspace is busy, the command waits within
`--wait`. A timeout before submission means you can retry. Once an operation
starts, use `leanwarp wait` to collect it.

Each command waits up to 30 seconds. If the check returns `success: null`
(exit code `3`), run `leanwarp wait` to wait for that same check to finish;
don't submit it again. If it fails, fix the reported errors and check again.

Once the check succeeds, verify that the theorem proves the statement you mean:

```sh
leanwarp verify LeanWarpExample.lean \
  --declaration add_zero_example --target '∀ n : Nat, n + 0 = n'
```

The first check may wait for the worker to finish starting. Later checks reuse it. Each
command uploads the files you changed, waits up to 30 seconds and prints the result. With `--json` it looks like this (shortened):

```json
{
  "success": true,
  "decided": true,
  "kind": "verify_target",
  "state": "completed",
  "revision": 1,
  "result": {
    "result": {
      "file": "LeanWarpExample.lean",
      "status": "ok",
      "receipt": {
        "policy": "fixed_target_kernel_check_v3",
        "candidate_declaration": "add_zero_example"
      }
    }
  },
  "execution": {"worker": "warm"},
  "timing": {"queued_ms": 3, "worker_ms": 41, "upload_ms": 18, "run_ms": 612}
}
```

How to read it:

- `success` is `true` when the check passed or the proof was verified, and
  `false` when it wasn't (a draft check passes even with `sorry`). Lean's messages
  are in `result.result`.
- `decided` is `false` when there was no verdict: the check timed out
  (`timeout`), LeanWarp could not complete it (`infrastructure_failure`) or it
  was not checked (`not_checked`). The exit code is then `4`: run it again when
  `failure.retryable` is true, rather than changing the proof. A wrong proof is
  `decided: true` with exit code `1`.
- A strict check takes libraries your environment built (its own Mathlib, CSLib
  or a path package) as built, as a local `lake build` does: their proofs are not
  re-checked, though a `sorry` or an extra axiom your file uses from them still
  fails it. When the file's imports reach one, the pass names them in
  `result.result.trusted_packages`, and `trusted_libraries` says so in one line,
  with the command that re-checks them: the same check with `--recheck-libraries`.
  That takes as long as the proof's use of them is deep: seconds for most proofs,
  over a minute for very deep ones over your own Mathlib.
- If the command takes longer than the wait, `success` is `null` and the exit
  code is `3`. Run `leanwarp wait` to get the result. Don't run the command
  again.
- `execution` says what LeanWarp reused. Here, `"worker": "warm"` means a worker
  that was already running, with Lean loaded, ran the check.
- `timing` says where the time went.

While you edit, use `leanwarp check --draft LeanWarpExample.lean`. The worker
keeps the file open, so after each edit Lean goes on from the edit instead of starting
over, and `sorry` is just a warning.

In a longer file, ask only about the proof you are working on:

```sh
leanwarp check --draft --through edit Foo.lean
leanwarp try-tactics Foo.lean --line 14 --column 5 --goals --tactic simp --tactic 'cases h'
```

The first stops after the theorem you just changed. Its `status` is then `partial`, which
is never a pass: with it, exit code `4` means there is no error down to there, `1` that
there is one. If that theorem is the file's last, you get an ordinary draft result instead.
The second shows the goals at a `sorry` and the goals each tactic would leave, without
editing the file. Neither usually waits for the rest of the file. A draft that cannot
reuse the worker's earlier check of the file reads all of it: `coverage.complete` is
then true and `coverage.reused_commands` 0.

A plain `check` rechecks the whole file, as a final build would. Run it, or `verify`,
when you're done.

## 4. Verify a Mathlib statement

When the statement needs Mathlib or your own definitions, put what it needs in a
context file. Save this as `SqNonneg.lean`:

```lean
import Mathlib

theorem sq_nonneg_example (x : ℝ) : 0 ≤ x ^ 2 := by
  positivity
```

and save the statement's imports as `statement-context.txt`:

```lean
import Mathlib
```

Then verify:

```sh
leanwarp verify SqNonneg.lean --declaration sq_nonneg_example \
  --target '∀ x : ℝ, 0 ≤ x ^ 2' --context-file statement-context.txt
```

LeanWarp reads the statement on its own, with only that context, and checks the
proof against it with Lean's kernel, in a separate checker that never runs your
source. So the proof can't change what the statement means. The context may
import your environment's packages, such as Mathlib or a library your project
depends on, and hold definitions you supply directly. It cannot import your
project's modules. The checker re-checks with Lean's kernel what the statement and
the proof use from packages built for your account, and the receipt names those
packages in `account_packages`. What such a package defines means what the package
says, as when you build it yourself. Proofs that use `sorry`, `admit`, `native_decide` or new
axioms are rejected.

### Verify a whole file against a specification

To check many theorems in one pass, state them in a file of their own, each with `sorry`
for its proof. Save this as `Challenge.lean`:

```lean
import Mathlib

theorem sq_nonneg_example (x : ℝ) : 0 ≤ x ^ 2 := sorry
theorem two_mul_example (x : ℝ) : 2 * x = x + x := sorry
```

Then check that `SqNonneg.lean` proves all of them, exactly as stated:

```sh
leanwarp verify SqNonneg.lean --against Challenge.lean
```

Here it does not, and the answer says so for each theorem: one is verified, and the other
is missing from the file. The command passes only when every theorem is verified. Like a
context file, a challenge may import your environment's packages and hold its own
definitions, not import your project's modules. `--theorem NAME` checks only the theorems
you name.

### Verify a dataset of proofs

From Python, `verify_many` checks each proof against its own statement and
writes one JSON line per verdict as it arrives:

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
        items, output="verdicts.jsonl", environment_id=environment_id, workspaces=4
    )
```

If the run stops, run it again with the same `output` and `environment_id`:
written items are skipped, and a chunk that was running is read back where it can
be, never charged again; one that cannot be is run, and charged, again only with
`rerun_lost=True`. A resumed run must give each item the same proof and target,
and the same `strict`, `timeout`, `timeout_seconds` and `recheck_libraries`; if
any differ, it stops before sending anything, so write changed items to a new
`output`. An output is verified in one environment: once its first proof chunk is
journaled or a verdict written, a resumed run with another `environment_id`, or
with workspaces in another, is refused. One run at a time uses an output; a
second one started meanwhile is refused at once. Each line keeps the item's `id`, `passed`,
`decided`, `environment_id`, the `target_sha256` of the statement it was checked
against and the `input_sha256` of its proof, target and settings. `decided` is
false for `timeout`, `infrastructure_failure` and `not_checked`: no verdict was
reached, and the summary counts these as `undecided`, not `failed`. An
`unchecked_packages` entry is decided and counted in `failed`. A resumed run
skips them too, so write those items to a new `output` to try them again.
`AsyncLeanWarpCloud` offers every client method as a coroutine.

## 5. Stop the worker

```sh
leanwarp stop
```

A worker also stops by itself after it has been idle for a while;
`leanwarp resources` shows how long. You pay for the time it runs, idle minutes
included, so stop it when you're done. Closing your terminal does not stop it.

Stopping keeps your uploaded files and results in the workspace. The next
command starts a new worker.

## 6. Check a project in CI

Three commands check a project in a fresh checkout and leave nothing behind:

- `leanwarp connect --ephemeral` creates a workspace for this run alone. It builds
  nothing: run `leanwarp connect` yourself first and, when it answers `base.changed`,
  choose `--base NAME` or `--new-base` as above, repeating every original `--library`
  flag. To let a run build a base of its own, such as for a
  pull request that changes dependencies, name one: `--ephemeral --base NAME`.
- `leanwarp check --all --no-cache` checks the project strictly, as `lake build`
  would: its libraries' modules and every file changed since its base (with
  `--every-file`, every file it uploads), in as many batches of 64 as it needs,
  and prints one result; `outside_build` counts the files it left out. `--no-cache` keeps a
  pass recorded in `.leanwarp/check-cache.json`, a local speed-up that anyone who
  can write the checkout can change, from standing in for a check. A file whose path is no module
  LeanWarp can check is `not_checked` (`cannot_check` lists it, and `not_checked`
  counts it already): leave it out in
  `.leanwarpignore`. It waits until the last
  batch finishes; its exit code is `0` if every file passed, `1` if any failed,
  `4` if a file was left without a verdict (timed out or not completed), and `3`
  if the work outlived the wait.
- `leanwarp stop --delete` stops the worker, cancels any running operation, then
  deletes the workspace and its results. It deletes only the workspace that
  `--ephemeral` created. If a request whose response was lost cannot be resent,
  it leaves the workspace stopped, keeps the request for `leanwarp recover`, and
  exits `2`; `errors` says which step failed.

A GitHub Actions job, with your key saved as the secret `LEANWARP_API_KEY`:

```yaml
jobs:
  lean:
    runs-on: ubuntu-latest
    env:
      LEANWARP_API_KEY: ${{ secrets.LEANWARP_API_KEY }}
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v6
      - run: uv tool install leanwarp
      - run: leanwarp connect --ephemeral --max-spend 2
      - run: leanwarp check --all --no-cache
      - if: always()
        run: leanwarp stop --delete
```

Any other operation takes `--block` to wait until it finishes in the same way,
for example `leanwarp verify Main.lean --declaration NAME --target '…' --block`,
and so does `leanwarp wait --block`. A blocking wait ends when the operation does,
or at the latest after the client's wait budget: the limit it asked for (or a
default) plus five minutes to start a worker. The reference's
[time limits](../src/leanwarp_cloud/skills/leanwarp/references/usage.md#time-limits)
give each limit and its default.

Next: [set up an agent](agents.md), or read the
[reference](../src/leanwarp_cloud/skills/leanwarp/references/usage.md) for every
command, limit and recovery step.
The [environments](https://isagoge.in/leanwarp/docs/environments) page lists the
Lean 4 versions LeanWarp supports and how your Lake project's libraries are built,
and the [HTTP API](http-api.md) is for verifying proofs from your own client.
