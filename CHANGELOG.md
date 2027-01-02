# Changelog

What changed in the `leanwarp` command, its MCP server and the Python library, by release.
Update an installed SDK with `leanwarp update`.

## 0.2.25

- **An edited file that differs from the committed version the base read is named**:
  checks read that version, which the base was built from, so an edit made since (to a
  data file the build reads, for example) does not reach them. `sync`, each proof
  command, `wait` and `status` now name such a file on stderr, and `files` in its report,
  saying to commit it and run `connect --new-base`; MCP and Python get the same text
  in `notices`.
- The README gives LeanWarp's result on
  [LeanLoopBench](https://github.com/Isagoge-Labs/LeanLoopBench), a benchmark that
  replays real agent sessions on real-world Lean projects, and the MCP Registry listing
  says LeanWarp is benchmarked on real agent sessions.

## 0.2.24

- **Strict checks trust the libraries your environment built**, on every Lean
  version, as a local `lake build` does: an own Mathlib, CSLib or a path package. A
  check that once ended `unchecked_packages`, or ran slowly or without a verdict over
  a large library, is now `ok` and names the libraries its imports reach in
  `trusted_packages`. Their proofs are not re-checked; a `sorry` or an extra axiom
  your file uses from them still fails it. The CLI says which in one line, once per
  result or batch, and so do MCP and Python (`trusted_libraries`); a pass reused from
  `check --all`'s record keeps it. `verify` still re-checks what a theorem uses.
  `sorry2lemma`'s strict final check trusts them too: it is `ok` and names them, where
  it was `unchecked_packages` and left the result `partial`.
- **Re-check libraries on request**: `check --recheck-libraries` (also with `--all`,
  `check-files` and `verify-batch`; MCP and Python `recheck_libraries`) re-checks with
  Lean's kernel what a strict check uses of the libraries your environment's build
  compiled, instead of trusting them. It takes as long as the proof's use of them is
  deep: seconds for most proofs, over a minute for very deep ones over your own Mathlib.
  The `trusted_libraries` line now gives the CLI command that re-checks, and names the
  option in MCP and Python. An older LeanWarp answers `option_unsupported`.
- Python `verify_many` takes `recheck_libraries` too, for items without a target (strict
  only). A resumed run must pass the same value, as for `strict` and `timeout`; outputs
  written without it resume as before.
- **Verify a whole file against a specification in one pass**: `verify FILE --against
  CHALLENGE.lean` checks up to 256 theorems that the challenge file states with `sorry`
  for their proofs, and answers for each: `verified`, `rejected` or `not_checked`. It
  passes only when all are verified. `--theorem` checks only those named. MCP
  `verify_target` and Python take `against`, or `targets` for a list of statements. An
  older LeanWarp answers `option_unsupported`; one theorem at a time works as before.
- Checks honor the boolean lakefile option `doc.verso`. Strict `check --all`
  explains why a lakefile mentioning Verso prevents pass reuse.
- With `lakefile.toml`, `connect` counts direct and indirect importers of
  libraries that need project data. A missing Lake input during import
  preparation names the input and stops retries for the affected file.
- After dependency changes the next sync or proof command reuses a matching base
  for free or, on a lasting build-enabled connection, rebuilds by default within
  credit and any shared limit. A workspace limit prevents an automatic switch.
  Commands announce when a rebuild starts. An automatic switch deletes the replaced
  workspace, if this folder created it with builds enabled, once the new one exists
  and no other checkout has used it since; if that deletion fails, the command says so.
- An automatic rebuild after a dependency change says, as `connect` does, how many of
  the project's modules the new base left out and why (in `notices` for MCP).
- `workspaces` names in `project` the Lake package each workspace's environment was
  built from, where it has a base.
- `inspect` past the end of a line in the file answers `cursor_outside_proof` with
  "position is not in a tactic proof or on a proof placeholder", not "position is
  outside the document".
- An environment that has had no workspace for 7 days is deleted. Connecting again
  rebuilds it. A stopped or disconnected workspace keeps its environment.
- MCP results list in `notices` what the command warned of: an automatic rebuild,
  its progress, a replaced workspace kept or not deleted, and data files an upload
  reads.
- Terminal results say `ran` for tools that are not verdicts, such as trials and
  rewrites, with their status. They show a failure's code and whether it is
  retryable, the lakefile options a check went without, and for `check --all` the
  files outside the build and the passes reused.
- A sync or operation on a workspace deleted elsewhere fails with `workspace_gone`,
  naming `leanwarp disconnect` and `leanwarp connect`, as `status` and `stop` did.
- `--block` can return a short operation's result in the submission response.
  It continues to wait for unfinished operations.
- The agent guide explains running `#eval main` during a check and using
  `analyze` across built modules.
- Commands wait for a busy workspace within their wait budget.
- `connect` keeps waiting on a build through a refusal that something in front of the
  API sent, such as a proxy's 403, as `wait` does, and stops only once such replies
  have lasted about a minute. Before, one ended the command while the build went on.
- Terminal results are plain text. Pipes and `--json` keep the existing JSON.
- **`verify` accepts a statement that uses packages built for your account**: Mathlib at
  your project's own commit, or any library it depends on. The checker re-checks with
  Lean's kernel what the statement and the proof use from them. Before, a target context
  that reached one was `rejected` with `unchecked_packages`. In the receipt, each entry of
  `account_packages` now also has `statement`: `true` when the statement's imports reach
  the package, `false` when only the proof's do. A worker that can't re-check the packages
  still answers `unchecked_packages`.
- A project on another commit of the official Mathlib repository builds its environment
  from Mathlib's public cache, instead of compiling Mathlib from source.
- After a stop, `timing.stop_wait_ms` shows how long the client waited between
  retries while the previous worker shut down. It appears on submissions and
  file syncs, separately from the operation's `total_ms`. If the worker is still
  stopping when retries end, the CLI reports `reason` as `worker_stopping`.
- The skill, the MCP server's instructions and the agent prompt in the README say
  what a stop costs: the next operation starts a new worker and builds again the
  project files it imports. Stop once the work is done, not between rounds.
- LeanWarp requires 0.2.24: older SDKs, which do not say when a strict pass trusted
  the libraries your environment built, are refused new work with
  `sdk_upgrade_required`; run `leanwarp update`.

## 0.2.23

- History, `export` and MCP `history` read a check that a warning failed, where the file's
  library sets `warningAsError`, as `wait` does: `rejected` with `warning_as_error`, not
  `ok`. A comment or a string that mentions `warningAsError` no longer turns that rule off
  for the file; only code that sets the option does.
- `connect --max-spend` with a limit just above the worker's hold says in `spending_note`
  that it leaves room for few restarts. Python's and MCP's `connect` return
  `workspaces_note` when the account can hold fewer than five more workspaces, as the CLI
  says on stderr.
- An MCP tool's error the SDK itself raises starts with its code, such as
  `operation_running: …`, as the service's do.
- A proxy that refuses the connection or asks for credentials is reported as
  `proxy_refused`, not retryable, and is not sent again: before, it read as
  "could not reach LeanWarp" after a minute of resends.
- A file that is not UTF-8 says to save it as UTF-8 or exclude it in `.leanwarpignore`.
- A `suggest` whose every tactic tried ran out of time is no verdict (exit 4), with a
  `hint` to try `timed_out_tactics` with a longer `--tactic-timeout`; before, it was a
  decided `not_closed` (exit 1). `try-tactics --goals` on a file with CRLF line ends
  says to leave `--goals` out or convert the file to LF.
- The budget's words say what is held for a workspace's worker, not that the worker is
  running: a stopped worker's hold lasts until its charge settles.

- A command that waits for its result (`check`, and an MCP tool with `wait_seconds`) has
  the service hold the submission until the operation ends, up to the wait, so a short
  operation answers in one request, not two. Behind a proxy that ends held requests, the
  same request is sent again at once without the hold, which is the same operation,
  charged once, and that process asks for no more holds. `--no-wait` sends no hold.
- `check --all` works out which saved passes still hold in milliseconds instead of
  seconds once it has run in a folder: it keeps what each file's header imports in
  `.leanwarp/header-facts.json`, by the file's digest, and reads again only the files
  that changed: on a 728-file project 0.9 s became 5 ms, and on a 3,176-file one
  2.2 s became 0.1 s. Its first run in a folder takes as long as before, and the saved
  passes stay valid.
- Over a base whose build failed some modules, `check --all` keeps a saved pass across
  edits elsewhere for a file whose imports all built, where the service names the
  modules built: before, one edit anywhere, even to a docstring, checked every file
  again. A pass of a file that is or imports a failed module still holds only for the
  exact tree it passed in. A base from before the service named them keeps the old rule.
- Every command that reads the project reads it in less than half the time: the read
  before a check of a 728-file project took 0.25 s and takes 0.11 s. A folder inside one
  that can be listed but not entered is now named as a folder that cannot be read; before,
  the command stopped with a traceback.
- A command that sends work opens its connection to the API while it reads the
  project, so its request no longer waits for TCP and TLS afterwards: one or two round
  trips to the API saved per command, a strict check's too. Nothing is sent on that
  connection before the request. It is opened only over HTTPS, never through a proxy
  or to this machine; a sync that sends nothing, a command that fails first and closing
  the client close it, and one that no request takes within 30 seconds closes itself.
- The MCP server and the Python library keep an idle connection to the API for 55
  seconds, not 5, so a call after an agent's pause no longer opens a new one.
- **`verify` accepts a proof that uses packages built for your account.** The checker
  re-checks with Lean's kernel every declaration the proof uses from them. A target
  context that reaches one is still `rejected` with `unchecked_packages`: nothing shows
  their compiled files match their source, so a statement can't rest on them. An accepted
  receipt names the packages the proof reaches in `account_packages` (a Git package with
  its URL and commit), and the sealed set's SHA-256 in `library_set_sha256`. A worker on
  an older engine refuses such a proof as before.
- **A proof may import modules the target context doesn't**, such as more of Mathlib
  than a challenge file imports. Before, it was `rejected` with `policy`. A context
  declaration that such a module declares otherwise is still `policy`. A proof that
  needs the statement checked again over its wider imports reuses what that request
  already proved, so it takes far less than twice as long.
- A `verify` target whose `declaration` names a theorem of a package built for your
  account, which the proof only imports, is `rejected` with `declaration_missing`: the
  declaration must be the proof's own.
- `simplify-proofs` and `repair-proofs` are faster on a file that is slow to check: they
  first try each tactic in its theorem alone, and check the whole file only for an
  attempt that this does not settle (a 12 KB file with 16 targets took 86 seconds, now 8).
  Such an attempt's `elapsed_ms` is the tactic's own time.
- On Lean 4.33 and later, strict checks of very large files are faster, as Lean's kernel
  checks their theorems in parallel (4,400 theorems over Mathlib took 19 seconds, now 7),
  and `exact?`, `apply?` and `rw?` take 0.25 to 0.45 seconds less on `import Lean`, and
  several seconds less over Mathlib.
- Four answers are now `lean`'s. A file that hides Lean's error with `#guard_msgs` (a
  theorem whose type is not a proposition, or one that hits `maxHeartbeats`) passes; it
  was an `infrastructure_failure`. A tactic that `try-tactics` tries at a hole and that
  gives the goal a proof of another statement is `error`, with Lean's kernel message; it
  could be `ok`. The first tactic tried at a `decreasing_by` hole answers by its own goals:
  `omega` there was `open_goals` although it closes the goal. On Lean before 4.33, a
  library search no longer reuses the index an earlier file built, so a file with a low
  `maxHeartbeats` no longer passes on that index; a repeated search on `import Lean`
  there takes about 0.8 seconds more.
- `check-files` whose files need different Lean options stops at a cancelled part, as
  `check --all` stops at a cancelled batch: no more parts are sent or charged, `stopped`
  says which was cancelled, and `not_sent` lists the files never sent: check them, and
  those the cancelled part left `not_checked`, again. Before, it sent the next part and
  said `completed`.
- `NO_PROXY` may hold an IPv6 range such as `fd00::/8` or a bracketed address such as
  `[::1]` or `[::1]:8443`, and a range bypasses the proxy for every address in it.
  Before, either stopped every command, even with no proxy set.
- A `lakefile.toml` the SDK's TOML reader refuses has its options reported unread
  (`lean_options_ignored` names `leanOptions`), as for an unreadable `lakefile.lean`.
  Before, it ran with none of them and said nothing.
- `verify-batch` ends a JSONL line only at a line feed, so a proof holding U+2028 or
  U+0085 is no longer split. A compact MCP result is under 16 KiB of UTF-8, not of
  characters. A request holding a file name or argument that is not UTF-8 raises
  `UsageError`, as does an environment ID that is empty or not one path segment.
- LeanWarp requires 0.2.22: older SDKs are refused new work with
  `sdk_upgrade_required`; run `leanwarp update`.

## 0.2.22

**Paid work can be stopped from the tool.**

- `cancel` (MCP `cancel`) cancels this project's base build while it runs, also from a
  second terminal while `connect` waits for it, and answers `status: cancel_requested`:
  the build may show `building` until its cleanup is done. `connect` then fails with
  `build_cancelled`, says the build was cancelled, and does not build it again, even with
  `--retry`. A build that had already failed and is still cleaning up is not cancelled:
  `status` is `already_failed`. It cancels only the build this folder's `connect`
  started, and only while that build still runs. When it cannot tell which build is
  meant, it cancels nothing and names the account's running builds.
- Ctrl-C during `connect` says the build keeps running, that the same `connect` rejoins
  it and that `cancel` ends it, and exits `130`. Before, it printed a traceback.
- `stop` (MCP `stop`) while this project's base build still runs and no workspace exists
  yet, as after a `connect` that timed out or was interrupted, answers `no_worker` and
  says the build keeps running and `cancel` ends it for every folder of this account that
  waits on it. Before, it said the project was not connected.
- `check --all` stops at a cancelled batch: nothing more is sent, not the next batch, not
  the files it cut off, not a second look. Its finished rows count, and `stopped` says
  what was left.
- Ctrl-C during `check --all` prints the report with the finished rows, names the batch
  that still runs and how to cancel it, and exits non-zero. Before, it printed a
  traceback. Interrupted while a batch was being sent, it says to run `recover` first,
  and `cancel` sends nothing until then. In Python, `check_all` raises
  `CheckAllInterrupted`, a `KeyboardInterrupt` that carries the same `report`.

Also new:

- **Some checks that passed now fail, as `lake build` fails them.** Where a file's library
  sets `warningAsError`, a `check`, `check-files` or `check --all` that Lean accepts with a
  warning fails the file: `rejected`, with `failure.kind` `warning_as_error`, and the
  command exits `1`. The option is still never sent to Lean, so a draft's "declaration
  uses `sorry`" stays a warning, and it alone does not fail a draft. A pass `check --all`
  saved before is judged again as it is read. A file whose own source names
  `warningAsError` keeps Lean's verdict.
- A Lean option set as `-Dname=value` in `moreLeanArgs` or `weakLeanArgs` is read as
  Lake reads it, `leanOptions` winning over it. Before, one such argument meant no option
  of the lakefile was applied.
- `delete-environment ID` shows what deleting an environment (its built libraries and
  base) takes with it: every workspace that uses it. Nothing is deleted until you run it
  again with `--confirm-workspaces N`, N being the count it showed. Another N fails with
  `preview_changed`, which gives the count now as `affected_workspaces`.
- A draft `check` with no `--execution-timeout` (`timeout_seconds`) asks for 600 seconds,
  not the service's 120, so a first draft on a new worker can build the file's imports.
  A draft request saved by 0.2.21 and sent again is still the same request.
- `declarations --name` (`names`) with a name the file does not declare fails (exit `1`,
  `success: false`) and lists it in `not_found`. The names it found are still listed.
- The MCP `resources` tool and the guide say what the worker's numbers mean: CPU is in
  physical cores, two vCPUs each (`"2"` is 4 vCPUs), and `memory_request_mib` is the
  starting size, which a usage-based worker's project libraries raise. Nothing about the
  worker or its price changed.
- LeanWarp requires 0.2.21: older SDKs are refused new work with
  `sdk_upgrade_required`; run `leanwarp update`.

In the service, with any SDK:

- A single file's operation that completed without a verdict now has its own
  `retryable`, the same as its result's `failure.retryable`.
- A sync over a large base no longer fails with `persistence_request_unavailable`.

## 0.2.21

**While you edit a proof, LeanWarp now answers from the declaration you are working on,
without waiting for the rest of the file.** Edit, see the goals, try tactics, and see what
is left:

- `check FILE --draft --through edit` says whether the proof you just changed works. Lean
  stops after the command you changed (`--through LINE`: the one that line is in).
  Unless that is the file's end, the result is `partial`, never a pass; `coverage` says
  what it covers, and an error there exits `1`. In MCP, Python and the HTTP API this is
  `through`.
- `try-tactics --goals` (`goals`) shows a hole's goals, and those each tactic would leave:
  each is `closed`, `open`, `failed`, `timed_out` or `unavailable`.
- `holes --at LINE:COLUMN` (`at`) lists only the holes at up to 8 positions, each with its
  goals.

Also new:

- `check FILE --file-timeout SECONDS` (`timeout`) gives one file up to 300 seconds of
  Lean's work; before, only `check-files` and `check --all` could.
- The MCP server's instructions and tool descriptions are shorter and say which call to use
  while editing. `connect`'s was longer than some clients show, so its end was cut off.
- LeanWarp requires 0.2.20: older SDKs are refused new work with
  `sdk_upgrade_required`; run `leanwarp update`.
- After a file is added to the project or removed, a check no longer prepares unchanged
  imports again, unless one of them could now mean another file.
- `try-tactics` takes `--tactic-timeout MS`, and MCP's `try_tactics` takes
  `timeout_ms`, as `suggest` does: a limit for each tactic, which only Python and the
  HTTP API could set.
- `suggest`'s `not_closed` result names in `timed_out_tactics` the tactics that ran out
  of time, which may still close the hole: try them again with a longer
  `--tactic-timeout`. They looked like tactics that do not work.
- `suggest` and `try-tactics` no longer take the time spent preparing tactics from the
  tactics' own limits, which could stop a quick tactic before it had run. When a worker
  is too busy to reach them, they are reported as timed out; before, the operation failed.
- `suggest` tries its tactics without waiting for the rest of the file, so it now finds one
  in a long file too. Each tactic gets 5 seconds by default, and `exact?`, `apply?` and
  `rw?` get 30. It no longer tries lemmas of the same file by itself: `--tactic 'exact?'`
  finds those. When no tactic could be tried, it says `not_checked`, not `not_closed`.
- `suggest` takes about half as long in a long file.
- A tactic that turns off Lean's kernel check no longer closes a hole in `suggest`, and
  `repair-proofs`, `simplify-proofs` and `have2lemma` refuse it: Lean's kernel checks each
  audited declaration again. On Lean before 4.29, these tools refuse `native_decide` with
  `axiom_audit_unavailable`, not `uses_unproved_or_extra_axiom`.
- A rewrite (`sorry2lemma`, `have2lemma`, `simplify-proofs`, `repair-proofs`) whose time ran
  out before it tried any target is no verdict (exit `4`) when its targets are all
  `skipped`, listed or left out of a large result, as it already was with none found; it
  was a failure (exit `1`). Its `hint` says to give it more time (`--execution-timeout`),
  or to split the file when one check of the whole file took too long.
- `try-tactics` without `--goals`, stopped by your own time limit, says so, as `inspect`
  does; it said that more time would not help.
- `option_unsupported` names which options of your request the Lean version may lack.
- A `check` result says in `strict` whether it was a strict check: a draft's `ok` looked
  the same, though it allows `sorry`.
- On Lean 4.27.0-rc1 to 4.30.0-rc2, a project that uses Mathlib and another package can
  connect; its build failed with `invalid_project_input`. An environment on one of these
  versions that has its own built libraries is asked once to reconnect, and builds them
  again.
- `verify` no longer refuses a correct proof because of checks the worker ran
  earlier.
- A theorem that exceeds `maxHeartbeats` or `maxRecDepth` always returns Lean's error in
  a strict check; some answered `internal` and retryable.
- `declarations FILE --name NAME` (`names` in MCP, Python and the HTTP API) lists only
  the named declarations, and says why each depends on what it does: whether its
  statement or its proof uses each dependency, and the module that provides it.
  `axiom_audits` gives the axioms behind each name, or says that its audit is
  `unavailable` and why. Neither is a verdict on the file.
- The reference and the `build_unavailable` message say that anything charged for a
  build's failed start is credited back automatically. They said nothing was charged,
  which holds only when no worker started.
- Over a base whose build failed some modules, a strict `check --all` reuses a
  recorded pass only while no project file changes, as before; its `note` now says
  so, with how many modules failed, and that a new base built once they compile
  keeps passes across edits.
- `check --all` counts in `cache_older_sdk` the files checked again whose only
  recorded passes an SDK before 0.2.20 wrote, without the check identity, and `note`
  says why. They were checked again without a word.
- `doctor`'s `build_example` says what a connect that builds a base waits for besides
  compiling, and how long a past one took from start to ready. It cited compile
  times alone.
- While a worker runs, the `budget` summary names what it holds besides what new
  work can commit, so the two figures add up. When no new worker can start, it says so,
  and how much more a start needs; it said that work could spend $0.00.
- `status` shows a money-stopped operation's `money_stop`, with what is available
  now and what a start needs, as `wait` does.
- A money stop no longer advises stopping an idle worker when the only one is this
  workspace's own: under a workspace's limit it says nothing of it, and under the
  shared limit or credit it names other workspaces' idle workers.

## 0.2.20

- LeanWarp checks a file of up to 8 MiB, as the file limits allow; it refused one past about
  2 MB. Lean's time limit usually binds first, and the reference says how long a large file
  takes. `verify` takes a file of up to 1 MiB and refuses a larger one with
  `resource_limit`, not retryable; it answered `internal`. A file Lean runs out of stack on,
  as with a deep recursion in `#eval`, is `resource_limit`, not retryable, and its message
  says what to change; it was `internal` and retryable.
- LeanWarp requires 0.2.19: older SDKs are refused new work with
  `sdk_upgrade_required`; run `leanwarp update`.
- A `lakefile.lean` that writes an option's value with its type, as
  ``⟨`maxRecDepth, (2000 : Nat)⟩``, has its options read; Booleans and strings too.
  Such a value left every option of the lakefile unread, so a check could pass a file
  `lake build` rejects. When the SDK cannot read a lakefile's options, every check's
  result says so in `lean_options_note`, which names the lakefile and how to write
  them, and the CLI repeats it on stderr. The verdict is unchanged.
- When a limit or the credit stops `check --all`, `stopped` counts what is left: the
  files no batch reached and those whose check alone after a time-out did not run. It
  counted the files no run can check (`cannot_check`), which it now names apart, and
  left out those second tries. When a project file changes during the run, the files
  `stopped` says were not checked leave out `cannot_check` too.
- A file `check --all` sent again after a batch's time limit, whose batch still runs
  as the run ends, says so and is not `retryable`, as is a file whose check alone
  still runs; they kept a `retryable` row from before. The earlier attempt stays in
  `previous_attempts`.
- The reference says that `simplify-proofs` and `repair-proofs` keep about the last
  quarter of their time for the final checks, so `operation_timed_out` can come well
  before `--execution-timeout` is used up, and that an analysis reports `metrics`
  where other results have `timing`.
- `check --all` gives every file a row. One that no batch reported on, as when an edit
  stopped the run, is `not_checked` with `failure.kind` `not_reported` and says why;
  it was counted in `not_checked` without a row.
- A spending cap below the worker's hold is refused with a cap that leaves room for
  work, the hold and an hour of the worker, and why: each start needs the hold free,
  so a cap just above it soon refuses restarts. It advised the hold alone.
- A Lake project whose lakefile requires no package and sets no `packagesDir` needs no
  `lake-manifest.json`:
  the SDK sends the lock Lake would write for it, and says so as `connect` builds.
- A file a command names that the workspace will not hold is refused before anything
  is sent, for one file's commands as for `check-files`; one this folder does not
  have either is said to be missing, with the closest file name when one is close.
- `doctor` and `connect` say when `lean-toolchain` names a release without its `v`,
  such as `leanprover/lean4:4.37.0`.
- Plain files over what a workspace holds hear first what they can do; a size in
  bytes says it counts the files as stored, as JSON text.
- `check --all` no longer repeats `connect`'s `capacity_note` on stderr: a run of
  checks could do nothing with it.
- While this workspace's worker runs, `spending_note` says what it can still spend
  before it stops, not that new work has nothing available: about 50 commands near a
  cap warned so and then ran. A money stop's `now.summary` says plainly what a start
  needs and how much more that is than what is available, and that the rest of the cap
  cannot be used until the limit is raised; for a limit only the owner changes,
  `changed_by` says `owner`, where it said "owner or agent".
- `connect` says on stderr when it left the worker stopped, as when few workers can
  start at once: the first command starts it. The docs say `connect` usually starts it.
- The skill says that `stop` and `delete` answer `workspace_busy` while an operation
  runs or a worker starts: wait for the operation or cancel it, then stop.
- `simplify-proofs` help and the reference say that it fills a `sorry` too.
- The reference documents the start fields in `timing` (`start_kind` and the parts of
  a cold start).
- `budget` gives `usable_microusd`, what work can spend before the workspace's
  worker stops, and says why that can be less than what is available: a running worker
  keeps its hold (its next few minutes at its highest rate) reserved, renews for less
  near a limit, and stops when less than `final_hold_microusd` (its last minute or so)
  is left. `spending_note` says when a running worker stops, and a money stop's `now`
  what the worker needs left to start and to keep running;
  they spoke of a next "increment", which read as small.
- `check --all` says when files it checked again had passes recorded only under
  another check identity, as after a LeanWarp release or on a new environment:
  `cache_outdated` counts them, and `note` says why. Passes recorded
  before this release carry no identity, so the first such change after it still
  goes unsaid.
- `doctor`'s `build_example`, which `connect` repeats before a base build, gives the
  project's own Lean files and their size, says that a build is charged for worker
  time that grows with the modules it builds, and says when no past build was as
  large. It gave the same past builds for every project.
- The SDK refuses a sync over what a workspace may hold over its base (1,024 paths
  and 4 MiB as stored) by the service's own values, which `connect` and `status`
  read, so a raise of that limit reaches this release without an update. Until a
  connect or status has read them, it uses its own.
- The reference says that `exports` leaves out private, auxiliary and
  compiler-generated declarations, and how to include private ones, and how to read
  an analysis's records from the CLI and Python.
- `analyze exports` gives each `doc` without the whitespace before its `-/`: on Lean
  before 4.36, most ended in a space or a line break.
- `connect` is refused before it uploads or builds anything when the account holds as
  many workspaces or environments as it may, or is building as many environments as
  it may at once: `workspace_limit_exceeded`, `environment_limit_exceeded` or
  `build_limit`. It was refused only after the upload, and for workspaces after a base
  build it had paid for.
- Full stored source is refused with `source_storage_limit_exceeded`, which says that
  waiting does not free it: delete files or workspaces. It came as
  `source_history_limit_exceeded` with an hour's `Retry-After`.
- Limit refusals state the limit and what to do next: request size, operation input and
  result, uploads, a build's 3 hours, a path dependency's 20,000 files and 512 MiB.
  Environment and repository limits no longer offer a raise no account can have.
- The reference's limits table adds environments, builds at once, the build time, path
  dependencies, operation input and result, request size and private repositories.
- An analysis that credit or a spending limit stops returns the modules it finished
  last: its worker could stop before they were read, and they were counted as `lost`.
  Processes an analyzer starts now end with its analysis, also those that leave its
  process group or session.

## 0.2.19

- LeanWarp requires 0.2.18: older SDKs are refused new work with
  `sdk_upgrade_required`; run `leanwarp update`.
- A first connect uploads many files in each request, so a large project uploads in
  seconds to minutes instead of one file at a time.
- A large sync on a slow connection gets through: the time a request has to arrive
  grows with what has arrived. One that is still too slow is refused with
  `request_body_timeout` (408, retryable), and the next command sends your files as
  they are then. It kept resending the old request before.
- A file or proof that used its whole time limit says how long Lean worked on it, that
  starting the worker and building imports did not count, and how to give it more. Its
  `elapsed_ms` and `timing` show that time; they showed it as waiting.
- `base.changed` says where the base's build found no file, or an empty folder.
- `files` says which upload its limits are for (`limits.for`).
- `doctor` no longer lists every Lean version LeanWarp serves; `versions` does.
- `check --all` shows its time: `timing` on each of its `operations`, and their sum
  for the whole run.
- `workspace_busy` names the operation when it is the project's own earlier request,
  such as one just sent again, and says how to wait for it or cancel it.
- A Lean message is kept whole when its JSON fits in 8 KiB; one over 4 KiB was cut in
  its middle. A longer one is still cut to 4 KiB.
- `leanwarp analyze` (Python `ProjectSession.analyze()`, MCP `analyze` and
  `analysis_records`) runs a Lean program over the project's built modules, or its
  packages', one module at a time, and keeps the records it returns as JSON Lines
  under `.leanwarp/analyses`. `exports`, LeanWarp's own, lists what each module
  declares; `leanwarp analyze exports --source` prints it to start from. A module
  that fails does not stop the others, and the same command continues an analysis
  that ended early.
- `connect`, and a command that sends changed files, such as `check`, name the
  project's files that read a data file with `include_str` or `include_bytes`
  before any paid work starts. Data files are not supported yet: put the data in
  a `.lean` file. The warning changes no result. `connect` gives it in `note`,
  and a check on stderr; Python takes a check's with `ProjectSession(warn=…)`.
- `check --all` can reuse a pass of more files: a word such as `metadata` or
  `Tactic` in a comment or in an imported module's name no longer keeps a file,
  and every file that imports it, from being recorded. The words still count in
  code and strings, wherever a comment mark could be read another way, and in
  documentation comments of files that use Verso. A project whose lakefile mentions
  Verso records no pass. A file that uses `bv_check`, which reads its proof from
  another file, is never recorded.
- Every command checks a file with the Lean options of the library or executable
  that holds it, as `lake build` does. An option your libraries did not share,
  such as `autoImplicit = false` in one of them, was dropped for every file, so a
  check could accept a file that `lake build` rejects. `check-files` (MCP
  `check_files`, Python `submit_and_wait`) and `check --all` run files whose
  options differ as separate operations; `check-files` still gives one result,
  with `operations` naming each one and `not_sent` the files a part that is still
  running or was stopped held back. Python's `submit`, which starts one operation,
  refuses such a batch. A file in no library, in several with different options, or
  whose library the lakefile does not name plainly gets only the options they all
  share. A result names the options a file was checked without in
  `lean_options_ignored`, and `status` gives each library's under
  `library_lean_options`.
- A `/-/- … -/` comment in a file's header no longer hides the imports after it, so
  `check --all` no longer reuses a pass after one of those imports changed.
- `connect` says, before a base build that may be charged, what past builds took and
  cost; MCP's `connect` answer gives it as `build_example`.

## 0.2.18

- `resources` (CLI and MCP) shows the worker's starting allocation, starting
  price, billing mode, startup hold and idle timeout, and no longer lists
  resource limits. The HTTP `resources` response omits them too, and gives a
  usage-based worker only its starting price. An operation's `build`, and its receipt's, name the
  environment (`environment_id`) and an opaque `build_id`; `versions` lists each
  Lean version and its public Mathlib revisions.
- LeanWarp requires 0.2.17: older SDKs are refused new work with
  `sdk_upgrade_required`; run `leanwarp update`.
- `connect` lets go of the project before it reads its budget and capacity
  notes, and reads each once, briefly: a slow or failing read no longer keeps
  another command in the same project waiting, or refused with `project_busy`.
  `check --all` and strict checks no longer wait for a note still being read
  once their result is ready.
- `connect` (and the MCP `connect` answer) says in `capacity_note` when the
  project's libraries are so large that they leave less room than usual for
  several checks at once: they still run together, but some may take longer or
  be retried. `check --all` repeats it on stderr; Python reads it with
  `ProjectSession.capacity_note()`. A workspace's read gives it with
  `?capacity_note=true`.
- A file below a library's source directory (its `srcDir`), such as
  `vendor/arm-64`, is checked: `check --all`, `check-files` and `check`
  name it by its module path from there, as the project's build reported the
  directory. Such a file was skipped as `module_path` before, although it was built.
  A workspace's read names these directories (`source_dirs`) for every key.
- `connect` says before it uploads when a path dependency, such as a nested
  project's parent, pins another Lean version or other dependency revisions than
  the project, and which; the MCP `connect` answer keeps this as `notes`. A
  dependency's failed build names the first of its files that failed, when the
  build says which.
- The docs say that two base names on identical files share one build, and each
  connect gets its own workspace.
- `leanwarp budget` (Python `ProjectSession.budget()`, MCP `budget`) shows what
  new work can spend under the account's shared LeanWarp limit, the workspace's
  limit and credit, and who can change each. It works outside a project and
  while a build runs. `leanwarp budget set USD` and `budget clear` (MCP
  `set_budget`) edit a task limit an agent set; `--workspace ID` names another
  workspace. A limit the account owner set, with `--max-spend` or in the
  dashboard, is refused (`limit_protected`), and `--max-spend` on a reconnect
  must match one. A money stop says which limit stopped it (`scope`,
  `money_stop`), who changes it, what to do next and, read right after the stop,
  what that limit has available now against what a worker's start needs
  (`money_stop.now`; an MCP tool's error ends with its summary).
- `check --all`'s progress line counts the files it cannot check as `skipped`
  and those without a verdict as `incomplete`, says its counts are through the
  last completed batch, and, before it sends files again, names them and why
  (`retrying FILES (reason)`). A row that replaces an earlier attempt's keeps
  each earlier attempt's operation ID, status and reason in `previous_attempts`. A file it cannot check
  for its path (`module_path`) now has its own `not_checked` row, beside
  `cannot_check`, and the rows are in path order.
- When an operation waited for the worker `connect` asked for to start, the CLI
  says on stderr that its queue time includes that startup.
- A `simplify-proofs` file left `unchanged` says why: no shorter proof found,
  the time limit ended the search, or some targets were skipped. The CLI says it
  on stderr; MCP's summary gives it as `hint`.
- The CLI's and MCP's `declarations` results, MCP `history` included, list a
  file's declarations in source order; the CLI's `export` keeps the operation
  as LeanWarp stored it.
- MCP's shortened results leave out a target's failed tactic attempts, which
  could crowd out the one that worked or ran out of time; when every attempt
  failed, one is kept with its diagnostic.
- `connect --new-base` uses a build of the same files under LeanWarp's current
  build recipe when there is one, ready or under way; any new build is charged
  from prepaid credit, and the same files built under an older recipe are built
  again, once. Its help says so.
- The skill says how to install it in an agent `leanwarp setup` does not know
  (`leanwarp skill` and `leanwarp skill --reference`), to keep a worker warm
  between adjacent edits, that idle workers stop on their own after 10 minutes,
  and that a parent agent can set a task limit with `leanwarp budget set`. The
  HTTP API reference describes `execution.elapsed_ms`.

- `check --all` can reuse local passes on newly built bases that record every
  source read and have no exclusions. Editing the root file rechecks modules
  that read it and their importers. Unrelated proof edits can reuse those
  passes. Older bases with readers still check every selected file.

- `check --all` sends the files a batch's time limit cut off again, after the
  project's batches: the rest of a batch that gave some a verdict as one batch,
  in batches half its size when cut off again, and in halves when a batch gave
  none a verdict, until a file is cut off alone. Each file is counted once. It sent none
  again before, so a project with slow files could never finish.
- A `check --all` batch that outlives the run's wait shows its state as last
  read (`unknown` if no read succeeded), not the `queued` it was submitted in,
  with `waited_seconds`, and `stopped` says how long it waited and what to run.
  While a batch runs, stderr gets a line every five minutes with its state and,
  where the service gives them, its `restarts` and the execution time it has
  used (`elapsed_ms`). `wait`'s `poll_timeout` also gives the last state read
  and those.
- Each command's own `--help` says what it does: `apply --help` was empty.
- Running the same command after upgrading from 0.2.16, while a request it saved
  waits to be resent, no longer pays for the work twice: a strict check saved
  without a time limit is the same request as this SDK's, which names its own
  default. The resent work keeps the limit it was sent with.
- The docs explain when a separate base helps a branch, that MCP's `history`
  is the CLI's `export`, what `simplify-proofs`'s `failed` targets mean, and
  that `declarations` lists a structure's constructor and fields.
- The agent skill is rewritten and shorter: it explains workspaces, workers and
  one operation at a time first, groups the calls by the work they suit, shows
  typical workloads as examples instead of forbidding parallel work, and leaves
  details to the reference.
- `doctor` shows the LeanWarp service URL (`base_url`) only with `--show-url`,
  and MCP's `doctor` no longer reports it.
- The base can reuse modules that read the root file during Mathlib's header
  check. `connect` counts these modules among `readers` even when it keeps them.
- The docs explain that a separate base whose files differ is a new, charged
  environment, while `connect --no-build` keeps the base there is; that the
  upload line's count includes the lakefile; that `lean_options_ignored` names the
  lakefile's options checks do not apply; and that `check --all`'s `not_checked`
  already counts the files `cannot_check` lists.
- A strict check whose certification the engine could not complete is
  `infrastructure_failure` with `failure.kind` `certification_incomplete`, not
  retryable: the same file gives the same answer, so report the operation ID.
  It was `internal` and retryable.
- On served Lean 4.32 and later, strict checks can independently check
  declarations imported from packages your environment built, including Git
  and path dependencies. A passing file gets `ok`. On earlier versions, or
  whenever that coverage is unconfirmed, an otherwise accepted file that imports
  from those packages gets `unchecked_packages`, exits `1` and stays out of the local pass cache. Only
  `ok` passes. A warm worker can reuse checked imports across edits. Batches
  and `check --all` count these results separately. The SDK needs the API that
  sends the `unchecked_packages` count. Fixed-target verification rejects
  imports from packages your environment built on every version.
- `wait()`, and so `--block` and `check --all`, treats a refusal without
  LeanWarp's error envelope, such as a proxy's `403`, as a missed poll and keeps
  waiting until its timeout; a `401`, `403` or `404` from LeanWarp is still
  final.
- `check --all` keeps its report when it can no longer read a batch it
  submitted: `running` names the batch, for `wait` to collect, and `stopped`
  says why. When a project file changes during the run, `stopped` says so, with
  how many files were not checked and which still wait to be checked again
  alone.
- `connect` says on stderr how many of the project's modules its base left out,
  and why. Each workspace rebuilds modules with dependencies the base could
  not track (`excluded`). For modules that failed to build, it lists their names
  and suggests `check-files` to see the errors. It still
  exits `0`. It no longer repeats a progress line unchanged, as it did while
  the build asked for paths that are not on this machine.
  While it waits on a build, it says where the build is every minute instead
  of every five, and a command refused with `project_busy` meanwhile says that
  `connect` holds the project.
- A single `check` that used all its time has a `hint`: check the file with
  `check-files --file-timeout`, as `check --all` already says.
- A folder connected to a workspace LeanWarp no longer has (deleted in the
  dashboard, say) is no longer stuck: `status` and `stop` fail with
  `workspace_gone`, naming `disconnect`; `disconnect` forgets it with any request
  saved for it, sending LeanWarp nothing but a read, so `connect` works again; and `doctor` reports
  `connected: false` with `workspace_gone: true`. Only LeanWarp's `not_found`
  for that workspace counts: any other failure to read it keeps the connection.
- `connect` warns in `spending_note` when what new work can spend now, under
  the tightest of the account's shared limit, the workspace's limit and credit,
  is less than the worker's startup hold, and names that limit. The CLI reads it
  again beside each strict check (`check`, `check-files`, `verify-batch`) and
  each `check --all`, and repeats it on stderr when that read finishes before the
  result. Python reads it with `ProjectSession.spending_note()`.
- A `check-files` or `verify-batch` stopped by the spending cap or the credit
  says in `stopped` which entries finished and which were not checked, or that
  none had finished. `check --all`'s `stopped` adds how many files finished and
  how many were not checked.
- A single `check` (and `verify`) clips each diagnostic's `message` to 4 KiB,
  as `check-files` does, and marks it `message_truncated`, as the docs say. A
  longer message was kept whole and then left out of the result to fit its size
  limit.
- A strict check's `axioms` rejection says "An example depends on an axiom …"
  when LeanWarp's reason names an `example` first, such as a `#guard_msgs`
  negative control whose expected error leaves a `sorry`. Any other `axioms`
  rejection says "Strict checking found nonstandard axioms in the file or its
  imports." rather than "A declaration …", since a declaration LeanWarp names
  may be an import's or an axiom itself. LeanWarp's reason, with its names,
  follows as before. What a strict check accepts is unchanged; the docs say to
  keep negative controls in their own files and check those with
  `check --draft`.

## 0.2.17

- `check --all` checks what `lake build` would: over a base, the files of the
  modules its build built or tried, and every file changed or added since the
  base. The other files are not checked, and are no failures: `outside_build`
  counts them. `--every-file` (`check_all(every_file=True)`) checks every file
  the project uploads, as before. So does a project of plain files, or a base
  whose build did not name its modules' files (built before this release).
  The environment's `project` now names those files in `module_files`.
- An existing base gets this scope after `connect --new-base` builds it again;
  until then `check --all` checks every file, as before.
- A strict check (`check`, `check --all`, `check-files` and `verify-batch`
  without `--draft`, from `ProjectSession` and MCP too) asks for 1,800 seconds
  when given no `--execution-timeout`, every account's limit, so that LeanWarp's
  re-check of a large file can finish. A check that ends sooner takes no longer. `--block`
  and `check --all` wait as long, and `wait --block` without
  `--execution-timeout` waits as for 1,800 seconds. Earlier SDKs keep their limits
  and waits.
- The reference gathers every time limit in one table, "Time limits".
- `check-files` refuses, before any request, a file the workspace will not hold,
  naming each such file, rather than the service's `source_file_not_found`.
- `connect`'s progress line names only the paths its configuration reads that
  are on this machine, not those Lake only asks after, such as `lakefile.lean`
  beside a `lakefile.toml`.
- `connect` says on stderr when the account can hold fewer than five more
  workspaces.
- The `--tactic` help of `try-tactics` and `suggest`, and the reference, say how
  to indent a tactic of several lines: each later line relative to the first.
- The reference says, under `verify`, that a candidate may repeat the context's
  definitions, and that a name the context declares always means its
  declaration there.
- A strict check's export may be 256 MiB, up from 64 MiB. It counts the
  project's own files the checked file imports; dependencies such as Mathlib do
  not count. The reference's limits table says so.
- `sorry2lemma` and `have2lemma` give `skip_reason` on a target they skipped
  because it cannot be lifted. `extract_decls` names a `private` declaration as
  the source writes it and marks it `is_private`; `holes` gives
  `declaration_is_private` beside `declaration`.

## 0.2.16

- `connect` attaches to a finished build when what changed while it ran did not
  change what it read: a path it read as absent that is still absent, though
  files appeared beside it, or a committed file a later commit holds unchanged.
  Otherwise it names each changed path with what the build read there, says
  the build is kept, and is `retryable`: connect again attaches to it without
  building if those paths are back as the build read them.
- `connect`'s progress lines name the environment and the paths the build asks
  for, and one line says when the project's files start to upload.
- `environments` lists every environment, not only the oldest 50; the CLI
  prints the newest first.
- `status` in a folder never connected says so without creating `.leanwarp/`.
- `check --all` prints a line on stderr after each batch, checks again alone
  each file whose own failure is `retryable` (such as `memory_limit`), not only
  one that timed out beside others, but not the files a batch's time limit left
  `not_checked`, and adds a `hint` naming `--file-timeout 300`
  when files time out. Its help and the docs say that `.leanwarpignore` scopes it.
- A batch a spending cap or a lack of credit stops keeps the entries it
  finished, once the service sends them: `check --all` counts them, checks no
  more batches, and says why in `stopped`; `verify_many` writes them and stops
  rather than sending its chunk again, and a resumed run sends only the rest.
- `--file-timeout` and `--proof-timeout` outside 1 to 300 are refused before
  any request, naming the option and its range. The service's own refusal of a
  payload field now names it, as `payload.timeout`, with its bound.
- The docs say that a lakefile's `warningAsError` is not applied, and what
  `suggest` tries without `--tactic`: no library search unless asked
  (`--tactic 'exact?'`), and premises from the same file.
- `simplify-proofs` and `repair-proofs` on a file that fails outside the
  targets answer `rejected` with `file_has_errors` and the file's first errors
  in `diagnostics`, not `failed`. A failed attempt gives its first error in
  `diagnostic`, so a tactic's failure reads apart from the file's.
- The docs give the diagnostic limits: 32 a file, 4 KiB a message.
- A `timeout` keeps what Lean printed before its time ran out in
  `diagnostics`, when Lean returned it.
- A strict check's export is limited to 64 MiB, counting every project file the
  checked file imports. A file past it is `infrastructure_failure` with
  `resource_limit`, not retryable, and its message says to strict-check the
  files it imports instead. The docs list the limit.
- `timing` gives `local_imports_modules` and `local_imports_rebuilt` beside
  `local_imports_ms`: how many of the project's own modules the import
  preparation covered, and how many of them Lean built rather than reused. The
  docs say that this time counts against the operation's time limit.
- An `axioms` rejection's `failure.message` ends with LeanWarp's reason
  (`LeanWarp reported: …`), cut to 2,000 characters. What a strict check
  accepts is unchanged: the docs say that a file whose expected error leaves a
  `sorry` in an `example`, such as a `#guard_msgs` test of an elaboration
  error, cannot pass it, and passes a draft check, as it passes `lake build`.

## 0.2.15

### Whole Lake projects

- The first `leanwarp connect` in a Lake project uploads every `.lean` file of the
  project once and builds it, as the project's **base**. A workspace then holds
  only what differs from the base: edited, added and deleted files. A sync sends
  only those, and a file that is back as the base has it is no longer a
  difference. The limit of 256 files and 1 MiB is gone: a base holds up to 4,096
  files and 128 MiB, 8 MiB each, and the differences up to 1,024 paths and 4 MiB.
  Plain `.lean` files outside a Lake project have no base, and the same 1,024
  paths and 4 MiB. Results of a Lake project name their base in `base_sha256`.
- A Lake project connected with an earlier SDK must connect again: run
  `leanwarp stop`, `leanwarp disconnect`, then `leanwarp connect`.
- LeanWarp requires 0.2.15: older SDKs are refused new work with
  `sdk_upgrade_required` (they can still read results, cancel, stop and delete).
- `leanwarp connect` uses the base there is, or builds the first one; checks and
  syncs never build one. `--new-base` builds a new base from the files as they
  are, for every folder that uses it, `--base NAME` uses a separate one, such as
  for a pull request's code, and `--no-build` builds nothing. MCP `connect` takes
  `base`, `new_base` and `build`.
- `connect --ephemeral` in a Lake project builds nothing and never replaces the
  default base, unless `--base` names a separate base: in CI, connect once
  yourself first.
- Bases belong to your account and are found by the project's package name, so a
  base may have been built from another project of the same name. `connect`
  answers `base.missing` when `--no-build` or `--ephemeral` lets it use only a
  base that does not exist, and says how to build one. It answers `base.changed`,
  naming what differs, when the dependencies, the configuration or a file the
  build read differ from the base: it builds nothing, names the base and the
  project, and offers both ways on, each charged from prepaid credit:
  `--base NAME` builds a separate base and leaves that one as it is, and
  `--new-base` replaces it for every folder that uses it. Give your `--max-spend` if you set
  one, and repeat every original `--library` flag. Either refusal also names the
  base this folder last connected with, when that is another. `changes.too_large`
  and `base.too_large` name the limit that was passed.
- A `lakefile.toml` that differs from the one this folder connected with only in
  comments or layout keeps the base. `connect` adds a `note` when the base has
  files this folder does not.
- `connect --workspace ID` attaches to the environment that workspace was made
  in, even after another checkout built a new base under the same name. It builds
  nothing and moves no base name, and it refuses a project whose configuration is
  not that environment's.
- A file whose path is no module LeanWarp can check, such as
  `scripts/run-it.lean`, no longer stops a Lake project's upload. `check --all`
  lists such files under `cannot_check` and counts them as `not_checked`. Plain
  files outside a Lake project are still module paths.
- In a Lake project, a draft check (`check --draft`, `check-files --draft`),
  `inspect`, `try-tactics`, `holes` and `proof-states` may reuse an older build of
  an imported file that reads another file as text (such as with
  `include_str`); a strict check and `verify` never do. Files that Lean reads
  while compiling are not uploaded, so a check that needs one fails with a
  message saying so.
- A project with both `lakefile.lean` and `lakefile.toml` uses `lakefile.lean`,
  as Lake does, instead of failing its build.
- A Lake project that locks neither Mathlib nor a package Mathlib uses gets no
  Mathlib, so its workers start faster. Its environment is built once more, from
  prepaid credit, on its next new connect; existing workspaces keep theirs.
- Building a file's local imports may use the operation's whole time limit, not
  300 seconds. When that time runs out, the worker keeps the modules it built for
  a retry, unless the build cannot be stopped in time; then the next operation
  starts on a new worker.

### Connecting

- `connect` starts the project's worker and returns without waiting for it, so
  the first check is quicker and uses that worker. If the worker can't start,
  `connect` still succeeds and the first operation starts one. An unused worker
  stops after the idle timeout, and is billed until then. It is off in CI (when
  `CI` is set to anything but empty, `0` or `false`, ignoring case and spaces);
  to turn it off elsewhere, set `LEANWARP_EARLY_START=off`.
- Before it builds anything, `connect` refuses a spending cap below the worker's
  hold, naming both, and a `--library PACKAGE/TARGET` whose package the lock does
  not name, or whose library its checked-out lakefile does not declare. Before it
  creates a workspace or starts a worker, it refuses a project the first sync
  would refuse (a file too large, a path that cannot upload, too many changes).
- `leanwarp connect` reports a build's progress on stderr whether or not it runs
  in a terminal, and repeats it every five minutes while the build stays in one
  phase. Python's `connect(progress=...)` is called then too.
- A failed environment build's error has the build's own code, such as
  `build_interrupted`, instead of `local_error`, and is `retryable` when the
  build's action is a retry. `connect --retry` (MCP `connect` with `retry`)
  waits for a failed build's cleanup to finish, within the connect timeout, and
  then retries it, instead of refusing while cleanup runs.
- A build that LeanWarp interrupted is not charged: when LeanWarp restarted or
  its storage failed, a step of the build failed to start, or the build stopped
  before the project's own configuration or build began, what it was charged is credited back
  automatically once its billing settles, up to $20 per build. Any other stop
  while the project's own build runs is charged; contact LeanWarp to have one
  reviewed.
- A file that changes while a connect or sync reads the project is refused by
  name, also a `.lean` file edited in place at the same size on a file system
  whose timestamps step too coarsely to show the edit. Run the command again.
- `disconnect` right after `stop` waits up to two minutes for the worker to
  finish stopping, then says to wait if it has not.
- `leanwarp doctor` no longer reports `compatible: "undecided"`: a file that
  cannot be uploaded is `false`.
- `leanwarp files` counts the Lean files inside ignored folders in
  `ignored_lean_files`.
- `.leanwarp/` holds a `.gitignore` of its own, so git leaves the folder out.

### Checking

- A strict `check --all` reuses a pass recorded in this folder for a file that,
  with every project file it imports, is unchanged under the same check
  identity: such a file is `ok` with `cached: true` and is not checked again, and
  `cached` counts them. A file that could read another file while it is checked,
  or imports one that could, is never recorded: its text names `include_str`,
  file or process IO, `unsafe`, `#eval` or its kin, `initialize`, or its own
  elaborators, macros or simprocs, even in a comment. A library's macro that
  reads project files goes unseen. `--no-cache` checks every file again;
  `verify` and `--draft` never use the record. The record is a local speed-up
  that anyone who can write the folder can change, so a report holding a cached
  pass says so in `note`. Gate CI on the whole project with
  `check --all --no-cache`, and certify a proof of a fixed statement with
  `verify`.
- `check --all --file-timeout SECONDS` sets each file's time. A file that timed
  out among a batch's other files is checked again on its own, once, after the
  batches. When that check ends `ok`, `error`, `rejected` or `timeout`, the
  file's row is that check's, with `rechecked: true`, and is `timeout` only if
  the file timed out alone too; otherwise the batch's `timeout` stands.
- Later batches of `check --all` reuse its first scan of the project's files:
  each only checks every file's status, and reads again just a file whose status
  changed or is too recent to trust. A file edited mid-run still stops the run.
- A single `check` gives Lean 60 seconds of its own work on the file, as
  `check-files` does by default, so a proof that never ends is a `timeout`. For a
  longer limit, use `check-files FILE --file-timeout SECONDS`.
- A `check-files` or `verify-batch` entry the operation's time limit cut off or
  never reached is `not_checked`, not `timeout`, with `failure.kind`
  `time_limit` and `retryable: true`, so the rule "retry the entries whose
  `failure.retryable` is true" covers it, and `execution.stopped_by` is
  `time_limit`. An entry a cancellation left `not_checked` has no `failure`.
  Every cancelled operation that had started keeps the `execution` and `timing`
  recorded before it stopped, not only a batch.
- A file's or proof's `timeout` bounds Lean's own work. Waiting for a worker and
  LeanWarp's independent re-check (its export, then the checker) count only
  against the operation's time limit, and a re-check that limit stops is
  `not_checked` with `failure.kind` `time_limit`. A source using `native_decide`
  exports within its own `timeout`, and a proof with a `target` has all its
  fixed-target work, re-check included, bounded by it (its waits only by the
  operation's).
- A source that Lean stops reading before its end (for example at `#exit`, or an
  `import` after the header) no longer gets a verdict: its status is
  `infrastructure_failure` with the failure kind `incomplete_reading`, since the
  rest was never checked. It used to be `error`. It is not retryable: change the
  source.
- A fixed-target verification also counts as verified with the receipt policy
  `fixed_target_kernel_check_v3`. `fixed_target_kernel_check_v2` still counts.
- `holes` lists only placeholders that may still need a proof: one Lean filled,
  such as a term `_`, is counted in `resolved_count` but not listed. `have2lemma`
  extracts a `have` from a recursive theorem instead of refusing it with
  `changes_dependencies`.
- `simplify-proofs` and `repair-proofs` return the edits that pass when others
  do not: a target whose edit was left out has `reason` and, when another
  declaration decided it, `blocked_by`, and the rest of the file is returned.
- A rewrite attempt's time limit covers only the theorem it changes:
  `--tactic-timeout`, or the tactic's own budget, plus time for the rest of that
  theorem. Each target of `simplify-proofs` and `repair-proofs` lists its
  `attempts`, and an attempt that ran out of time says what ran out in
  `timed_out`: `declaration`, `file` or `operation`. `operation_timed_out` says
  that the operation's time ran out, for `sorry2lemma` and `have2lemma` too. A
  rewrite whose time ran out before it found any target is `failed`, with no
  verdict (exit `4`). `budget_too_small` is no longer returned.
- A rewrite result too large to return leaves out skipped entries of `targets`
  first: `targets_omitted` counts them, and `skipped` still counts all.
- `proof-states --max-bytes` outside 4096 to 524288 is refused locally.

### Results

- A failed operation has `retryable`, beside its `error_code` and
  `error_message`: true when LeanWarp, not the work, stopped it, such as
  `runtime_unavailable` or `worker_start_timeout`, so submitting it again may
  succeed. It is in the compact MCP result too.
- A `check-files` or `verify-batch` entry that ran has `timing`: `wait_ms`,
  `elaboration_ms` (with `imports_ms` inside it) and, for a strict entry,
  `export_ms` and `checker_ms`, so a timeout shows which part used the time. Its
  `elapsed_ms` is its whole run after the wait for a worker; a targeted entry's
  includes its waits. An operation's `timing` also has `export_ms` and
  `checker_ms` for a strict `check`, and its `elaboration_ms` is Lean's own work
  only.
- A `worker_start_timeout` keeps how far the start got in `timing`: `port_ms`
  once the worker first answered, and its `isolation_ms` and `library_ms` once
  it reported them.
- `resources` reports a usage-based worker's reserved memory: it is
  sized to your project's libraries, from `memory_request_mib` up, and the
  starting rate is the smallest reservation's.

### Agents and MCP

- The installed skill follows the installed release. After an upgrade by any
  means, such as `uv tool upgrade leanwarp` or `pip install -U leanwarp`, the
  next `connect` (command or MCP tool) refreshes the skill files
  `leanwarp setup` installed, as `setup --refresh` does, and leaves any you have
  changed.
- `leanwarp setup` installs the skill for Cursor, in `~/.cursor/skills`, and sets
  up Antigravity: the skill in `~/.gemini/config/skills` and the MCP server in
  `~/.gemini/config/mcp_config.json`, when `~/.gemini/config` exists.
- The MCP server logs only warnings to stderr, not every HTTP request.
- The guide says to give each agent its own folder and not to run Lean locally
  while LeanWarp is connected; that one operation runs at a time in a project (a
  second is refused with `operation_running`); that `try-tactics` works only at a
  `sorry` or `?_`; and that `verify` can't check a statement over the project's
  own definitions. It says what to do about `operation_running`,
  `worker_start_timeout` and `build_interrupted`, gives each operation's default
  time limit (120 seconds for most; 600 for `suggest`, `simplify-proofs`,
  `repair-proofs`, `check-files` and `verify-batch`; 330 for `verify`), says
  that the spending cap counts the worker's hold, and documents `inspect`'s
  `status: metadata_only`.

## 0.2.14

- `leanwarp connect` sends several of the files the environment is built from at
  once. No upload request starts after the connect deadline, and once one upload
  fails no new one starts.
- `leanwarp doctor` reports `compatible: "undecided"` and exits 0 when only
  `connect` can tell whether a project runs: a `lakefile.lean` may read a file
  that could not be uploaded, and files it reads are not uploaded. A definite no
  is still `false`, with exit 1.
- Inside a Lake project, LeanWarp runs only from the project's main folder, where
  its lakefile is. From a folder inside it, an import could find a different file
  than a local build does, so a proof that fails locally could pass; the lakefile's
  Lean options were also left out. Now `connect`, `sync`, `apply`, `reconcile`
  and new checks are refused there before anything is sent. Pruning is also
  refused, since the file list would use the wrong paths. Commands such as
  `wait` no longer resend a pending write from a subfolder. Explicit `recover`
  can still send that saved request using its original paths. Give file paths from
  the project root, such as `sub/A.lean`, even with `srcDir = "sub"`.
  A folder with its own lakefile is a
  project of its own. If you have a session open in a folder inside a project, run
  `leanwarp stop` there, then `leanwarp connect` from the main folder.
- A build that fails because a project has both `lakefile.lean` and
  `lakefile.toml` says what to do: remove or rename `lakefile.toml`.
- A cancelled batch keeps the `execution` and `timing` recorded before it stopped,
  and `execution.stopped_by` says what stopped it, when known: `caller` or
  `time_limit`.
- Two new parts of `timing` appear when a worker reports them:
  `local_imports_ms` (building the project's own imported files) and `library_ms`
  (preparing the Lean libraries when a worker starts).
- LeanWarp requires 0.2.14: older SDKs are refused new work with
  `sdk_upgrade_required` (they can still read results, cancel, stop and delete).

## 0.2.13

- `leanwarp mcp` switches to a release installed while it runs, such as by
  `leanwarp update`, by itself: between requests, once none of its work is still
  running, on the same connection, and then tells the client its tools changed.
  Operations started before the switch can still be waited on and cancelled.
  Updating no longer means restarting the agent or MCP client. If the server
  cannot switch, it keeps serving on the older release, tries again on later
  requests, and its successful results carry `update_installed`.
- The agent skill runs `leanwarp update` itself: between tasks when a result
  carries `update_available`, and straight away, retrying the command, when the
  service answers `sdk_upgrade_required`.
- LeanWarp requires 0.2.13: older SDKs are refused new work with
  `sdk_upgrade_required` (they can still read results, cancel, stop and delete).
  Coming from 0.2.12 or earlier, restart your agent or MCP client once after
  updating. From this release, the installed command picks up compatible updates
  between calls. A separate `uvx` installation has its own version.
- If your workspace’s worker is starting or stopping, the API returns HTTP 503
  (`workspace_busy`). Retry after the delay in the `Retry-After` header.

## 0.2.12

- A connected project whose build read a file committed to Git stays connected
  across commits that keep that file's committed contents, such as a commit that
  changes only a proof. A commit that edits, deletes or replaces the file still
  needs `leanwarp disconnect` and `leanwarp connect`. A project connected with an
  earlier SDK keeps its earlier behaviour until it connects again.
- When several ready environments could serve a project, only the files the
  selected environment's build read are kept out of source sync. A Lean file
  only another environment read is synced like any other source, so its imports
  resolve and editing it no longer asks for a reconnect.
- `AsyncLeanWarpCloud` runs its calls on its own threads, one per slot of
  `concurrency`, instead of the event loop's default executor, so held calls
  no longer delay the application's own `asyncio.to_thread` work. A call that
  has not started when `close()` begins never starts, a call the threads refuse
  gives its slot back, and a call whose caller stopped waiting no longer
  reports an unhandled error when it fails.
- `leanwarp doctor` reports a project as not ready (`compatible: false`, exit
  1) when its first sync would refuse it, such as for an oversized source, and
  names the problem in `message`.
- Files the environment's build read are no longer counted against the upload
  limits, or read, when sources sync; `leanwarp doctor` counts the same files.
  A small proof file next to large configuration files now syncs.
- `leanwarp versions` works without an API key, as the list it prints is
  public.
- The agent skill explains how to time LeanWarp fairly: it keeps state, so
  compare first runs with first runs and warm repeats with warm repeats.

## 0.2.11

- LeanWarp serves the Lean 4 versions from 4.26.0 that `leanwarp versions`
  lists, stable versions and release candidates. Plain files without a
  `lean-toolchain` use the newest served stable version that has Mathlib.
- After this update, an existing project environment must be connected again
  once before it runs, and that build is charged like any other.
- Uploads leave out the project files the environment's Lake configuration
  read when it was built, so an update no longer fails with
  `sealed_configuration_path`. With an earlier SDK, add such a file to
  `.leanwarpignore`.
- Cancelling an MCP tool call no longer closes the connection. The server's
  other tools stay usable, so `status` finds any operation the cancelled call
  submitted and `cancel` or `stop` ends it.
- Lean options are read from the lakefile Lake uses: `lakefile.lean` when both
  formats exist. In a `lakefile.lean`, options named by an earlier
  `Array LeanOption` definition are read under the standard `open Lake DSL`
  header.
- `leanwarp files` reports every module root the service reserves, such as
  `Batteries`, naming the root, instead of listing the file as uploadable.
- In Python, resending `submit` after a lost response matches the earlier
  payload by its JSON value: a tuple matches a list, and `1` no longer matches
  `true`.
- MCP `wait` is marked destructive, not read-only: without an `operation_id` it
  first resends a saved request whose response was lost, as `recover` does, and
  that request can delete workspace files.
- `prune` gives no confirmation token once another client has moved the
  workspace ahead; run `leanwarp reconcile`, then `prune` again.
- A stop retried with a `generation` that a newer worker has replaced is
  refused with `generation_superseded`, instead of answering with the newer
  worker's state.
- `leanwarp connect --no-mathlib` (`mathlib=False` in Python, `mathlib: false`
  in MCP `connect`) runs plain Lean files on core Lean alone, without Mathlib.
  The environment is ready at once, starts faster and builds nothing. Mathlib
  stays the default, and the choice is never read from the files' imports.
- `--no-mathlib` on a Lake project is refused before anything is sent: its
  libraries are the ones its `lake-manifest.json` locks.
- The choice is part of the workspace's environment. To change it, run
  `leanwarp stop`, `leanwarp disconnect`, then `leanwarp connect` again; a
  connect with the other choice while connected is refused.
- `connect --library package/Target` (repeatable; `libraries=[...]` in Python
  and MCP) builds a dependency's other library beside its default ones, such as
  `mathlib/Archive`. The libraries are part of the environment. A library Lake
  does not find is refused with `unknown_library` before anything is built, and
  a check that imports a module from a library the environment does not build
  names the `--library` to add.
- A lakefile that reads files of the project itself builds and loads: workers
  keep those files as the build read them. The SDK skips unchanged configuration
  files when syncing your proofs.

## 0.2.10

- Connect plain Lean files to a ready environment, or connect a Lake project to
  its pinned dependencies. Preparing a new project environment uses prepaid
  credit when builds are available. Reusing a ready environment is free.
- Run `leanwarp update` to upgrade from 0.2.9 or earlier. For a previously
  connected project, run `leanwarp stop`, `leanwarp disconnect`, then
  `leanwarp connect` to create a workspace in its new environment. The new service lists toolchains at `/versions` and creates
  workspaces using an account-owned `environment_id`.
- `connect` waits up to four hours for a build by default; `--timeout SECONDS`
  (`timeout=` in Python) changes it. When the wait ends first, `ConnectTimeout`
  is raised and the CLI exits with code 3. Run `connect` again in the same project
  to start the build or rejoin one already in progress. Exit code 3 still also means an
  operation is running: run `leanwarp wait`, never submit it again.
- MCP `connect` returns `state: building` after about 40 seconds while a build
  goes on; call it again to keep waiting.
- `connect --retry` builds a failed environment again once its cause is fixed.
  After `stored_file_missing` it also uploads the missing file again.
- A lakefile that reads files outside the project gets them from `connect`,
  which must keep running while the build asks: only inside path dependencies
  and the directories listed in `.leanwarpread`. A project that a worker cannot
  load the same way from `lean-toolchain`, the lakefile and `lake-manifest.json`
  alone, such as one whose lakefile reads other files when Lake loads it, is
  refused with `configuration_not_reproducible`.
- Each dependency's default libraries are built; importing a module from its
  other libraries is refused with an error naming it.
- Private GitHub dependencies are connected in the dashboard with a GitHub
  account that administers them; until then, connecting returns
  `grant_required`. Paused access keeps your workspaces, files and results.
- A path dependency sends its files except what its own top-level `.gitignore`
  and `.leanwarpignore` leave out, build outputs, version control and
  credential files (`.env*`, `.npmrc`, SSH private keys, `*.pem`, `*.key` and
  similar), which are never uploaded or sent; a build that reads a file its
  ignore files leave out is refused. `leanwarp files --dependencies` (MCP
  `files` with `dependencies`) lists the files `connect` sends.
- A package URL in `lake-manifest.json`, `.lake/package-overrides.json` or a
  path dependency's own manifest, or a lakefile URL, with a credential in it is
  refused before anything is sent;
  connect private GitHub repositories in the dashboard instead.

- `verify_many` checks a dataset of proofs, each against its own statement,
  in chunks of up to 64 spread over several workspaces. Verdicts stream to a
  JSONL file as they arrive, each with the item's stable `id` and the
  `target_sha256` of the statement it was checked against. Run it again with
  the same output to resume: written items are skipped and an interrupted
  chunk is read back or, within 6 days, replayed, never charged twice; an
  older one runs again only with `rerun_lost=True`. A written verdict is kept
  only for the same proof, target and settings (its `input_sha256`); a resumed
  run that changes any of them is refused. An output is verified in one
  environment, named by `environment_id` on each line: once its first proof
  chunk is journaled or a verdict written, a resumed run in another is refused.
  Each line's `decided` is false for `timeout`,
  `infrastructure_failure` and `not_checked`, which the summary counts as
  `undecided`, not `failed`; resuming skips them, so retry them in a new
  output. One run at a time uses an output. Items need a `target` unless
  `require_target=False`.
- `AsyncLeanWarpCloud`: every client method as a coroutine, with the same
  retries and deadlines.
- `proof_states` (`leanwarp proof-states`, MCP `proof_states`) lists every
  tactic in a file with its goals before and after, a page per call, instead of
  an `inspect` per tactic.

## 0.2.9

- Three proof rewrites, each written into the file by `apply`:
  `have2lemma` moves each named `have` into its own lemma, `simplify-proofs`
  replaces theorem proofs with shorter ones that still check, and
  `repair-proofs` attempts to fill `sorry` holes within the repair limit and
  time budget. LeanWarp returns the rewritten file only once it has no errors,
  keeps every statement, and each theorem repaired or simplified is complete;
  otherwise `status` is `rejected` with a `reason`.
- The CLI's `check`, `inspect` and `try-tactics` take `--retention short`, and
  the MCP tools `check`, `inspect` and `try_tactics` take `retention`.
- Inspect a tactic in a completed proof or a proof hole. `no_goals` identifies
  a known empty tactic state. `omitted` counts hidden goals. Compact MCP
  answers preserve complete selections and goals when they fit.
- Tactic trials share one capture and race. The default limit sums their
  budgets, adds 100 ms, rounds up to seconds and adds 30 seconds, bounded to
  120–600 seconds. A shorter explicit limit scales the budgets down. An identical
  retry after an upgrade reuses the accepted operation even if the default changed.
- If every tactic was skipped, `try-tactics` reports no verdict (CLI exit `4`).
  If a trial ran, read its outcome to see whether it closed the goal.
- A workspace stop can return `stopping`. Billing for that generation has ended
  while cleanup finishes. The Python client sends a stop without a generation
  once. Pass the workspace generation to retry the same stop safely.
- Draft and strict checks report `timing.imports_ms` when Lean measured import loading.

## 0.2.8

- `check`, `inspect` and `try_tactics` take `retention="short"`: a finished
  result is then eligible for removal about 60 seconds after it finishes, so a
  search loop need not delete each one. The default stays `"standard"`.
- If `apply` reports a `revision_conflict`, it keeps your local files. Check
  whether the edit was written, then use `reconcile` to review what `sync`
  would upload or delete.
- `apply` run again after an upload whose response was lost reports `applied`
  when that upload landed, instead of asking to run the operation again.

## 0.2.7

- Every result says whether there was a verdict. A check, batch entry or
  verification is `ok`, `error` or `rejected` (a verdict), or `timeout`,
  `infrastructure_failure` or `not_checked` (no verdict, with
  `failure.retryable`). With no verdict, `decided` is `false` and the CLI exits
  `4`: retry rather than change the proof. A batch is `ok`, `failed` or
  `incomplete`.
- A `verify_batch` entry can carry a `target` (`context`, `statement`,
  `declaration`) to check it against that statement, with a receipt when
  accepted. Receipts use the policy `fixed_target_kernel_check_v2`, which
  `OperationOutcome.verified` requires.
- A `check` sent over HTTP is strict unless it says `"strict": false`.
- `suggest` no longer has a `partial` tier. A suggestion must close its
  declaration even if other declarations still have holes.
- A batch entry without `timeout` has 60 seconds. A `timeout` the operation
  cannot honour is refused when it is submitted.
- Lean options set in your `lakefile` apply to every check and verification.
  `leanwarp status` names any that are not applied.
- `check_files` and `verify_batch` run proofs that share imports together, keep
  the entries that finished when cancelled, and keep each failing entry's first
  error when results are shortened. A long Lean message keeps its start and its
  goals.
- A brief outage no longer ends a wait. `wait()` keeps polling through `429`,
  `5xx` and dropped connections, `stop`, `cancel` and `delete` are retried, and
  after a lost response the next command resends the request with the same key.
- Every error is a `LeanWarpError` with `code`, `status`, `message`,
  `retryable` and `retry_after`.
- `delete_operation(id)` frees a finished result's storage, and
  `wait_operations(ids)` waits on up to 100 operations at once.
- MCP tools can be called in parallel and take an `operation_id`. Results are
  compact, errors first; pass `detail: "full"` for everything.
- For CI: `leanwarp connect --ephemeral`, `leanwarp check --all` and
  `leanwarp stop --delete`, and `--block` to wait for any operation. The
  getting-started guide has a GitHub Actions recipe.
- `inspect` at a position that selects no single proof hole returns
  `cursor_outside_proof` or `ambiguous_cursor_capture`.
- Connecting from a partial checkout keeps the workspace's other files, listed
  under `remote_only`; `leanwarp prune` deletes them once you confirm.
- `leanwarp setup --remove` undoes `leanwarp setup`, and `LEANWARP_FEEDBACK=off`
  turns off feedback.
- The agent skill starts with setup (install, sign in, connect), so an agent can
  set LeanWarp up from
  `https://isagoge.in/leanwarp/skill.md`.
- The SDK runs on Python 3.10 to 3.14 and accepts older releases of its
  dependencies.
- When support for your SDK release is due to end, results show the date under
  `update_available`.

## 0.2.6

- Changed files and the operation that uses them now go to the service in one
  request, so checks and other operations start sooner.
- The HTTP API reference covers `POST /workspaces/{workspace_id}/run`, which
  uploads files and submits an operation together.
- The reference explains how `timeout` works in `check_files` and `verify_batch`:
  it starts once imports have loaded, except for sources using `native_decide`,
  and a short `timeout_seconds` still returns finished results.
- Results now document `engine_` errors on a single batch entry and the
  `elaboration_ms`, `proof_state_ms` and `tactics_ms` timings.
- The getting-started guide explains how to restate Lean options from your
  `lakefile` as `set_option` lines.

## 0.2.5

- The MCP server is listed in the official
  [MCP Registry](https://registry.modelcontextprotocol.io) as
  `io.github.Isagoge-Labs/leanwarp`.
- The documentation is now at
  [isagoge.in/leanwarp/docs](https://isagoge.in/leanwarp/docs). The README and
  the package's links point there.
- The getting-started guide, agent setup, reference and HTTP API pages are
  rewritten to be shorter and simpler.
