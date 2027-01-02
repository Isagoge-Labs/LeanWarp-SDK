# LeanWarp reference

## Commands

Run commands from the Lean project's main folder (where a Lake project's lakefile
is), or pass `leanwarp --project DIR`, and give file paths from there, such as
`sub/A.lean`. If a session is open in a folder inside a Lake project, run
`leanwarp stop` there, then `leanwarp connect` from the main folder. A terminal
shows text. Use `--json` for the same JSON object a pipe receives. `leanwarp COMMAND --help` lists its options.

A **workspace** holds the project's uploaded files and results on LeanWarp. A
**worker** is the server that runs Lean for it. Each upload makes a new
**revision**.

| Command | What it does |
| --- | --- |
| `auth login [--no-browser]`, `auth logout` | Open the dashboard to create a key, then save the key you paste. `logout` forgets the key on this machine. |
| `setup [--agent NAME] [--no-mcp] [--refresh]` | Install the skill and MCP server for the agents installed here: Claude Code, Codex, Cursor, Antigravity and `~/.agents`. `--refresh` only replaces the skills `setup` already installed, and leaves MCP configuration alone. No key needed. |
| `setup --remove [--agent NAME]` | Remove what `setup` recorded installing in `~/.config/leanwarp/setup.json`, and only what is still as it wrote it: a changed file or entry stays and is reported `modified`. Without a record, nothing is removed. |
| `update` | Upgrade `leanwarp` to the latest release and refresh the skills `setup` installed. A running MCP server started from the installed command picks up compatible updates between calls. |
| `doctor` | Show the project's toolchain, its environment and whether it runs, and summarise the upload. For a Lake project, `build_example` gives its Lean files and their size, what a base build is charged for, what a connect that builds one waits for, and how long a past one took from start to ready; `connect` repeats it on stderr before a build. Starts no worker. Before you sign in, it checks the toolchain against the supported ones. `compatible` is `true` or `false`. A connection whose workspace LeanWarp no longer has (deleted in the dashboard, say) is `connected: false` with `workspace_gone: true`, and its `message` says to run `disconnect`. `--show-url` adds the LeanWarp service URL it talks to (`base_url`). |
| `files [--dependencies]` | List the Lean files that would upload, their sizes and any problems: before a Lake project's first connect, all of them; after it, those that differ from its base, with the base's files that are gone under `deleted`. `limits` are for that upload, as its `for` says. `--dependencies` adds the path-dependency files `connect` sends, with their sizes. No key needed. |
| `connect [--timeout SECONDS] [--retry] [--max-spend USD] [--ephemeral] [--base NAME] [--new-base] [--no-build] [--no-mathlib] [--library PACKAGE/TARGET]` | Build the project's environment and [base](#the-base) once, wait until it is ready, create the project's workspace and usually start its worker, without waiting for the worker. `--retry` builds again after a failure you fixed. The default wait is four hours. If it expires, run the same `connect` again to rejoin the build. `--max-spend` puts a limit the user gave on the new workspace, which only the account owner changes; a new environment build counts toward the account's shared limit and credit, not the workspace's. `--ephemeral` makes it this run's alone, for `stop --delete` to delete, and builds nothing unless `--base` names a separate base. `--base`, `--new-base` and `--no-build` choose the [base](#the-base). `--no-mathlib` runs plain Lean files on core Lean alone. `--library` also builds that library of a dependency, such as `mathlib/Archive`; repeat it for more. When the account can hold fewer than five more workspaces, it says so on stderr (`workspaces_note` in Python and MCP): delete those no longer needed with `delete`. On stderr it says when the project's files start to upload, a count that includes the lakefile, and where a build is every minute it waits. When the base left out some of the project's modules, it says on stderr how many and why: they compiled with dependencies the base could not track (`excluded`), or failed to build (see [The base](#the-base)). `budget` summarizes what new work can spend, and `spending_note` warns when that is less than the worker's startup hold, or when `--max-spend` leaves little room beside that hold: each worker start needs the hold free under the limit; see [Spending limits](#spending-limits). `capacity_note` warns when the environment loads libraries so large that checks that run at the same time may take longer than usual, and some may be retried. For more capacity, the user can email contact@isagoge.in. |
| `connect --workspace ID` | Connect the project to an existing workspace instead, such as one from another machine. Reports what the next sync uploads or deletes, and the files only the workspace has (`remote_only`), which stay. For a core Lean workspace, add `--no-mathlib` (MCP: `mathlib: false` beside `workspace_id`). |
| `check FILE [--draft [--through edit\|LINE]] [--file-timeout SECONDS] [--retention short] [--recheck-libraries]` | Compile a file and report Lean's errors and warnings. `--through` stops a draft check after the command you changed, or the one a line is in. Lean's work on the file has `--file-timeout` seconds, or 60. `--recheck-libraries` (strict only) re-checks with Lean's kernel what the file uses of the libraries your environment's build compiled, instead of trusting them. |
| `check --all [--draft] [--file-timeout SECONDS] [--no-cache] [--every-file] [--recheck-libraries]` | Check the project's files, in batches of up to 64, as one result: over a base, its libraries' modules and the files changed or added since; with `--every-file`, or with plain files, every file the project uploads. To check fewer, leave folders out in `.leanwarpignore`. Each file has `--file-timeout` seconds, or 60. A strict run can reuse local passes for plain files or a base that kept modules, has no exclusions and accounts for every source read. For CI, use `--no-cache` to check the same files without reusing passes. It still records eligible passes for the next run. Waits until the last batch finishes. With `--recheck-libraries`, as for `check`, a recorded pass that trusted libraries is checked again. |
| `inspect FILE --line N --column N [--retention short]` | Show the goals and hypotheses at a tactic or proof hole. An outside or ambiguous position returns `cursor_outside_proof` or `ambiguous_cursor_capture`. |
| `try-tactics FILE --line N --column N --tactic T [--tactic T …] [--goals] [--tactic-timeout MS] [--retention short]` | Try tactics at a `sorry` or `?_` without editing the file. `--goals` shows the goals each leaves. Any other position returns `cursor_outside_proof` or `ambiguous_cursor_capture`. |
| `verify FILE --declaration NAME --target STATEMENT [--context-file PATH]` | Check that a declaration proves exactly the given statement. The whole file is audited. A `sorry` in another declaration can block verification. Finish it or isolate the theorem with its dependencies. |
| `verify FILE --against CHALLENGE [--theorem NAME …] [--stop-at-first-rejection]` | Check in one pass that a file proves the theorems a challenge file states with `sorry` for their proofs: all of them, or those named. See [Many theorems at once](#many-theorems-at-once). |
| `holes FILE [--no-goals] [--at LINE:COLUMN [--at …]]` | List every `sorry` and `?_` with its position, and the goals of the first 16; with `--at` (up to 8), only the holes there, each with its goals. |
| `proof-states FILE [--cursor N] [--max-bytes N]` | List every tactic in the file with its goals before and after, one page at a time. Pass a page's `next_cursor` as `--cursor` for the next. |
| `suggest FILE --line N --column N [--tactic T …] [--tactic-timeout MS]` | Find a tactic that closes the hole at a position. Never edits the file. |
| `apply` | Write the latest `suggest`, `sorry2lemma`, `have2lemma`, `simplify-proofs` or `repair-proofs` result into its file and upload it. |
| `sorry2lemma FILE [--max N] [--prefix NAME] [--strict-final-check]` | For each theorem that still has a `sorry`, move its proof into a named lemma, and make the theorem use that lemma. Never edits the file. |
| `have2lemma FILE [--max N] [--prefix NAME]` | Move each named `have` in a theorem's proof into its own lemma, which the `have` then uses. Never edits the file. |
| `simplify-proofs FILE [--tactic T …] [--tactic-timeout MS] [--max N] [--min-saving BYTES]` | Replace theorem proofs with shorter tactic proofs that still check, filling a `sorry` one of its tactics proves too. Never edits the file. |
| `repair-proofs FILE [--tactic T …] [--tactic-timeout MS] [--max N]` | Try to repair `sorry` holes within the time budget and repair limit. Never edits the file. |
| `declarations FILE [--name NAME …]` | List the declarations a file adds, with types and dependencies. With `--name` (up to 32), only those, each with how it uses each dependency, the module that provides it, and the axioms behind it. |
| `check-files FILE [FILE …] [--draft] [--file-timeout SECONDS] [--recheck-libraries]` | Check up to 64 files, in one operation for each set of Lean options their libraries use. Strict unless `--draft`. `--recheck-libraries` as for `check`. |
| `verify-batch FILE.jsonl [--draft] [--proof-timeout SECONDS] [--recheck-libraries]` | Check up to 64 inline proofs in one operation. Strict unless `--draft`. `--recheck-libraries` as for `check`, for proofs without a target (one with a target re-checks what it uses already). Each line of the file is `{"custom_id": "...", "proof": "..."}`, optionally with `"target": {"context": "...", "statement": "...", "declaration": "..."}` to bind the proof to a statement. Pass `-` to read standard input. The proofs are not uploaded as files. |
| `analyze ANALYZER MODULE [MODULE …] [--import MODULE] [--timeout SECONDS] [--retry-failed] [--output DIR]` | Run a Lean program over the project's built modules, or its packages', and keep the data it returns as JSON Lines. Waits until it is done; the same command continues one that ended early. See [Analyze](#analyze). |
| `analyze exports --source` | Print LeanWarp's own analyzer, to copy and change. No key needed. |
| `sync` | Upload changed files and remove deleted ones, without running Lean. Every operation does this first. |
| `wait [--timeout SECONDS \| --block]` | Wait for the latest operation's result: up to `--timeout` (default 300), or with `--block` until it finishes. |
| `status` | Show the workspace, the latest operation and the workspace's use of each history limit. While a request awaits recovery, `pending_request` replaces the previous operation. Run `leanwarp recover` to resolve it. An operation a spending limit or the credit stopped has its `money_stop`, as the CLI's and MCP's `wait` show it; Python's `wait` returns the stored operation, without it. `lean_options` are the lakefile's Lean options every check applies; `lean_options_ignored` names those a file in no library is checked without: options that could weaken checking, such as `warn.sorry` and `debug.*`, which no check applies, and options only some of the project's libraries set. When libraries set different ones, `library_lean_options` gives each library's, which its own files are checked with. If LeanWarp no longer has the workspace, it fails with `workspace_gone`: run `disconnect`. |
| `workspaces` | List your account's workspaces. `this_project` marks this project's workspace. `project` names the Lake package each one's environment was built from, where it has a base. |
| `export --output FILE [--workspace ID]` | Save every stored operation and result to a new file, as JSON Lines, newest first. MCP's `history` reads the same, a page at a time; the CLI has no `history` command. |
| `cancel` | Cancel the latest operation. While this project's base build runs, cancel that instead, also from a second terminal while `connect` waits for it: it answers `status` `cancel_requested`, and the build may show `building` until its cleanup is done. A build that had already failed and is still cleaning up is not cancelled: `status` is `already_failed`, and `environment.error` says why. `connect` then fails with `build_cancelled`, and does not build it again, even with `--retry`. Only the build this folder's `connect` started is cancelled, and only while it still runs; when that is not known, nothing is cancelled and the error names the account's running builds, which the dashboard can cancel. While a request to start work may not have reached LeanWarp (`status` shows `recovery_required`), nothing is cancelled: run `recover`, then `cancel`. |
| `stop [--generation N \| --delete]` | End billing for the selected worker generation and request cleanup. Files are kept. `--delete` also cancels any running operation, then deletes the workspace `connect --ephemeral` created, and no other, and disconnects. It never deletes while a lost request cannot be resent: the request stays available for `recover`, and the response reports the last confirmed state and any errors. Without `--delete`, a workspace LeanWarp no longer has fails with `workspace_gone`: nothing runs there, so run `disconnect`. |
| `feedback --kind KIND --summary TEXT [--details TEXT] [--severity S] [--operation ID]` | Report a confirmed problem with LeanWarp itself to its team. The report names the latest operation. Kinds: `bug`, `missing_feature`, `confusing_result`, `docs`, `performance`, `other`; severity `blocking`, `worked_around` or `minor` (the default). Free, and starts no worker. |
| `recover` | Resend a request whose response was lost. |
| `reconcile` | After another client changed the workspace, adopt its revision. Reports what the next sync uploads or deletes, and the new files only the workspace has (`remote_only`), which stay. |
| `prune [--confirm TOKEN]` | List the files only the workspace has. With the token from that list, delete them. This cannot be undone: ask the user first. |
| `disconnect` | Forget a stopped workspace, so the project can connect to another environment. A workspace LeanWarp no longer has is forgotten too, with any request saved for it, and `workspace_gone: true`; nothing is sent to LeanWarp but a read. |
| `delete --confirm ID` | Delete the named workspace with its files and results. Your credit is kept. Its charge record goes too: `budget --workspace ID` then answers `not_found`, so read it first. This cannot be undone. |
| `delete-environment ID [--confirm-workspaces N]` | Show what deleting an environment (its built libraries and base, from `environments`) takes with it, deleting nothing: `affected_workspaces`, the workspaces that use it. With `--confirm-workspaces N`, delete it and them, with their files and results, only while they are still the N it showed; otherwise `preview_changed` gives the count now. This cannot be undone; a later `connect` builds a new one, charged from prepaid credit. Not in MCP. |
| `budget [--workspace ID]` | Show what new work can spend now: under the account's shared limit, this project's workspace limit (or the named workspace's) and prepaid credit, with who can change each. Works outside a project and while a build runs. See [Spending limits](#spending-limits). |
| `budget set USD [--workspace ID]`, `budget clear [--workspace ID]` | Set, change or remove a task limit on the workspace: its total, what it has charged included. Only a limit an agent set can be changed; one the account owner set is refused with `limit_protected`. |
| `environments`, `versions`, `resources`, `account` | List your account's environments, the supported Lean toolchains, the published worker's resources and pricing, or your credit. |
| `skill [--reference]` | Print the agent instructions or this reference. No key needed. |
| `mcp` | Run the MCP server for this project over stdio. |

Operations are the commands that run Lean: `check`, `inspect`, `try-tactics`,
`verify`, `holes`, `suggest`, `sorry2lemma`, `have2lemma`, `simplify-proofs`,
`repair-proofs`, `declarations`, `proof-states`, `check-files`, `verify-batch` and
`analyze`. Each first uploads changed files and removes deleted ones. All but
`analyze`, whose own options are [below](#analyze), accept:

- `--wait SECONDS`: how long to wait for changed dependencies, a busy workspace and the result.
  The default 30 seconds excludes time spent waiting for a previous worker to stop.
  With an explicit wait, that time counts against the wait for the result.
  Zero skips polling. Even then, submission can retry while a worker stops.
  If the wait expires before submission, retry the command later. If it expires
  after submission, collect the operation with `wait`.
  Blocking submissions wait for the workspace up to the execution limit they
  request, or 600 seconds when they request none. A sync alone uses 600 seconds.
- `--block`: wait until the operation finishes instead, for CI.
- `--execution-timeout SECONDS`: the operation's time limit on the server.
  Before a file is checked, the
  worker first builds the project's own files it imports, reusing the
  environment's build. That counts against this limit, and the result's
  `timing.local_imports_ms` says how long it took: on a large project the first
  check after `connect` can spend most of its time there. A result that is
  `not_checked` with `failure.kind` `time_limit` keeps what it built. When
  `failure.message` says the worker keeps the imports it built or prepared, run the
  same command again soon: once all of them are built, it goes straight to the check.
  Otherwise raise the limit or check less at once. An operation that
  fails with `operation_timeout` may lose its worker: the next one then starts a new
  worker and builds the imports again.

### Time limits

Four limits bound how long something takes. Each is a ceiling: a check that
passes in 20 seconds takes 20 whatever its limit.

| Limit | Set by | Value |
| --- | --- | --- |
| Lean's work on each file or proof: loading its imports and checking it. LeanWarp's re-check is not counted, except for a proof with a `target` (its whole check) and the export of a file or proof using `native_decide` | `--file-timeout` (`check`, `check-files`), `--proof-timeout` (`verify-batch`) | 1 to 300 seconds; 60 by default |
| `verify`'s Lean work, LeanWarp's re-check included | `--execution-timeout` | 300 seconds, or under an `--execution-timeout` over 331 that limit less 31 |
| The operation, on the worker: building the project's imports, Lean's work and LeanWarp's re-check, but not starting a worker | `--execution-timeout` | 1 to 1,800 seconds. Without it, a strict `check`, `check-files` or `verify-batch` (and so a strict `check --all`) asks for 1,800 itself, so that the re-check of a large file can finish, and `check --draft` asks for 600, so that a first draft on a new worker can build the file's imports. Otherwise each command's default: 600 for `suggest`, `simplify-proofs`, `repair-proofs`, and `check-files` and `verify-batch` with `--draft`; 330 for `verify`; for `try-tactics` the limit below; 120 for the rest |
| The client's wait | `--wait`, `--block`, `wait --block` | `--wait`: 0 to 40 seconds (default 30). `--block`: until the operation finishes, at most the limit it asked for plus five minutes to start a worker; without `--execution-timeout`, that limit is taken as 1,800 for a strict check and 600 for anything else. `wait --block`, for the latest operation: the same, taking the limit as 1,800 unless given `--execution-timeout` |

`verify --fresh` runs on a temporary worker. Otherwise, operations share the
workspace's worker, which keeps imports loaded between calls. Keep it warm
between adjacent edits. Stopping after each draft makes the next operation
start a worker and load imports again. Run `leanwarp stop` when you are done, or
before a long break, to avoid idle charges.

### Editing

`check` is strict by default: `sorry` is an error, and the result is what a
final build would say. `check --draft` is faster while you edit. The worker
keeps the file open, and after an edit Lean keeps its work on everything above the
edit and redoes the rest. In a draft check, `sorry` is only a warning. So finish with a
full `check`, and with `verify` when you have the statement to prove. A strict check of a
file with `native_decide` closes the open file, so the draft check after it starts over.

`check --draft --through edit` answers sooner still, because Lean stops after the command
(a theorem, a `def`, an `open`) you changed since it last read the file that far. After
several edits, that is the lowest one in the file, and those above it are checked too. If
nothing changed, it stops where it did before. With a line number instead of `edit`, Lean
stops after the command that line is in, or the last one if there are several.

- `status` is `partial`: never a pass, and nothing to retry.
- `diagnostics` are Lean's messages for every command from the top of the file to there,
  those it did not have to run again included. Exit `1`: one of them is an error. Exit `4`:
  none is.
- `coverage.through_line` is the last line covered. Nothing from
  `coverage.not_checked_from_line` on was checked, so a later proof that uses what you
  changed may be broken: `check --draft` finds out, and goes on from there.
- `coverage` also has `commands`, how many were covered; `reused_commands`, how many of
  those Lean did not have to run again; `elaborated`, the lines it did run (null if none);
  and `edited`, the lines of the command you changed.

The whole file is checked, and the result is an ordinary draft check's with
`coverage.complete` `true`, when the command to stop at is the file's last, when the file
has CRLF line ends, or, with `edit`, when the worker has no earlier check to go on from,
as after an edit to a file it imports.
When this revision already had a whole
draft check, the result is that one's, without `coverage`.

`check` gives Lean 60 seconds of its own work on the file, as `check-files`
does by default. A file that needs longer is `timeout`; give it more with
`--file-timeout SECONDS` (up to 300). If it is `timeout` there too, the proof
most likely never ends: change it.

`try_tactics` runs the supplied tactics in one race from the same captured
goal. The file stays unchanged. Write a tactic of several lines, for
`try-tactics` and `suggest`, as if its first line began at column 1: LeanWarp
adds the hole's indentation to every later line. Give each later line only its
indentation relative to the first, not the indentation it has in the file, or
Lean reads it as part of the line before.
`--tactic-timeout` (`timeout_ms` in MCP, Python and the HTTP API) bounds each tactic:
30,000 ms by default, and at most 60,000.
The default tactic-trial limit is 30 seconds plus the sum of those
tactic budgets and 1 second, rounded up to seconds and bounded to 120–600 seconds.
Eight 30-second tactics get 271 seconds. An explicit limit shorter than the sum
scales the per-tactic budgets down to fit the remaining time.
Results preserve the order of the supplied tactics. To see the path that
actually ran, read each result's `execution` fields.

With `--goals` (`goals`), LeanWarp checks the file down to the hole's declaration and no
further, then checks that declaration with each tactic in the hole's place. Each result
has a `state` instead of an `outcome`:

- `closed`: the tactic closes this hole. Write its `replacement` in the hole's place (at a
  term, that is the tactic in `by`) and check the file. This is not a verdict, and says
  nothing of other `sorry`s. If the declaration has other goals open, `goals` lists them,
  `goals_beside` counts them, and Lean's `unsolved goals` error for them is in
  `diagnostics`: they are other holes', not this one's.
- `open`: the tactic ran, and `goals` lists what is left, to go on from. The last
  `goals_beside` of them are not this hole's, but others of the declaration. With a
  `reason`, nothing of this hole's goal is left, but the rest of the declaration decides
  whether that holds: write the tactic in (at a term, in `by`) and check the file. Goals
  beside are only those of the hole's own tactic block: at a `?_` in a term, as in
  `refine ⟨?_, ?_⟩`, the tactic runs in a `by` of its own, so only this hole's are listed.
- `failed`: the declaration has an error with the tactic (`diagnostics`), or the tactic
  uses `sorry`. A block of its own that leaves its goal open is such an error: write `?_`
  there, as in `induction n with | zero => ?_ | succ n ih => ?_`, to have the goal listed.
  An error elsewhere in the declaration fails every tactic; `file_errors` shows it.
- `timed_out`: out of its own time, which says nothing about the tactic.
- `unavailable`: no answer; act on `reason`. Never read it as no goals left.

`hole` has the goals before any tactic. So right after an edit this is the quickest way to
see a hole's goals, with `--tactic skip` if you have nothing to try: `holes`, `inspect` and
`try-tactics` without `--goals` wait for the whole file. If no tactic could be tried, the result has
`unavailable` with the reason instead of `results`, and exits `4`. A position in no hole
fails with `cursor_outside_proof`, as without `--goals`. In a file with CRLF line
ends none can: convert it to LF, or leave `--goals` out. A tactic that does not
stop when its time is out costs the worker its hold on the file:
`live_document_lost` is `true`, and the next command on the file starts it over.

`suggest` looks for a tactic that closes the goal and passes a recheck. Trying them
does not wait for the rest of the file; the recheck reads all of it. Without
`--tactic`, it tries the default tactics the file's imports provide (`rfl`,
`norm_num`, `simp`, `omega`, `linarith`, `positivity`, `ring`, `simpa`, `decide`,
`trivial`, `constructor`, `assumption`, `exact True.intro`, `nlinarith`, `aesop`,
`grind`). It never searches the library unless asked: `--tactic 'exact?'` (or
`apply?`, `rw?`), which also finds lemmas of the same file. Use `--tactic` to
search your own alternatives. Without `--tactic-timeout`, each tactic gets
5 seconds; one that searches the library gets 30.
`not_closed` lists in `timed_out_tactics` those that ran out of time. They may
still close the goal: try them again with `--tactic`, and a longer
`--tactic-timeout`, at most 60,000 (`tactics` and `timeout_ms` in MCP, Python and
the HTTP API). `not_checked` means that no tactic could be tried, and `failure` says why.

A tactic that closes the goal is accepted only if it changes nothing else:

- Every other hole and every declaration stays as it was.
- The edit stays inside its own declaration, so a "tactic" cannot append a
  command.

Then a fresh recheck sets `verification`:

- `strict`: the whole file passes the strict check.
- `declaration`: other declarations still have holes, but this one is complete.
  By Lean's `#print axioms`, it depends only on `propext`, `Classical.choice`
  and `Quot.sound`. A proof through an unproved lemma or `native_decide` fails
  here. This is an editing aid: the audit runs in the same process as your
  source, so it is not a verdict. Only `strict` comes from the independent
  checker. For a verdict, run `check` or `verify_target` on the finished file.

A hole in a declaration that still has other holes or open goals is not closed,
with the reason `declaration_has_other_holes`: the declaration is not complete
with that tactic either. Solve the remaining holes together or manually separate
them into lemmas before retrying; `try-tactics --goals` says whether a tactic
closes one of them. Both tiers use
the kernel's axiom audit, so a tactic that reaches `sorry` by any route,
including a macro, is refused.

When a search tactic such as `exact?` closes the goal, the patch holds the term
it found (`exact Nat.add_comm a b`), and `found_by` names the search. This way,
compiling the file doesn't repeat the search. If the found term does not pass,
LeanWarp checks the search tactic itself instead.

Preparing imports, the portfolio and its rechecks share the operation's time limit.

`apply` writes a result only onto the exact bytes it was computed from. Run it
straight after `suggest` or a file rewrite (`sorry2lemma`, `have2lemma`,
`simplify-proofs`, `repair-proofs`). To write the edit for the first time,
the result must:

- be this project's latest operation, and successful;
- have completed at the revision the project last uploaded;
- be for a file unchanged since then.

Each result names the SHA-256 of the source it read and of the source it
produces. `apply` also uploads other changed files, as `sync` would. It prints
`status: applied` with the new `revision`. If the file was written and the
upload response was lost, run `apply` again. It confirms the edit if the upload
landed, or finishes uploading it.

If `apply` reports a `revision_conflict`, your local files are preserved.
Check the file first. A conflict on an earlier pending upload can stop `apply`
before it writes the edit. Run `reconcile`, review what the next `sync` would
upload or delete, then run `sync` once you agree with those changes.

`apply` refuses a read-only or hard-linked file. It also refuses a result for a
file the operation was not asked about. The project records the files it
submitted in `.leanwarp/operation.json`; without that record, run the operation
again. Check the file afterwards.

`apply` keeps a copy of each file it replaces in `.leanwarp/apply-backups` (the
printed `backup_directory`). The copy includes anything an editor wrote to the
old file. Each copy has a `RECOVERY.txt` naming its source. Copies are never
deleted automatically.

If an editor saves the file while `apply` runs, or `apply` is interrupted,
it leaves `.leanwarp/apply-recovery.txt` and refuses further applies and
uploads. Stop and ask the user to:

- close their editors;
- keep the version they want, saving it as a new file if the original is
  hard-linked;
- delete the marker.

Run the operation again if the source changed. `status` and `recover` report
this. They never choose between the two versions for you.

`sorry2lemma` moves the proof of each `theorem` or `lemma` that still has a
`sorry` into a generated lemma inserted before it. It rewrites the original to
call that lemma. The rest of the file must compile. The lemmas keep their
`sorry`, so prove each one next. Section variables are preserved in the
generated lemma application. A failed transformation leaves the source
unchanged.

`have2lemma`, `simplify-proofs` and `repair-proofs` rewrite proofs. The engine
keeps each edit only after a fresh check of the whole patched file. LeanWarp then
returns the rewritten file only if it has no errors, keeps every statement,
adds nothing but the lemmas `have2lemma` reports, changes no text between
declarations, and leaves every unchanged declaration referring to exactly what
it did. Each theorem `simplify-proofs` or `repair-proofs` edits must end
complete, using no axiom but Lean's standard ones, as for `suggest`: a theorem
that keeps another `sorry` is refused with `declaration_has_other_holes`.
Solve the remaining holes together or manually separate them into lemmas.
`have2lemma` moves proof text, so a new lemma may keep a `sorry` the theorem had.
An edit of `simplify-proofs` or `repair-proofs` that fails one of these checks is
left out, so its theorem stays as it was: its target is `rejected` with the
`reason` and, if one decided it, the declaration (`blocked_by`). The file with the
other edits passes every check again before it is returned. Otherwise `status` is
`rejected` and `reason` says which check failed; every target that had an edit is
`rejected` too. `have2lemma` moves each named `have` that states its type. The new lemma takes
the locals it needs and keeps the theorem's scope (its namespace, `… in` prefixes
and section variables). A `have` inside another, or one whose proof uses its own
theorem, is not moved.
A file that already fails outside the targets fails every attempt, as a tactic
that closes its target is still checked with the whole file: `simplify-proofs` and
`repair-proofs` then answer `rejected` with `file_has_errors` and the file's first
errors in `diagnostics`.
Fix those first. A failed attempt gives its first error in `diagnostic`, placed in
the file with that attempt's text in place.
`simplify-proofs` keeps a shorter proof only if it saves at least
`--min-saving` bytes. A target whose every attempt failed has `status` `failed`,
with each attempt's `diagnostic`: none of the tactics tried proves it, so its
proof stays. For a completed search with `unchanged`, the CLI reports “no
shorter proof found” on stderr when it prints the operation itself. MCP
includes the explanation in compact summaries. If the search ran out of
time or skipped targets, the message says so instead. The `failed` count
also takes in targets whose edit the recheck left out, which are `rejected`: read
each target's `status`. `repair-proofs` keeps the first tactic the whole file accepts for
each `sorry`, where Lean expects a term as well as in a `by` block. It leaves `?_`
placeholders alone.

An attempt's time limit covers only the theorem it changes: slow proofs
elsewhere, imports and waiting do not use it up. The limit is `--tactic-timeout`,
or without it the tactic's own budget (from 50 ms for `rfl` to 2 seconds for
`aesop`, `grind` and `nlinarith`), plus time for the rest of that theorem. Each
target lists its `attempts` with the limit each one had (`timeout_ms`) and how long
it took (`elapsed_ms`). An attempt usually checks the whole file, so on a file that
is slow to check it is slow too. There LeanWarp first tries the tactics in their
theorem alone, and an attempt that this settles took only the tactic's own time
and has no `timed_out`; the finished file is still checked whole. An attempt that
ran out of time says what ran out in `timed_out`:

- `declaration`: that limit. Raise `--tactic-timeout`.
- `file`: the limit for checking one whole file. Split the file.
- `operation`: the operation's time. Raise `--execution-timeout`.

The operation's time covers the attempts and LeanWarp's checks of the finished
file, for `sorry2lemma` and `have2lemma` too. `operation_timed_out` is true when
any of it ran out. Raise `--execution-timeout`, or try fewer at a time with `--max`.
`simplify-proofs` and `repair-proofs` keep about the last quarter of the time left
when their search starts for those checks (`have2lemma` keeps half), and the search
stops early enough to check the whole file again. So `operation_timed_out` can come
well before all of `--execution-timeout` is used: an operation given 600 seconds can stop
after about 340.

- Out during the attempts: targets not reached are `skipped`, and the edits found
  by then are returned only if a check of the whole file passes. (`sorry2lemma`
  returns them, each checked with the whole file. `final_check` and
  `strict_final_check`, if you asked for it, say how the last checks ended. If
  any target was extracted but one of them did not end `ok`, `error` or `rejected`,
  `status` is `partial`, not `extracted`.)
  A lemma that time stopped has `timed_out` on its target.
- Out during LeanWarp's audit of the finished file: `status` is `rejected` with
  reason `recheck_incomplete`. The targets say what was tried, and no file is returned.
- Out before any target was tried: `status` is `failed` with no targets, or with
  every target `skipped`. That is no verdict (`decided` false, exit `4`): it does
  not say there are none, and `hint` says to give it more time
  (`--execution-timeout`).

For `sorry2lemma`, `have2lemma` and `simplify_proofs`, one check of the whole file
can also take longer than the limit for that. No targets are found then: `status` is
`failed` with `timed_out: "file"`, no verdict either (exit `4`). Split the file.

A result of any of the four too large to return leaves out skipped entries of
`targets` first. `targets_omitted` counts those; `skipped` still counts all.

Tactics may not use `sorry` or
`admit`. Without `--tactic`, both try, cheapest first, those of `rfl`,
`norm_num`, `simp`, `omega`, `linarith`, `positivity`, `ring`, `simpa`,
`decide`, `trivial`, `constructor`, `assumption`, `exact True.intro`,
`nlinarith`, `aesop` and `grind` that the file's imports provide.

`check-files` runs each file as `check` would, on the workspace's warm (already
running) workers, within the operation's time limit. A file the limit does not
reach is `not_checked`, and the batch does not pass. Each file is promised its
`--file-timeout`, or 60 seconds without one, of Lean's own work: loading any
imports not already loaded, and checking the file, with Lean's kernel. Waiting for
a worker and LeanWarp's independent re-check of a strict file (its export of what
Lean accepted, then the checker) count only against the operation's time limit; in
a file using `native_decide`, which Lean checks in a process of its own, the
export counts against `--file-timeout` too. A file the time limit stops during its
re-check is `not_checked` with `failure.kind` `time_limit`. Each entry's `timing`
says how long each part took. A timeout over 300 seconds, or over
`--execution-timeout` less 31 seconds (about half of a limit under a minute), is
refused. A file that had its whole time and did not finish is `timeout`; one that
started with less and did not finish is `not_checked`, which a file on the default
60 seconds can be under a shorter `--execution-timeout`. A batch still running
when its operation's time limit expires keeps the files that finished; the rest
are `not_checked`. Each file the time limit cut off or never reached has
`failure.kind` `time_limit` and `retryable: true`, and `execution.stopped_by` is
`time_limit`: check those files again, on their own or with a longer
`--execution-timeout`.

Each file is checked with the Lean options of the library or executable that holds
it, as `lake build` does. Files whose options differ go in separate operations, one
after another, and still give one result: `operations` names each one. The first
file after a change of options loads its imports again. When the wait ends during
one, `operation_id` names it and `not_sent` lists the files held back: run
`leanwarp wait`, then `check-files` with those, or use `--block` to wait for all.
A file that no library holds, that several hold with different options, or whose
library the lakefile does not name plainly gets only the options they all share.
A boolean `doc.verso` enables or disables Lean's documentation checks.
Write `leanOptions = { doc.verso = true }` in TOML. Quoting `"doc.verso"`
makes it one name, `«doc.verso»`, which Lean does not recognize.
`lean_options_ignored`, on a batch's file row or on
another operation's result, names the options the lakefile sets that the file was
checked without. Its result can then differ from `lake build` in either direction,
as for a test that expects a specific message. When the SDK cannot
read the lakefile's options at all, it lists `leanOptions` there, and every check's
result says so in `lean_options_note`, naming the lakefile and how to write them; the
CLI repeats it on stderr.

`verify-batch` checks inline proofs the same way, without uploading them as
files. Each `custom_id` must be unique and 1 to 128 characters long. The request
holds at most 256 KiB of UTF-8. A proof can import what the environment
provides, such as Mathlib, but not the project's own modules. Such a proof is
refused without running: `rejected`, with `failure.kind` `policy` and
`error.code` `unsupported_import`. Use
`check-files` for proofs that need the project's modules.
Proofs with the same imports share a Lean worker and run faster.

Without a target, a strict proof's `ok` means it compiles, its declarations pass
Lean's kernel and it uses no extra axiom; a draft's (`--draft`) means only that Lean
found no errors, and it may use `sorry`. Neither means it proves what you meant
(`theorem x : True := trivial` is `ok`). A `target` fixes the statement: the
proof is checked as `verify` checks a file, against `statement` in `context`,
for the theorem `declaration`, and an accepted entry carries a `receipt`. A
true theorem of another statement is `rejected` with `failure.kind`
`target_mismatch`. A target needs a strict batch, and its context may import
only the environment's packages.

## Run a Lean program

Check a file containing `#eval main` or any other `#eval` with `leanwarp check FILE`.
Lean runs it during the check. Output comes back as messages in `diagnostics`,
within the per-file message limits. For example, this prints `hello from main`
and evaluates the expression to `42`.

```lean
def main : IO Unit := IO.println "hello from main"
#eval main
#eval 6 * 7
```

The program can read its uploaded source with `IO.FS.readFile`, write a file
on the worker with `IO.FS.writeFile` and read it back during the check. Use
`IO.println` for output you want back. LeanWarp does not offer `lake exe` or Lake
`script` commands. For a program over many built modules, use `analyze`.

## Analyze

`analyze` answers questions about many declarations at once: which lemmas of
`Mathlib.Order` have no docstring, what each proof of the project uses. A Lean
program looks at one compiled module at a time and returns records; LeanWarp
collects them in a file on your machine. It is data your program computes, never a
verdict on a proof.

```sh
leanwarp analyze exports 'Mathlib.Order.*'          # LeanWarp's own analyzer
leanwarp analyze Analysis/Deps.lean 'MyProject.*'   # yours
```

`exports` returns each declaration a module offers: `name`, `kind` (`theorem`,
`definition`, `structure`, `class`, `instance`, …), `signature`, `line`, `end_line`
and `doc` if it has one. Private declarations, which no other module can use, and
auxiliary and compiler-generated ones are left out. To include private ones, save
`leanwarp analyze exports --source` as a file of one of the project's libraries,
replace `name.isInternalDetail || isPrivateName name` in it with
`(privateToUserName name).isInternalDetail`, and analyze with that file.

An analyzer of your own is a `.lean` file of one of the project's libraries with
exactly one public definition named `analyze`, in any namespace. If the selection
includes it, its own declarations appear in the records. Delete it when you are
done: the records stay.

- It is called once for each module selected, with that module's name. It can also
  be in `IO` or `CoreM`, and return an array of any type with a `ToJson`.
- `getEnv` has everything the analyzer imports, every module selected that builds and
  those named with `--import`. A module is named exactly, or with all those below a name
  (`Mathlib.Order.*`); there can be 64 of each.
- Each module has `--timeout` seconds (60 by default, at most 300). One that throws,
  runs out of time or memory, returns too much, ends Lean or does not build fails
  alone: it returns no records, and the others go on.
- Its modules are built with the Lean options every library of your lakefile shares;
  `lean_options_ignored` names the others. The project's base already has its modules
  built with their own.
- What the program prints is in `log`, its last 16 KiB, never among the records. It
  must not rely on what an earlier call left behind.
- Where other results have `timing`, an analysis has `metrics`: `local_imports_ms`
  (building the project's modules before any is loaded, `local_imports_rebuilt` of
  them by Lean), `load_ms` (loading modules), `analyze_ms` (your program),
  `record_bytes`, `process_starts`, and the most at once of `processes` and
  `peak_private_bytes`.
- Modules that cannot be imported together, such as two with a `main`, refuse the
  whole analysis. The message names them: select only one.

For a project's dependency graph, line ranges or unused declarations, write an
analyzer. This one gives a record for each declaration a module's source
writes, private ones included, also in a file that uses Lean's `module` keyword:
`name`, as `uses` gives it; `readable`, the name as the source writes it, which
differs for a private declaration; `kind`; `line` and `end_line`; and `uses`, the
declarations its statement and its proof or value use. What Lean generates beside
a declaration, such as a `match` or a termination proof, has no record of its own:
`uses` looks through it. An inductive type uses its constructors, and each
constructor uses its type.

```lean
import Lean
open Lean Meta

namespace Deps

structure Decl where
  name : Name
  readable : Name
  kind : String
  line : Nat
  end_line : Nat
  uses : Array Name
  deriving ToJson

/-- Where the source writes `name`; none for what Lean generates, such as a `match`. -/
def written (name : Name) : MetaM (Option DeclarationRanges) :=
  if (privateToUserName name).isInternalDetail then pure none
  else findDeclarationRangesCore? name

/-- The constants `info` names; an inductive type also names its constructors. -/
def names (info : ConstantInfo) : Array Name :=
  let body := (info.value? (allowOpaque := true)).map (·.getUsedConstants)
  let used := info.type.getUsedConstants ++ body.getD #[]
  if let .inductInfo value := info then used ++ value.ctors else used

/-- The written declarations `info` uses, looking through what Lean generated. -/
def uses (env : Environment) (info : ConstantInfo) : MetaM (Array Name) := do
  let mut found := #[]
  let mut seen : NameSet := ({} : NameSet).insert info.name
  let mut todo := names info
  repeat
    let some name := todo.back? | break
    todo := todo.pop
    if seen.contains name then continue
    seen := seen.insert name
    if (← written name).isSome then found := found.push name
    else if let some generated := env.find? name then todo := todo ++ names generated
  return found

def kind (env : Environment) : ConstantInfo → String
  | .thmInfo _ => "theorem"
  | .ctorInfo _ => "constructor"
  | .inductInfo value =>
    if isClass env value.name then "class"
    else if isStructure env value.name then "structure" else "inductive"
  | .defnInfo value =>
    if isInstanceCore env value.name then "instance"
    else if env.isProjectionFn value.name then "field" else "definition"
  | .axiomInfo _ => "axiom"
  | _ => "opaque"

/-- Each declaration a module's source writes, private ones included. -/
def analyze (module : Name) : MetaM (Array Decl) := do
  let env ← getEnv
  let some index := env.getModuleIdx? module | throwError "{module} is not imported"
  let mut decls := #[]
  for name in env.header.moduleData[index.toNat]!.constNames do
    let some place ← written name | continue
    let some info := env.find? name | continue
    decls := decls.push {
      name, readable := privateToUserName name, kind := kind env info
      line := place.range.pos.line, end_line := place.range.endPos.line
      uses := ← uses env info }
  return decls

end Deps
```

```sh
leanwarp analyze Analysis/Deps.lean 'MyProject.*' --output deps
```

What nothing reaches from the roots you give, in Python:

```python
import json

roots = {"MyProject.main"}  # names as the source writes them
records = [json.loads(line)["record"] for line in open("deps/records.jsonl")]
by_name = {record["name"]: record for record in records}
assert roots <= {r["readable"] for r in records}, "a root has no record"
reached, todo = set(), [r["name"] for r in records if r["readable"] in roots]
while todo:
    name = todo.pop()
    if name in by_name and name not in reached:
        reached.add(name)
        todo += by_name[name]["uses"]
for record in records:
    if record["name"] not in reached:
        print(record["readable"], record["kind"], record["line"])
```

A proof uses what Lean recorded in it, such as the lemmas a `simp` call used. An
attribute is not a use, so an instance or a `@[simp]` lemma nothing used is
listed.

The data is in a folder of `.leanwarp/analyses` for each analyzer and modules asked for, or in `--output`, which holds no other:

| File | What it holds |
| --- | --- |
| `records.jsonl` | One `{"module": …, "record": …}` a line |
| `analysis.json` | Which analysis it is (`request`, `identity`), and in `modules` a row for each module here: `status`, `ms`, `records`, the `message` of one that failed, and where its records are (`offset` and `bytes` in `records.jsonl`). LeanWarp rewrites it as it goes |

From the CLI, read `records.jsonl` itself (with `jq`, for example); in Python, use
`run.records()`. MCP's `analysis_records` pages the same file for clients that
cannot read it.

The command prints `status`, `path`, `records` (how many), and `modules`: `total`,
`finished`, `saved` (here), `failed`. `failed` lists those that failed, each with
its `status`: `error` (the program threw), `timeout`, `crashed`, `memory_limit`,
`output_too_large` or `build_failed`.

| `status` | Exit | Meaning |
| --- | --- | --- |
| `complete` | `0`, or `1` if a module failed | Every module has ended and is here |
| `running` | `3` | It goes on: run the same command |
| `interrupted` | `4` | It ended early, and `message` says why. Run the same command: it goes on from what is saved |
| `failed` | `1` | It cannot run as asked. `error.kind` is `analyzer_invalid`, `unknown_module`, `import_conflict`, `view_too_large` or `build_failed`, `analyze_unsupported` when the project's Lean version cannot run `analyze`, or `analysis_changed` when its sources keep changing while it runs, and `error.message` says what to change |

Records are saved as they arrive, so a module that is here is never computed again,
whatever ended the command. Work the worker had finished but not yet returned is
kept on it for the next command; if the worker itself is lost, `modules.lost` counts
what must be computed again. `--retry-failed` first runs the modules that failed
again, each once however many commands that takes, with `--timeout 300` for
example; one with another `--timeout` starts again over those that still fail.
After an edit of the analyzer, or of a source of the project it reads, it starts
again from the beginning, in the same folder; what it had is kept in a folder below,
named after its old `identity`. Try a program on one module first, then on all. `identity` says what was asked of which sources; it does not cover a
file your program opens itself.

Only one operation runs at a time. A check waits for the analysis within its wait budget.

## The base

The first `connect` of a Lake project uploads its `.lean` files once and builds them:
the project's base, which never changes. `environment.project` in the answer counts
the project's modules (`modules`) and those built and kept in the base (`built`).
If the base leaves modules out, `connect` still succeeds and explains why on stderr.

- `excluded` modules compiled with dependencies the base could not track, such
  as a directory listing or a plugin built by the project. This includes modules
  that import them. Each workspace rebuilds them as needed.
- `failed` names the first 20 modules that did not compile. Run `check-files`
  on them to see the errors.

The separate `readers` count includes all modules that looked at other project
files during the build, including those the base kept. For example, Mathlib's
header linter reads the project's root file. The base tracks those reads, so
you can keep the linter on. Editing the root invalidates those modules and
their importers. An unrelated proof edit can reuse them.

The workspace holds only what differs from the base. A sync sends edited and
added files, and the paths that are gone or are as the base has them again, so
another Git branch is only its differences. Results name the base in `base_sha256`.

The workspace can reuse a module the base kept while its source, its direct
and indirect imports, and the project files they all read match the base.
Creating a file that was missing when a module looked for it also counts as
a change. Before checking a file, the workspace builds only the imports it
needs and cannot reuse. `timing.local_imports_rebuilt` counts those builds.
The end of this section says which imports a strict check builds again after an
edit.

On a branch that changes a file many modules import or read, those rebuilds
can add up. If you will check the branch many times, such as with
`check --all`, a separate base for the branch (`connect --base NAME`, below)
can build and keep those modules once for reuse across later edits.

A base has a name in the project (the `name` in `lake-manifest.json`); without
`--base`, a lasting connect tries `default` first. If its inputs differ, connect
also tries to reuse the automatic base prepared for this configuration by another
checkout. An explicit `--base` selects only that name.

| Connect | MCP | What it may do |
| --- | --- | --- |
| `connect` | `connect()` | Use the base, or build the first one |
| `connect --new-base` | `connect(new_base=True)` | Build a new base from the files as they are, for every folder that uses it. Open workspaces keep theirs |
| `connect --base NAME` | `connect(base="NAME")` | Use the separate base of that name, or build it from the files as they are if there is none, such as for a pull request's code. Never changes `default` |
| `connect --no-build` | `connect(build=False)` | Use the base there is |
| `connect --ephemeral` | none | Use the base there is; build only with `--base NAME` |
| `connect --workspace ID` | `connect(workspace_id="ID")` | Use the base there is |

After a change to the toolchain, lakefile, manifest or path dependencies, the next
sync or proof command reuses a matching base for free when one exists.
Otherwise a lasting connection made with builds enabled prepares a separate
base by default. Prepaid credit and any shared limit apply. If either cannot
cover the start, check `leanwarp budget` before retrying. The command announces
when a rebuild starts. It reports the workspace replacement, whether the old
workspace was deleted, and, as `connect` does, the project's modules the new base
left out, on stderr (in `notices` for MCP). Other folders keep their bases.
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

Automatic preparation counts toward `--wait`. A timeout leaves a build in
progress running. On `connect_timeout` (exit 3), repeat the command to rejoin the build. You can also run `leanwarp sync`
until it finishes, then retry the proof command.

Ask the user before any explicit `connect --base NAME` or `--new-base`.
A base's files are part of its environment, so a separate base whose files differ
from the other's is a new environment, which is built and charged, even when
nothing else changed. Two names whose files and configuration are identical share
one build, built and charged once, and each connect still gets its own workspace.
For ordinary edits, keep the base you have: `connect
--no-build` uses it, and each sync sends only what differs from it.
Bases are the account's, found by the project's package name, so a base may be
another project's of the same name. One with the same Lake configuration joins
it without a `base.changed`: then `connect` adds a `note` naming the base's files
this folder lacks, which count as deleted here. For a manual switch without changed inputs, run `stop` and `disconnect` if connected, then
either `connect --base NAME`, a separate base that leaves the other as it is, or
`connect --new-base`, with `--base NAME` for a base other than `default`, which
replaces that base for every folder that uses it. Pass the user's `--max-spend`
either way: the new workspace counts from zero, so its limit covers only its own
spending. A refusal names the base this folder last connected with when that is another. On any rebuild, repeat every
`--library PACKAGE/TARGET` from the original connect (MCP: pass the same `libraries` list). An `--ephemeral` workspace is never
moved to another base: while it is connected, end it with `stop --delete` (`stop`
and `disconnect` would leave it in place). An `--ephemeral` connect never builds
`default`, only a separate base: `connect --ephemeral --base NAME` with the user's
`--max-spend`, and `--new-base` to replace that one.

| Error | Meaning |
| --- | --- |
| `base.missing` | The base this connect names (`default`, or `--base NAME`) does not exist, and this connect may only use one (`--no-build`, or `--ephemeral` without `--base NAME`). Keep those flags; building a base is the user's choice (above). Without `--ephemeral`, `connect` naming the same base, without `--no-build` and with the user's `--max-spend`, builds it and leaves a lasting workspace, which `stop --delete` does not remove |
| `base.changed` | A dependency, the configuration or a file the build read differs from the base, which may be another project's of the same name; `changed` names it, and nothing was built. A separate base or a new one is the user's choice (above). A `lakefile.toml` that differs from the one this folder connected with only in comments or layout is not a change; any edit to a `lakefile.lean` is. `changed` naming only `LeanWarp` means that LeanWarp was updated, not the folder: the project needs rebuilding, with `--new-base` |
| `changes.too_large` | Too much differs from the base. A new base is the user's choice (above) |
| `base.too_large` | The project is over a base's limit. Leave files out in `.leanwarpignore`, or email contact@isagoge.in |

In a Lake project, a draft check (`check --draft`, `check-files --draft`), `inspect`,
`try-tactics`, `holes` and `proof-states` may
reuse an older build of an imported file that reads another file as text (such as
with `include_str`). A strict check, `verify` and every other operation never do.

After an edit, a strict check or `verify` builds again the imports you changed and, of
the files that import them, those that see a difference, as `lake build` does. In a
file that begins with `module`, a changed proof or private declaration shows only to
files that say `import all` or have no `module` line, unless the proof uses other axioms
than before, which newer Lean releases show to every importer. Any change to a file
without that line shows to all that import it. Adding, removing or renaming a file
builds again all that import it. Imports that differ from the base, or import a file you
edited, may also be built again if their code, or that of a project file or a package built
for you that they import, could read another file: `include_str`, `#eval`, file access,
or its own macros, elaborators or tactics. If the target of a `verify` could read one,
all that differ are.

Files that Lean reads while compiling, such as with `include_str`, are not
uploaded, so a check that needs one fails with a message saying so.
For a library with `needs` on such inputs in `lakefile.toml`, `connect` also
counts files that import its modules directly or indirectly. If Lake reports
a missing input while building imports, `missing_lake_input` names the file
and up to three missing input paths, with a count of any others. Build
locally or move the data into a Lean module.
`check --all` skips retries for this failure, including with `--every-file`.

## Environments

Your project defines its environment: its `lean-toolchain`, its lakefile, its
`lake-manifest.json` (with `.lake/package-overrides.json` if present) and the
source trees of its path dependencies. `connect` sends those, never your
build outputs. A path dependency sends its files except what its own top-level
`.gitignore` and `.leanwarpignore` leave out, build outputs, version control
and credential files (`files --dependencies` lists them). A package URL or
lakefile URL with a credential in it is refused before anything is sent.
LeanWarp builds the dependency closure once for your
account: it fetches pinned public Git dependencies itself, starts from its
ready-built Mathlib when the project pins that Mathlib commit, and for any other
commit of the official Mathlib repository from Mathlib's public cache (what the cache
lacks, and a fork of Mathlib, it compiles from source). `connect` waits until the
environment is ready. If your
project locks neither Mathlib nor any package Mathlib uses, such as Batteries, its
environment has no Mathlib and its workers start faster. The same inputs reuse the same environment, so a second
`connect` builds nothing. LeanWarp never runs Lake on your machine.

A private dependency on GitHub is built like any other once LeanWarp has access.
Connect it in the dashboard, under Private repositories, with a GitHub account
that administers the repository; until then `connect` stops with
`grant_required`, and once access is connected `connect --retry` builds again.
If access is paused later, your workspaces, files and results are kept.
Disconnecting the repository, removing LeanWarp's access to it on GitHub, or
suspending or uninstalling the LeanWarp GitHub App deletes the environments built
with that repository and the workspaces that use them. A private dependency hosted
anywhere other than GitHub returns `private_host_unsupported`.

For a local Git dependency (`./`, `../`, an absolute path or `file:///`), LeanWarp
sends Lake's checkout in `.lake/packages`. It must be at the commit pinned by
`lake-manifest.json`. Ask the maintainer to restore it if needed. Path
dependencies Lake copies (`copy = true`) work as they do locally. A lakefile that
reads files outside the project gets what this machine holds there: `connect`
answers each read the build asks for, so let it run until it returns. A file
committed in its git repository is answered as that commit holds it, and checks
keep reading that committed version: while its working copy differs, `sync`, each
proof command, `wait` and `status` name it on stderr, and `files` in its report
(each in `notices` for MCP and Python). To check with the edit, commit it and run
`connect --new-base`. Any other file is read from disk, and if it changes after the
build read it, `connect` stops and asks you to run it again or commit the file. Each
dependency's default libraries (what `lake build` of it builds) are in the
environment, and each library named with `connect --library package/Target`
(repeatable; MCP `connect(libraries=[...])`, Python `libraries=[...]`), such as
`mathlib/Archive`.
A library Lake does not find in that package is refused with `unknown_library`
before anything is built. A check that imports a module from a library the
environment does not build is refused with an error naming the module, its package
and the `--library` to add. Other libraries change the base: run `stop` and
`disconnect`, then `connect --library package/Target --new-base`, repeating the
original `--base` and every other `--library`, and passing `--max-spend` as
[The base](#the-base) says. Outside the project
it answers only inside path dependencies (never what their ignore files leave out)
and the directories `.leanwarpread` lists (one per line, relative to the project,
such as `../shared`); it refuses any other read with an error naming the file. Add
a directory there only if the project's build really needs it. Workers load the
project from `lean-toolchain`, the lakefile, `lake-manifest.json` and the
project's own files the lakefile read while it was built, each kept as the build
read it, so such a configuration builds and loads; a workspace file at one of
those paths is refused with `sealed_configuration_path`. The SDK leaves such files
out of uploads. If one is still refused, a new file can go in `.leanwarpignore`,
but a file the base holds must be put back as the base has it, with no ignore rule
for it: ignoring it can send a deletion, refused the same way. To change such a
file, build a new base by choice, as [The base](#the-base) describes. A lakefile
that reads files outside the project when Lake loads it is refused before the
environment is ready, with `configuration_not_reproducible` naming the file; keep
what it reads inside the project. A project with both `lakefile.lean` and
`lakefile.toml` uses `lakefile.lean`, as Lake does.

| The project has | LeanWarp uses |
| --- | --- |
| A Lake project (lakefile, lockfile and toolchain) | That project's own environment |
| Plain `.lean` files and no lakefile | The newest stable Lean LeanWarp serves with Mathlib, or the version a `lean-toolchain` beside them names |
| Plain `.lean` files, connected with `--no-mathlib` | The pinned Lean, or the newest served stable version without a pin, with core Lean alone (`Init`, `Std` and `Lean`) |
| Plain `.lean` files whose `lean-toolchain` names a Lean version Mathlib has not tagged | Core Lean alone, with `--no-mathlib`; without it, `unsupported_toolchain` |
| A toolchain LeanWarp does not support | Nothing: refused with `unsupported_toolchain` before anything is built; `leanwarp versions` lists the supported ones |

Mathlib is the default for plain files, and the choice is never read from their
imports. Without a pin, the default uses the newest served stable Lean version with ready-built
Mathlib. Core Lean alone can use a newer stable version while its Mathlib tag is pending. Put a
`lean-toolchain` beside them to stay on one version, for example for
reproducible evaluation. A core-only environment is ready at once, builds nothing, and its
worker starts faster with no library to load; `import Mathlib` in it fails with
Lean's `unknown module prefix 'Mathlib'`. `--no-mathlib` on a Lake project is
refused before anything is sent: its libraries are the ones its
`lake-manifest.json` locks. For some libraries but not Mathlib, make a Lake
project that requires only those.

LeanWarp serves the Lean 4 stable versions and release candidates from
v4.26.0-rc1 that `leanwarp versions` lists, no nightlies, and adds new versions
once they pass its checks.

A Lake project needs its `lake-manifest.json`, except one whose lakefile requires
no other package: LeanWarp supplies that one's. For any other, use the manifest the
project keeps, or ask its maintainer for one: making a new one can move the versions
it pins. If a build fails, the error names the package or file where it knows it.
When Lake cannot load the project, it names the lakefile, where loading began; the
cause can be in `lake-manifest.json` too, most often a package's or dependency's name
that differs between the two, quoting included. Fix the cause, then run
`leanwarp connect --retry`. `leanwarp environments` lists your environments,
newest first, and their build status.

A workspace stays on its environment. When a Lake project's toolchain, lakefile,
lockfile or path dependencies change, the next sync or proof command switches as
[The base](#the-base) describes: it reuses a matching base, or on a lasting
connection with builds enabled builds one, and a workspace limit stops it with
`base.changed`. To change the selected libraries, or to switch plain files between
Mathlib and core Lean, run `stop`, `disconnect` and `connect` again with the new
choice. A connect with the other choice while connected is refused. The two are
different environments, so results from one are not reused in the other. When a
LeanWarp update needs a new build, the workspace answers
`environment_reconnect_required`, and a connect answers `base.changed` with
`changed` naming only `LeanWarp`.

## Results

Every operation result starts with `success` and `decided`. The operation
follows, as LeanWarp returned it:

| `success` | `decided` | Meaning | Exit code |
| --- | --- | --- | --- |
| `true` | `true` | The check passed, the proof was verified, inspection returned goal context, the tactic trial ran, a suggestion closed its hole, an extraction completed, or a listing (`holes`, `declarations`) completed, even of a file that does not compile yet. For `check-files` and `verify-batch`, every file or proof passed. | `0` |
| `false` | `true` | The operation did not succeed. For checks and verification, read the diagnostics or rejection reason. For inspection, read `goal_status` to see whether there were goals at the position. | `1` |
| `false` | `false` | No verdict: a `partial` check that found no error (nothing to retry), or the check timed out, LeanWarp could not complete it, it was not checked, every tactic was skipped, or the operation failed or was cancelled. Retry those when `failure.retryable` is true; do not change the proof because of it, unless `failure.kind` is `incomplete_reading` (remove the `#exit` or late `import`) or `resource_limit` (change what `failure.message` says; one whose imports did not fit the worker's disk needs no change: check the file alone when it is retryable, otherwise run `stop`, then check it again). | `4` |
| `null` | `null` | Still running. Run `wait`. Never submit it again. | `3` |

Every verification result (a check, a batch entry, a fixed-target
verification) has one `status`:

- Verdicts: `ok`; `error`, Lean's errors, in `diagnostics`; `rejected`, refused,
  with `failure.kind` `axioms`, `kernel`, `policy`, `target_mismatch`,
  `declaration_missing`, `target_elaboration`, `candidate_elaboration` or, for a
  fixed target, `unchecked_packages` (see Verification policy);
  `unchecked_packages` when the file checked but packages your environment built
  could not be re-checked. Only `ok` passes. An `ok` whose imports reach libraries
  your environment built names them in `trusted_packages` (see Verification policy).
- `partial`: a draft check that `--through` stopped early. No verdict on the file, and
  nothing to retry: see [Editing](#editing).
- No verdict: `timeout`, the whole requested time ran out;
  `infrastructure_failure`, the check could not finish. This includes a source
  that exhausts Lean's stack (`failure.kind` is `resource_limit`). Read
  `failure.message` to see what to change.
  With `not_checked`, it never started, or started with less than its requested time
  and did not finish. A `timeout` keeps what Lean printed before its time ran
  out in `diagnostics`, when Lean returned it. `failure.kind` is `timeout`, `memory_limit`,
  `resource_limit`, `incomplete_reading`, `certification_incomplete`, `missing_lake_input`,
  `lean_crash`, `internal` or, for a `not_checked` one
  the operation's time limit cut off or never reached, `time_limit` (retryable with
  more time: raise or drop an `--execution-timeout` you gave, or check less at once,
  since the same limit runs out the same way; but when `failure.message` says the
  worker keeps the imports it built or prepared, run the same command again soon), or
  one of `check --all` that no batch reported on, `not_reported`,
  and `failure.retryable` says whether running it again can succeed. A `memory_limit` may be retried on a
  new, larger worker, which costs a worker start and loading the imports again.
  For `lean_crash`, Lean crashed while checking the file. Inspect the latest edits
  before checking again. For `incomplete_reading`, Lean stopped reading the source before its end (for
  example at `#exit`, or an `import` after the header), so the rest was never
  checked; not retryable: change the source. `certification_incomplete`: Lean
  elaborated the file, but strict certification could not verify all its
  evidence; not retryable, and a retry gives the same answer: send the operation
  ID with `leanwarp feedback` or to contact@isagoge.in. Exceeding `maxHeartbeats` or
  `maxRecDepth` is a verdict: `error` for a proof, `rejected` with
  `target_elaboration` for a target.

Other exit codes:

- `1` from `doctor` when `compatible` is `false` (`0` when it is `true`), and from `files` when a file
  cannot upload.
- `4` when there was no verdict (`decided` is false). For a `partial` check it says that no
  error was found as far as it went. Otherwise retry the work when
  `failure.retryable` is true; for `incomplete_reading` or `resource_limit`, fix the
  source instead, as `failure.message` says, except a `resource_limit` whose imports
  did not fit the worker's disk, which the proof does not cause: when `retryable` is
  true, check the file again on its own; otherwise run `stop` and check it again on a
  new worker, as `failure.message` says.
  A failed operation has no `failure`: its `error_code` and `error_message` say
  why, and `retryable` is true when submitting it again may succeed: retry it
  once, and if it fails again, tell the user. A single file's operation that
  completed without a verdict has the same `retryable` as its `failure`.
- `2` when a command could not run. Its JSON then has `error` (a stable code),
  `message` and `retryable`: true when running the same command again may
  succeed, with `retry_after` seconds when the service asked for a pause.
- `130` when Ctrl-C stops `connect`: only the waiting stops. Its JSON has `error`
  `interrupted`; the build keeps running, the same `connect` rejoins it, and `cancel`
  ends it.

`check --all` checks what `lake build` would: over a base, the files of the
modules the base's build built or tried (its libraries and the modules they
import), and every file changed or added since the base. The other files the
workspace holds are not checked, and are no failures: `outside_build` counts
them. `--every-file` checks every file the project uploads instead, as does a
project of plain files or one whose base was built before LeanWarp named its
modules' files (connect with `--new-base` to build it again). Its top-level
`.gitignore` and `.leanwarpignore` leave files out of uploads, so list folders
such as `scripts/` in `.leanwarpignore` to check fewer. It prints a line on stderr after each batch
(files checked, passed, failed) and one result for the whole project on stdout:
`success`, `status`, `files`, the counts (`passed`, `failed`,
`unchecked_packages`, `timed_out`, `infrastructure_failures`, `not_checked`),
the file rows in `results` and the `operations` it ran. Each operation has its
`timing`, and the report's own `timing` adds them up: `total_ms`, `queued_ms`,
`worker_ms`, `upload_ms`, `run_ms` and `local_imports_ms` (see
[How it ran](#how-it-ran)). `run_ms` runs from sending each
batch to the worker to its answer. `local_imports_ms` is the worker's own measure of
building the project's own imports. A path LeanWarp cannot
check as a module gets a local `not_checked` row. Its `failure.kind` is
`module_path` and `failure.message` explains why. `cannot_check` lists these
same paths. Count each only once. The exit code is `0`, `1`, `3` or `4` as above.

Before each retry, stderr names the files and the reason. A replacement row
keeps `previous_attempts` in order, each with `operation_id`, `status` and
`reason` (the failure kind or, if absent, the status). Only the final row
counts. When the original row stands, its `operation_id` names the batch that
produced it. While a batch runs, the counts cover files through the last completed
batch, including local skips and cached passes. Every five minutes stderr reports its
state as last read, how long the run has waited for it, and, where the service
gives them while it runs, how often LeanWarp started it again and why
(`restarts`) and how much of its time limit it has used (`elapsed_ms`). A batch that
outlives the wait, or that the client can no longer read, leaves its files and the
rest `not_checked` and is named in `running`. Every file has a row: one that no
batch reported on, because the run stopped before sending it or its batch failed,
was cancelled or still runs, is `not_checked` with `failure.kind` `not_reported`, and
`failure.message` says which; such a row of a batch that still runs is not
`retryable`, since `wait` collects it. Its entry in `operations` has its
state as last read (`unknown` if no read succeeded, never the state it was
submitted in) and `waited_seconds`, and `stopped` says the same in words:
`wait` collects it. If a project file changes during the run, it checks no more
batches, and `stopped` says so, with how many files were not checked (not counting
`cannot_check`) and which
still wait for their second look: run it again without editing the folder
meanwhile. A file that ran out of its `--file-timeout` among a batch's other
files, which share the worker, is checked again alone, once, after the
batches. When that check ends `ok`, `unchecked_packages`, `error`, `rejected` or `timeout`, the row is
that check's, with `rechecked: true`, and is `timeout` only if the file timed out
alone too; otherwise the batch's `timeout` stands. A file whose own failure was
retryable, such as a `memory_limit`, is checked again alone too, possibly on
a larger worker. When files still time out, `hint` says to check them with `check-files`
and a longer `--file-timeout`, up to 300.

A batch that is cancelled, by `leanwarp cancel` from another terminal say, ends the
run: nothing more is sent, not the next batch, not the files it cut off and not a second
look. Its finished rows and those before it count, the rest are `not_checked`, and
`stopped` says how many are left. Ctrl-C during the run prints the report so far, with
the batch still running in `running` (paid for until it ends): `stopped` says that
`leanwarp cancel` stops it; interrupted while a batch was being sent, it says that
`leanwarp recover` settles that batch first. The command then exits non-zero, `3` while a
batch still runs.
In Python, `check_all` raises `CheckAllInterrupted`, a `KeyboardInterrupt` whose
`report` is that report.

A file a batch's `--execution-timeout` cut off or never reached (`not_checked`,
`failure.kind` `time_limit`) is sent again, after the project's batches, in a
batch of the files that batch cut off. A batch that gave some files a verdict
(not a file's own `timeout`) sends the rest as one batch; one cut off again sends
its rest in batches half its size; one that gave none a verdict splits them in
two. Each file is counted once, by the last batch that decided it. A file cut off even alone keeps its `time_limit` row: it needs
more than the run's `--execution-timeout`, so raise that, up to 1,800 seconds,
and if it is cut off even then, split the file. A run that stops, as at the
spending limit, sends nothing more, so a file can also keep its `time_limit` row
without having run alone.

A strict `check --all` uses the local pass cache for plain files and for a base
that kept modules, has no exclusions and accounts for every source read.
When some of the base's modules failed to build, a pass of a file that is or
imports a failed module is reused only while no project file changes, and `note`
says how many failed. Passes of other files are still reused across edits, unless
the base predates naming the modules it built: then every pass is held to the
exact project tree. A new base built once
they compile keeps passes across edits; building one is the user's choice.
A change to a file the build read, such as the root file under Mathlib's header
linter, invalidates passes for its readers and their importers. Creating a file
the build found missing counts too. Other passes can still be reused.
On a base with readers, a module rebuilt with different inputs can read new
files, so its new pass applies only to that exact project tree. Restoring the
inputs lets the SDK reuse the original pass.

If the service cannot supply the complete list of reads, as on an older base
with readers, the SDK checks every selected file again. The worker can still
reuse compiled modules from the base.

If the lakefile mentions Verso anywhere, even in a comment or with
`doc.verso = false`, the SDK records and reuses no passes for this project.
Documentation comments can read files during elaboration. A strict
`check --all` explains this in `note` and checks every selected file again.

The SDK records eligible passes in
`.leanwarp/check-cache.json`, shared by every command in the folder. On a later
strict run, a file is `ok` with `cached: true`, and is not sent again, while it and
its imports and their recorded reads are byte for byte what passed, and
the service's check identity (its build and checking rules) is the same. A file
that could read another file while it is checked, or imports one that could, is
never recorded: one whose text names `include_str`, file or process IO, `unsafe`,
`#eval` or its kin, `initialize`, or its own elaborators, macros or simprocs,
even in a comment. A library macro that reads files only during a check can
still go unseen. `cached` counts reused passes, within `passed`, and `note` then says what they are worth. A
LeanWarp release that changes the worker, or a new environment, changes the check
identity, so the first strict run after it checks every file again; `cache_outdated`
counts those files, and `note` says why. An SDK before 0.2.20 recorded passes
without the identity, so for those this cannot be told: `cache_older_sdk` counts the
files checked again whose only passes are such, and `note` says so. That
is all a cached `ok` says: it is never `verify`'s answer, and a `--draft` or
`unchecked_packages` result is never recorded. A reused pass keeps the
`trusted_packages` it was checked with. Beside the record,
`.leanwarp/header-facts.json` keeps what each file's header imports, by the file's
digest, so a later run reads again only the files that changed. The cache is a local speed-up only: anyone who can write the folder
can change its record. To gate CI on the whole project, run `check --all
--no-cache`, which reuses no recorded pass; to certify a proof of a fixed statement,
run `verify` (with `--block` in CI).

Any result, from the CLI or MCP, can also carry `update_available` (with
`current`, `latest` and `command`) when the service names a newer SDK release,
and `sunset`, the date it stops accepting this one, when it names that.
An SDK older than the service's minimum is refused with `sdk_upgrade_required`
until you update it with `leanwarp update`. A running MCP server started from the
installed command switches to the new release on the same connection when idle.
Until it can, it keeps serving on the older one, and its successful results carry
`update_installed` (`installed`, `running` and `message`); only a switch that
keeps failing needs the MCP client restarted. A server run with `uvx leanwarp`
comes from uv's cache, which `leanwarp update` does not change: install the
command (`uv tool install leanwarp`) and point the MCP client at it.

What to read in `result.result`:

| Operation | Fields |
| --- | --- |
| `check` | `status` (`ok` when there are no errors), `strict` (`false` for a draft check, whose `ok` allows `sorry`), `diagnostics` and `cached`. With `--through`, `coverage`, and `status` `partial` unless it reached the end of the file. Where the file's library sets `warningAsError`, in `leanOptions` or as `-DwarningAsError=true`, a warning fails the file, as it fails `lake build`: `rejected` with `failure.kind` `warning_as_error`, or a `partial` result that counts as refused (exit `1`). A draft's "declaration uses `sorry`" is not such a warning, nor is LeanWarp's own "imported declaration(s) are not proved; nothing checked here uses them", which Lean never gives. A passing `check_files` row with diagnostics counts every such warning in `warning_count`, which decides even when some are left out; any other result whose `diagnostics_omitted` may hide a warning fails too, and says so. A file whose own code sets `warningAsError` keeps Lean's verdict, and its `lean_options_ignored` names the option; a comment or a string that mentions it sets nothing. This verdict is the SDK's, made in the folder that submitted the check, which history and export read too: the stored result, the HTTP API and another folder's client keep Lean's `ok`. Lean's messages and their `raw.pos` count columns from 0; positions you pass, `holes` and `source_range` count them from 1. When the diagnostics are too large to return, the verdict stays and `diagnostics` keeps errors first; `diagnostics_omitted` counts those left out. Each file keeps at most 32 diagnostics, and each `message` whole up to 8 KiB of JSON: a longer one is cut to 4 KiB, keeps its start and end, marks the middle as omitted and has `message_truncated: true`. The rest is not stored anywhere, `export` included: for output larger than that, print it in smaller messages. A strict `ok` whose imports reach libraries your environment built took their proofs as built and names them in `trusted_packages.packages`; `leanwarp verify` re-checks what a theorem uses (see Verification policy). |
| `inspect` | `status` is `metadata_only` when the goals were read (`goal_status` `available`); `proof_state` means the same. It does not say whether a proof state was kept: `retained_proof_state` does. Run tactics with `try-tactics`, at a `sorry` or `?_`. With no goals to show, `status` is `unavailable`, with `unavailable_reason`; an inspection that failed is `error`. `goal_status` describes the selected state. `available` includes every goal and hypothesis. `no_goals` means a known empty tactic state. `omitted` counts the hidden goals in `context_omitted.goal_contexts`. `retained_proof_state`, when present, says whether the worker kept a proof state. It does not promise which tactic execution path will run. Also `selected_tactic` or `selected_hole`, `enclosing_declaration`, `premise_hints` and `context_omitted`. |
| `try_tactics` | `results`: one entry per tactic, in the order given, each with `tactic`, `outcome`, `status`, `diagnostics`, `elapsed_ms` and `execution`. Tactics that differ only in surrounding whitespace share one trial. Later positions report `execution: repeated` and zero additional `elapsed_ms`. A result too large to return drops a repeated position's diagnostics first, and each entry's `diagnostics_omitted` counts those left out. `skipped` lists tactics that did not run, with a reason. With `--goals`, each has `state` in place of `outcome` and `execution`, with its `goals` (`target`, `hypotheses`), `goal_count` and `goals_omitted` when `open`; beside `results`, `hole`, `coverage`, `file_errors` and `live_document_lost`, or `unavailable` with a `status` when none was tried. |
| `verify_target` | `status` `ok` and `receipt.policy` `fixed_target_kernel_check_v3` or `fixed_target_kernel_check_v2`; both count as verified. A rejection, a timeout or an infrastructure failure has `failure`. A target context or a proof whose imports reach a package the environment's own build compiled is `rejected` with `unchecked_packages`, which names them, where the worker can't re-check them. An accepted one names them in `receipt.account_packages`, with `receipt.library_set_sha256` (see Verification policy). With `targets` or `against`, even for one theorem, the result has the form in [Many theorems at once](#many-theorems-at-once) instead. |
| `holes` | `holes`: each placeholder that may still need a proof, with `kind`, `token`, its exact semantic `state` (`sorry`, `unresolved` or `unknown`), `unfinished` (always true) and source positions. One inside a declaration names it in `declaration`, as the source writes it, and `declaration_is_private` says whether it is `private`, so only that file can use it. A placeholder Lean filled, such as a term `_` or a `?_` a later tactic closed, is `resolved`: it is counted in `resolved_count` and `hole_count` but not listed. A filled `?_` is resolved independently of other holes in its declaration. `unfinished_count` counts confirmed `sorry` and `unresolved` placeholders. `unknown_count` is separate: an `unknown` hole is listed, since nothing shows it was filled. `hole_count` counts all placeholders Lean elaborated, not remaining goals; a binder `_` is not one. `holes_omitted` counts the open holes not listed, and `goals_omitted` the goals not returned, because of output limits. With `--at`, `holes` is one entry for each position, with `at` and, where there is no hole, `unavailable`. Goals (`target`, `hypotheses`) are returned only for the first 16 unfinished or unknown entries. `goal_status: omitted` means the context was not returned. `status: error` and `diagnostics` keep compilation errors. `diagnostics_complete` says whether elaboration finished. |
| `proof_states` | `rows` in command order, a tactic before those nested in it. Each has `index`, `kind` (the syntax kind; null with `kind_omitted` when too long), `source_range` (UTF-8 byte offsets, 1-based lines and columns; null when the tactic does not map back to the file), `occurrence` (how many earlier rows share the range: `t <;> s` runs `s` once per goal), and `before` and `after`, each with `status` `available` (with `goal_count` and `state`, an `id` in `states`), `no_goals`, `omitted` (a goal too large, with `goal_count`) or `unavailable`. `states` holds each distinct goal list once per page. `cursor`, `next_cursor` (null after the last page), `tactic_count` (every row), `commands_unavailable`, and `diagnostics`. A file with errors is listed as far as Lean elaborated it, with `status` `error`. |
| `suggest` | Either `status` `closed`, with `tactic`, `found_by` (when `tactic` is what a search such as `exact?` found), `verification` (`strict` or `declaration`), `patch` (`start_utf8_offset`, `end_utf8_offset`, `replacement`), `source_sha256` and `patched_source_sha256`. Or `not_closed`, with `tried`, `candidates`, `rejected_by_recheck`, `rejections` (each closing `tactic` the recheck refused, with its `reason`, listed below), `timed_out_tactics` (those that ran out of time, which may still close the hole) and `exhausted` (`portfolio` or `budget`). When no recheck refused a tactic and every one tried ran out of time, it is no verdict (`decided` false, exit `4`), with a `hint`. `portfolio` is `leanwarp` or `caller`. Or `not_checked`, with `failure`: why no tactic could be tried. |
| `extract_decls` | `declarations` with a source range in the file. These can include generated declarations such as a structure's `mk`, fields and derived instances. The CLI and MCP sort the returned rows by start line and column, then end line and column, before MCP shortens the list. The service can omit declarations before sorting. Raw receipts and exports keep the service order. Each has `name`, `kind`, `type`, `local_dependencies`, `dependencies` (up to 128, then `dependencies_omitted`), `level_params`, `is_unsafe`, `is_partial`, `is_private` and the source range. A `private` declaration is named as the source writes it, and only that file can use it. `declarations_omitted` counts any beyond 512 or beyond the result's size. With names (`--name`, or `names`), `declarations` are only those, each also with `dependency_evidence`: for each dependency its `name`, `roles` (`type`: the statement uses it; `value`: the proof or body does), `declaration_kind`, `local`, `provider_module` (the module that declares it; null when not known, as for one of this file) and, where they apply, `structural_parents`, `registered_instance` and `deprecated_replacement`; `dependency_evidence_omitted` counts those past 128. A declaration Lean generated, such as `foo._proof_1`, is listed when named, without a source range. `axiom_audits` has one entry for each name, an imported one included; a name the file does not declare makes the listing fail (`success: false`, exit `1`), and `not_found` lists it. `status` `ok`: `axioms` are all it depends on, imports included, `sorryAx` for a `sorry`; `axioms_omitted` counts those past 32. `status` `unavailable`: there is no audit, for the `reason` given (`declaration_not_found`, `kernel_check_incomplete`, `elaboration_incomplete` or `axiom_collection_failed`), and nothing is known of its axioms. These describe the file, even one with errors, and are not a verdict: `check` and `verify` are. |
| `sorry2lemma` | `status` (`extracted`, `partial`, `unchanged`, `no_targets` or `failed`), and `targets`, each with `declaration_name`, `generated_lemma_name` and `status`. A target skipped because it cannot be lifted, such as a theorem written with pattern-matching alternatives, says why in `skip_reason`: prove that one in place. When `source_changed`, also `transformed_source` with its `transformed_source_sha256`. Then `final_check` and, if requested, `strict_final_check`, which takes libraries your environment built as built, like a strict check: when it is `ok`, `trusted_packages` names those the imports reach. `operation_timed_out` says whether the time ran out, and a target it stopped has `timed_out` (`file` or `operation`). A transformed file too large to return gives `status` `error` with `error.code` `result_too_large`. |
| `have2lemma`, `simplify_proofs`, `repair_proofs` | As `sorry2lemma`, without `final_check`: `status` (`have2lemma`: `extracted`, `partial`, `unchanged`, `no_targets` or `failed`; `simplify_proofs`: `simplified` in place of `extracted`; `repair_proofs`: `repaired`, `partial`, `no_targets` or `failed`), or `rejected` with `reason` (`file_has_errors`, `changes_declarations`, `changes_dependencies`, `edit_outside_declaration`, `declaration_has_other_holes`, `uses_unproved_or_extra_axiom`, `axiom_audit_unavailable`, `too_many_declarations`, `recheck_incomplete`). Counts `extracted`, `simplified` or `repaired`, with `failed` and `skipped`; `simplify_proofs` also has `bytes_saved`. Each target has its `status`, `replacement` when accepted, and, when only its edit was left out, `reason` and, if one decided it, `blocked_by`; `have2lemma` names `declaration_name`, `have_name` and `generated_lemma_name`, and gives `skip_reason` for a `have` it cannot state as a lemma before the theorem, so leave that one in place; `simplify_proofs` names `declaration_name`; `repair_proofs` gives the hole's `kind` and `range`. For `simplify_proofs` and `repair_proofs`, each target also has `attempts`: the `tactic`, its `status`, `timeout_ms`, when time ran out, `timed_out` (`declaration`, `file` or `operation`), and, when it failed, `diagnostic` (its first error, or else its first message: the tactic's own, or the file's; its position is in the file with that attempt's text in place). `rejected` with `file_has_errors` and an unchanged file means the file fails outside every target, so no attempt could pass: `diagnostics` gives the file's first errors. In a result too large to return, `attempts_omitted` and `diagnostics_omitted` count a target's details left out, and very long names are cut. |
| `check_files` | `status`: `ok` when every file passed, `failed` when Lean or the checker refused at least one, `incomplete` when one has no verdict, otherwise `unchecked_packages`. `passed`, `failed` (`error` and `rejected`), `unchecked_packages`, `timed_out`, `infrastructure_failures` and `not_checked` count every file once. `results` in the order given, each with `file`, `status`, `diagnostics`, `elapsed_ms` and, for `rejected`, `timeout` and `infrastructure_failure`, `failure`. `elapsed_ms` is the whole run after the wait for a worker (for a `verify_batch` entry with a `target`, its fixed-target work and its waits to be admitted; its `timeout` bounds the work, LeanWarp's re-check included, and the waits count only against the operation's time limit). An entry that ran has `timing` with the parts the engine timed: `wait_ms` (waiting for a worker), `elaboration_ms` (Lean loading the imports and checking the file, what `--file-timeout` bounds), `imports_ms` (the part of it spent loading imports) and, when LeanWarp re-checked the file, `export_ms` and `checker_ms`. A file whose imports could not be prepared has `phase` `dependencies`. A file LeanWarp could not finish is `infrastructure_failure`; the other results still count. |
| `verify_batch` | As `check_files`, with `strict`, and each result has `custom_id` instead of `file`. An accepted entry with a `target` also has its `receipt`. A proof whose imports were refused or could not be read has `phase` `dependencies`. |

A `suggest` rejection `reason` is one of:

- `changes_declarations`: the edit added, removed or changed a declaration. From Lean
  4.34.1 this is how `native_decide` is refused: it adds an axiom declaration
  (`…_native.native_decide.ax_1`).
- `edit_outside_declaration`: the edit reaches past the declaration it is in.
- `uses_unproved_lemma`: the proof cites a lemma that still has a `sorry`.
- `uses_unproved_or_extra_axiom`: the proof relies on `sorry` or an axiom beyond
  `propext`, `Classical.choice` and `Quot.sound` (for example `native_decide` on
  Lean 4.29 to 4.34.0).
- `new_errors`: the file has an error it did not have before.
- `axiom_audit_unavailable`: the engine could not supply structured,
  kernel-checked axiom evidence for the exact declaration, or Lean's kernel
  refused the declaration when it checked it again, as it refuses `native_decide`
  on Lean before 4.29. It does not say whether the tactic is a proof.
- `recheck_incomplete`: the recheck timed out or did not finish. The tactic may
  still be correct. Add it by hand and check the file. For a rewrite with
  `operation_timed_out`, raise `--execution-timeout`.

A recheck that runs out of the operation's time ends the search with
`exhausted: budget`. It does not count as a rejection.

A trial's `outcome` is `closed_proof`, `open_proof_state` (the tactic ran and
goals remain, shown in its diagnostics), `tactic_error`, `timeout` or
`rejected`. An unavailable context doesn't mean a goal is solved. A tactic that
succeeds in a trial isn't a proof until the file checks with it. Engine errors,
such as a position outside any proof, arrive as `status` `error`, with an
`error` object holding `code` and `message`.

Inspection also works in completed proofs. In the following file, run
`leanwarp inspect Main.lean --line 2 --column 3` to see the goal and
hypothesis before `exact h`.

```lean
example (h : True) : True := by
  exact h
```

A tactic selection includes its states in source order. A recovered draft
hole can carry a retained proof state. For either selection, use
`goal_status` to distinguish complete goals, a known empty state, and
omitted or unavailable goals.

### How it ran

Completed operations also carry `execution`, which says what LeanWarp reused,
and `timing`, which says where the time went (an analysis says it in `metrics`; see
[Analyze](#analyze)). A cancelled operation carries what
was recorded before it stopped, if it had started. Only the facts that apply appear.

| `execution` field | Values |
| --- | --- |
| `worker` | `warm`: the workspace's running worker. `started`: a new worker started for this operation, or the one `connect` started while it waited (that wait is in `queued_ms`). `temporary`: a separate worker that stopped afterwards. |
| `imports` | `reused`: the file's imports were already loaded. `extended`: loaded imports were extended. `loaded`: imported now. |
| `document` | Draft checks only. `incremental`: Lean reused its earlier work on the file. `full`: Lean processed (elaborated) the file from the start. |
| `restarted` | Present only when the operation was interrupted and started again. `count`: how many times. `reason`, for the last one: `release` when a LeanWarp update moved it, `worker_lost` when its worker or server stopped responding. |
| `restarts` | Where the service gives it, also while the operation runs: the reason for each restart, in order (`release` or `worker_lost`, as above). |
| `elapsed_ms` | Where the service gives it, also while the operation runs: the execution time it has used across every worker, which its time limit bounds. |
| `stopped_by` | The operation stopped early. `caller`: a request to cancel it. `time_limit`: a batch reached its time limit. Left out when not known. |
| `modules` | An `analyze` that is running, or that ended without returning all it had finished: `total`, `finished`, `failed` (by this operation), and `lost`, those finished that ended with their worker. |
| `trials` | Distinct tactic trials, counted by how they ran. Repeated inputs in the same request count once. `proof_state`: from Lean's captured proof state. `document_state`: replayed from the captured document. `source_recheck`: the file was rechecked with the tactic in place. `cached`: an identical earlier trial. |

`timing` has `queued_ms`, `worker_ms` (getting a ready worker, including a start
for this operation; the start of the worker `connect` started, which the operation
waited for, is in `queued_ms`), `upload_ms` and `run_ms`. Parts of `run_ms` appear when they were timed:
`local_imports_ms` (preparing the project's own imported files: getting the base's and the last worker's builds ready, Lake's check of them and any rebuild, so it takes a few seconds even when nothing is rebuilt; with `local_imports_modules`, how many of its own modules that covered, and `local_imports_rebuilt`, how many of them Lean built rather than reuse), `elaboration_ms` (checks, including `imports_ms` when import loading was timed), `export_ms` and `checker_ms` (LeanWarp's independent re-check, in a strict `check`: exporting what Lean accepted, then the checker), and `proof_state_ms` and `tactics_ms` (`try-tactics` without `--goals`). `queued_ms` is
left out when the operation was recovered after a failed attempt. Trials also report
their own `execution` and `elapsed_ms`. `total_ms` is the operation's own time, from
its creation to its end. Separately, `stop_wait_ms` records the time the client spent
waiting between attempts after LeanWarp said the previous worker was stopping.
It appears only when the client waited. The receipt from `leanwarp sync` or
`LeanWarpCloud.sync_files` also shows this wait. The `check --all` report includes
any such wait on its initial file sync. The project keeps the submission wait with the latest operation
so a later `wait` in the same folder can show it. The HTTP service and other folders
do not see that local wait.

A worker may start from a saved copy of one that had already done its setup, which
is faster than a cold start. When a worker started for the operation, `timing` also
says how. Its times are parts of `worker_ms` (of `queued_ms` for the worker `connect`
started), timed separately, so they need not add up to it.

| `timing` field | Meaning |
| --- | --- |
| `start_wait_ms` | Waiting for room to start a worker, after the wait in `queued_ms`. |
| `create_ms` | Creating the worker. |
| `ready_ms` | Waiting for the created worker to answer. |
| `start_kind` | `copy`: started from a saved copy. `cold`: set up from the start, as when no copy was ready or could be used; it says nothing about the project. If starts stay cold, send their operation IDs with `leanwarp feedback`. A copy of your connected environment never starts another account's worker. |
| `isolation_ms` | With `cold`: the worker's whole setup before the project, preparing the Lean libraries included. |
| `library_ms` | With `cold`: the part of `isolation_ms` spent preparing the Lean libraries. |
| `project_ms` | With `cold`: preparing the project. |
| `engine_start_ms` | With `cold`: starting the Lean engine, which first loads Mathlib where the environment holds it. |
| `port_ms` | A start that ran out of time (`worker_start_timeout`): until the worker first answered, part of `ready_ms`. |

Each result names the operation ID and source revision it belongs to. The SDK
rejects a result that doesn't match the operation the project submitted.
`result.generation` identifies the worker that ran it. A fresh verification
(`verify --fresh`) runs on its own worker.

### Verification policy

Every accepted strict check and fixed-target verification (receipt policy
`fixed_target_kernel_check_v3` or `fixed_target_kernel_check_v2`, or
`fixed_target_kernel_check_v4` for each theorem of `targets` or `against`) comes from
LeanWarp's checker, a separate process that never runs your source. Lean
elaborates the source in a worker; the checker re-checks with Lean's kernel every
declaration it added, against a trusted base of the environment's toolchain and
packages, which your workspace cannot change. Nothing your source does at
elaboration time reaches the verdict, so macros, custom elaborators and options
are all fine in the proof: it is accepted only if its kernel terms check.

For a fixed target, the statement is elaborated independently of the candidate,
with only the context you supply, so helper declarations in the candidate file
can't change what the target means. Supply the target's imports and definitions
with `--context-file` (MCP: `target_context`). The context may import the
environment's packages, such as Mathlib or a library the project depends on, and
hold definitions you supply directly. It cannot import your project's modules
(`policy`), but the file you verify can. An import you add to the context becomes part of the trusted
statement and can change what its notation means: check that the statement still
says what the user asked. Without `--fresh`, each call runs on the warm worker. The context and the proof may
import packages built for your account: the checker re-checks with Lean's kernel
every declaration the statement and the proof use from them. The first
verification on a worker can take longer for this; later ones there reuse it. A
worker that can't re-check account packages returns `rejected` with `failure.kind`
`unchecked_packages`, also for batch entries with a target.

Declaration names must be ASCII. The candidate may
repeat the context's definitions, as they are. A name the context declares always means
the context's declaration: a candidate's own definition of it is not used, so a
proof that needs a different definition is rejected (`kernel`). The proof may
import modules that the context doesn't; one that declares a name the context
declares otherwise is rejected (`policy`).

A strict check takes the libraries your environment built as built, on every Lean
version, as a local `lake build` does. These include Git and path dependencies,
nested dependencies, packages rebuilt at another version and your own Mathlib.
Their proofs are not re-checked, but a `sorry` or an extra axiom your file uses
from them still fails it. An accepted file whose imports reach one is `ok` with
`trusted_packages`: `packages` names them and `message` says the above. The
names follow the imports, not what the proof uses. `trusted_libraries` repeats
it in one line, which the CLI prints once per result or batch: pass it on to the
user. `verify` re-checks with Lean's kernel what the theorem uses of them.
`unchecked_packages` is a check that could not re-check such packages: it exits
`1` and stays out of the local pass record. Fixed-target verification rejects a target
context or a proof that reaches an account-built package, with `failure.kind` set
to `unchecked_packages`, only where the worker can't re-check it. An accepted
receipt names the packages the statement or the proof imports in
`receipt.account_packages`, each with `name`, `kind` (`git` with its `url` and
`commit`, or `path` for uploaded files, a local Git checkout included) and
`statement`: whether the target context's imports reach it, so what the statement
means can depend on it, or only the proof's do. These are the packages the
environment was built from; nothing shows that the compiled files match a commit.
`receipt.library_set_sha256` is the SHA-256 of the sealed set, which fixes the
files the statement and the proof used.
Unknown imports count as reaching all account-built packages. A dependency
outside the file's imports has no effect.

Every declaration's axioms are audited. Only `propext`, `Classical.choice` and
`Quot.sound` are allowed. `sorry`, `admit`, `native_decide`'s compiler axioms
and any other axiom are rejected (`axioms`), including ones reached through
imports. On all supported Lean versions, including 4.26 through 4.31 with Mathlib,
an `axiom` or `sorry` in a module of the project's own that the file imports and
nothing checked uses gives a warning and the check can pass. Libraries, including
those the environment built, are not scanned for unused ones. A proof that uses one, even indirectly or from a library, is rejected (`axioms`). A declaration
installed without kernel checking is rejected (`kernel`). A rejection is not permission to weaken the statement.

Every `example` is audited too. An `axioms` rejection's `failure.message` ends
with LeanWarp's reason (`LeanWarp reported: …`), cut to 2,000 characters, which
names the declarations, in the file or its imports. It begins "An example
depends on an axiom …" when that reason names an `example` first, and otherwise
"Strict checking found nonstandard axioms in the file or its imports." A file whose expected error leaves a `sorry` in an `example`,
such as a `#guard_msgs` negative control that tests an elaboration error, can't
pass a strict check. It passes `check --draft`, as it passes `lake build`. Keep
negative controls in their own files, outside the files you check strictly, and
check those with `check --draft`. A strict `check --all` checks every file in
its scope (see `check --all` above), so a negative control there is in
`failed`; leaving its folder out in `.leanwarpignore` also keeps it from being
uploaded.

The receipt records hashes and environment identities for the check. It is not
a signed, portable certificate. Lean's kernel, the checker, the toolchain and
the packages LeanWarp serves are trusted.

### Many theorems at once

`verify Solution.lean --against Challenge.lean` checks a whole solution in one operation,
and reads the solution once however many theorems there are. The challenge is another
file of the project. It holds the imports and definitions the statements need, and each
theorem with `sorry` for its proof:

```lean
import Mathlib

def double (n : ℕ) : ℕ := n + n

theorem double_even (n : ℕ) : Even (double n) := sorry
theorem double_pos (n : ℕ) (h : 0 < n) : 0 < double n := sorry
```

The solution must prove a theorem of the same name and statement for each. Like a target
context, the challenge is read on its own and may import the environment's packages,
never the project's modules; it is refused (`policy`) when it does, or when it leaves no
public theorem to prove. A statement cannot depend on another theorem's unfinished
proof. For more than 256 theorems, select subsets with repeated `--theorem NAME`.
A theorem the challenge proves itself is not checked, unless explicitly
selected, and `proved_in_challenge` names it. A definition that itself uses `sorry` is
unfinished, so no statement can be held to it: the challenge is refused
(`challenge_placeholder`), and only naming theorems with `--theorem` (MCP: `theorems`)
checks those that do not use it.
Both files are read with one set of Lean options, so where the lakefile sets them by
library, keep the challenge in the solution's library.

Without a challenge file, MCP and the API take `targets`, a list of `{"declaration",
"statement"}`, over one `target_context`.

The result has:

- `status`: `ok` only when every theorem is `verified`; `rejected` when one is, or when
  what they share is; `timeout` or `infrastructure_failure` when what they share has no
  verdict; otherwise `incomplete`: none was refused, but some were not checked. The exit
  codes are `0` for `ok`, `1` for `rejected` and `4` for the rest.
- `counts`: `targets`, `verified`, `rejected` and `not_checked`.
- `targets`: for each theorem its `declaration`, `status`, `statement`, its `line` in the
  challenge, and a `receipt` (policy `fixed_target_kernel_check_v4`) or a `failure` as
  above. Compact MCP results leave out the receipts. A result over 1 MiB leaves out the
  statements, and `statements_omitted` says so.
- `failure`, when what they share failed, with a `stage`: `solution`, the file;
  `challenge`, that file or a listed statement's context; or `audit`, the file again.
  `diagnostics` give the reason, naming the file. No theorem is verified then.
- `account_packages` and `library_set_sha256`, once for all of them.

A theorem whose proof uses a `sorry` or an extra axiom is `rejected` alone, and the others
can still be `verified`. A `sorry` that no theorem asked for uses fails the whole file, as
in a strict check. `--stop-at-first-rejection` (MCP: `stop_at_first_rejection`) leaves the
theorems after a rejected one `not_checked` (`stopped`).

The limits are 256 theorems, 1 MiB for each file, and `verify`'s time for all of them
together. An `option_unsupported` answer means that LeanWarp on this Lean version cannot
do this yet: verify each theorem on its own with `--declaration` and `--target`.

## MCP

Add the server to your client:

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

If the client can't find `leanwarp` on its `PATH`, use its absolute path. The
server reads the key saved by `auth login`, or `LEANWARP_API_KEY`. It starts
without a key. Tools that need a key then say how to sign in. The resources
`leanwarp://guide` and `leanwarp://reference` serve the agent instructions and
this reference without a key. The CLI and MCP share the project's `.leanwarp/`
state. Commands on one project take turns: each waits up to 10 seconds for the
one before it, then answers `project_busy`. One operation runs at a time.
A new submission waits within `wait_seconds`. Put several files or proofs in one
`check_files` or `verify_batch` instead of calling operation tools in parallel.

Tools: `doctor`, `files`, `environments`, `connect`, `check` (`draft`, `through`, `timeout`),
`inspect`, `try_tactics` (`goals`, `timeout_ms` per tactic; these three take `retention`), `verify_target`
(`file`, `candidate_declaration`, `target_statement`, `target_context`, or for many theorems `targets`
or `against` with `theorems`, and `stop_at_first_rejection`; `fresh`, `execution_timeout`),
`holes` (`goals`, `at`), `suggest` (`tactics` and `timeout_ms` optional), `apply`, `sorry2lemma`, `have2lemma`,
`simplify_proofs`, `repair_proofs`, `extract_decls` (`names` optional), `proof_states` (`cursor`; full
detail by default), `check_files` (`files`, `draft`, `timeout`),
`verify_batch` (`codes`, `draft`, `timeout`), `analyze` (`analyzer`, `modules`, `imports`, `timeout`,
`retry_failed`), `analysis_records` (`analysis`, `module`, `contains`, `cursor`), `wait`, `status`, `cancel`, `stop`,
`recover`, `reconcile`, `disconnect`, `versions`, `prune` (`confirm`), `workspaces`, `history` (one page; pass
a page's `next_cursor` as `cursor` for older ones; the CLI's `export` writes them all to a file), `delete` (`workspace_id`), `account`, `budget`
(`workspace_id`), `set_budget` (`limit_microusd`, null to clear, and `workspace_id`), `resources`
and `feedback` (`kind`, `summary`, `details`, `severity`, `operation_id`).

`connect` accepts `workspace_id` to connect to an existing workspace,
`mathlib: false` for core Lean alone (omitted, plain files get Mathlib),
`libraries` (each `package/Target`) to build more libraries of a dependency,
`retry` after a failed build, `base`, `new_base` and `build: false` (see
[The base](#the-base)), and `max_spend_microusd` for a limit the user gave.
While it builds the environment, `connect` returns `state: building`: call it
again to keep following the build.
Operation tools wait up to `wait_seconds` (default 20, at most 40) and `wait` up to
`timeout` (default 30, at most 40). Like the CLI, they lead their result with
`success`, and every one returns `operation_id`. `wait`, `status` and `cancel`
act on the latest operation, or on the `operation_id` you pass. Cancelling a tool
call in the client does not cancel work it already submitted: call `status` to
find that operation, then `cancel` or `stop` it. When `status` shows
`recovery_required` and `pending_request`, call `recover` first. Until the request is
resolved, `status` omits the previous operation unless you ask for it by ID.

Operation tools, `wait`, `cancel`, `recover` and `history` return a compact
result by default: `success`, `operation_id`, `kind`, `state`, `revision`, any
`error_code`, `error_message` and `retryable`, `counts` of diagnostics by severity, and
`result` with errors first and long lists and text shortened. `omitted` maps
each shortened path to how many entries or characters were left out. A batch's
rows then lead with failures and may be left out, so match them by `file` or
`custom_id`, never by position; `wait(operation_id=..., detail="full")` reads the
whole result again, without running anything. Pass
`detail: "full"` for the whole operation. If `proof_states` is still running,
call `wait(operation_id=..., detail="full")` before asking for the next `cursor`.
`analyze` has no `success`: read its `status`, and call it again with the same
arguments while that is `running` or `interrupted`. It returns three `samples` and
keeps the rest in the file at `path`; `analysis_records` reads it, at most 16 KiB a
call, without sending anything.
`status` gives only an operation's
state, never its result. `feedback` is not offered when `LEANWARP_FEEDBACK=off`.

## Python

Install the library in your application's environment:

```sh
uv add leanwarp
```

Without uv, use `python -m pip install leanwarp`. The CLI's isolated install
doesn't make the library importable in your application.

```python
from leanwarp_cloud import OperationOutcome, ProjectSession, load_client

with load_client() as cloud:
    project = ProjectSession(cloud, "/path/to/lean-project")
    project.connect()
    result = project.submit_and_wait(
        "verify_target",
        {
            "file": "LeanWarpExample.lean",
            "candidate_declaration": "add_zero_example",
            "target_statement": "∀ n : Nat, n + 0 = n",
            "execution_mode": "reusable",
        },
        wait_seconds=30,
    )
    if not OperationOutcome(result).terminal:
        result = project.wait(timeout=300)
    # Only after the last round: the next operation would start a new worker.
    project.stop()
    if not OperationOutcome(result).verified:
        raise RuntimeError("the proof was not verified", result)
```

`OperationOutcome(result).successful` is true when the operation achieved its goal.
`.decided` is true for a definitive answer, including a rejected proof. Both are
false while work is running or if it ended without an answer. For the distinction,
`.judgement` gives `success` and `decided` (both `None` while running) and
`exit_code` (0 for success, 1 for a decided failure, 3 while running, 4 for no verdict).

A draft check (`check --draft`) is `check` with `strict` false. `through` (`--through`)
stops it after the command you changed last (`"edit"`) or the one a line is in (a number,
such as `"through": 42`). Each call sends the file as it is now:

```python
draft = {"file": "Foo.lean", "strict": False}
whole = project.submit_and_wait("check", draft, wait_seconds=30)
if not OperationOutcome(whole).terminal:
    # Another submission is refused while this runs. wait() waits for the latest
    # operation unless one is named.
    whole = project.wait(timeout=300, operation_id=whole["operation_id"])
# ... edit a proof in Foo.lean, then check up to that edit:
edited = project.submit_and_wait("check", {**draft, "through": "edit"}, wait_seconds=30)
if not OperationOutcome(edited).terminal:
    edited = project.wait(timeout=300, operation_id=edited["operation_id"])
checked = OperationOutcome(edited).result or {}  # the check's own fields
if checked.get("status") == "partial":
    # Never a pass: lines up to coverage["through_line"] were checked, and nothing
    # from coverage["not_checked_from_line"] on.
    errors = [item for item in checked["diagnostics"] if item["severity"] == "error"]
```

A `through` check's `status` is `partial` unless the whole file was checked
(`coverage.complete`); then it is an ordinary draft check's result, as `whole` is. Without
the edit, `edited` would be `whole` again: a revision that had a whole draft check answers
with that check's result, without `coverage`.
[Editing](#editing) lists the `coverage` fields.

Each kind's payload fields, such as `try_tactics`' `timeout_ms`, are in the [HTTP
API's payload table](https://github.com/Isagoge-Labs/LeanWarp-SDK/blob/main/docs/http-api.md#operations).
`wait` and `submit_and_wait` return the operation as stored, without the CLI's
`money_stop`: for an operation a limit stopped,
`project.status(operation_id=op["operation_id"])["operation"]["money_stop"]` adds it.

`load_client()` reads the same key as the CLI. Like the CLI, `ProjectSession`
keeps the workspace, revisions and any unfinished request in
`.leanwarp/session.json`. `connect(timeout=..., retry=True, mathlib=False)`
takes the CLI's `--timeout`, `--retry` and `--no-mathlib`; when its wait ends
first it raises `ConnectTimeout`, and calling `connect()` again with the same
`mathlib` rejoins the build. Closing the client doesn't stop the worker. `stop()`
does, and so does its idle timeout.

`project.apply()` writes the latest `suggest` or file-rewrite result, as the
CLI does. With the lower-level client, `leanwarp_cloud.edits.edited_source(kind,
result, source)` returns the edited file. It raises `EditError` unless the
source and the result's checksums match.

`project.submit_and_wait("verify_batch", {"codes": [...]}, wait_seconds=...)`
checks up to 64 inline proofs, each `{"custom_id": ..., "proof": ...}`, in one
operation. The lower-level `LeanWarpCloud.verify_batch(workspace_id, codes,
expected_revision=...)` does the same. Results keep each `custom_id`, in order.

For a whole dataset, `LeanWarpCloud.verify_many(items, output="verdicts.jsonl",
environment_id=...)` verifies every item, `{"id", "proof", "target":
{"context", "statement", "declaration"}}`, against its own statement. It sends
chunks of up to 64 over `workspaces` new workspaces (4 by default) and writes one
JSON line per verdict as it arrives. `client.toolchain_environment()` returns
the ready Mathlib environment; a project's own is listed by `leanwarp
environments`. As with `verify_batch`, proofs and targets may import the
environment's packages, such as Mathlib, but not a workspace's own modules.
Items need a `target` unless `require_target=False`; without one, `passed` says only that the proof compiles (with `strict=False`, `sorry` allowed), not that it proves what you meant.
`recheck_libraries=True` (strict only) re-checks what each item without a target
uses of the libraries the environment built, as for `check`; one with a target
re-checks what it uses already.
The workspaces it creates have no limit of their own: the shared limit and credit
apply. To keep a run within a smaller budget, pass `workspace_ids` of workspaces
created in one environment with limits (`max_spend_microusd`, or a task limit
`set_budget` set) that together fit it; it never deletes those.

To resume, use the same `output` and repeat the original `workspace_ids` or
`environment_id`. If you supplied workspaces with limits, keep using those IDs.
Giving only the environment can create workspaces without those limits. Items already
written are skipped. A chunk that was running is recovered from the `.journal`
file beside the output: if the journal names its operation, the result is read
back while LeanWarp still holds it; if the request's answer never arrived, the
exact request is sent again to the same workspace, within 6 days of its journal
entry. A chunk that can be recovered neither way (its result was removed, its
workspace is gone, its items changed, or the 6 days have passed) runs again only
with `rerun_lost=True`. A resumed run must give each written item the same proof,
target and settings (`strict`, `timeout`, `timeout_seconds`, `recheck_libraries`).

`AsyncLeanWarpCloud` offers every `LeanWarpCloud` method as a coroutine, with
the same arguments, retries and deadlines; calls made together run together, up
to `concurrency` (16 by default) at a time.

`project.analyze("Analysis/Deps.lean", ["MyProject.*"])` runs an
[analysis](#analyze) and returns once it is done, or `wait_seconds` have passed;
the same call continues it. It takes `imports`, `timeout`, `retry_failed`, `output`
and `on_progress`, which is called with the counts in `modules`:

```python
run = project.analyze("exports", ["Mathlib.Order.*"])
if run.status != "complete":
    raise RuntimeError(run.message or run.error)
for module, record in run.records():  # read from run.path
    ...
for module in run.failed:
    print(module["module"], module["status"], module.get("message"))
```

`project.feedback(kind, summary, details=..., severity=...)` reports a problem
with LeanWarp itself, naming the project's workspace and latest operation.

`project.check_all()` checks the project's files as `check --all` does, and
`project.check_all(every_file=True)` as `check --all --every-file` does.
`connect(ephemeral=True)` and `stop(delete=True)` are `connect --ephemeral` and
`stop --delete`. `wait`, `status` and `cancel` take `operation_id=`.

`LeanWarpCloud(api_key)` is the lower-level HTTP client, for applications that
manage their own state. Before each create, sync or submit, save the request and
its idempotency key. After an uncertain response, resend exactly that request
with the same key. See the [HTTP
API](https://github.com/Isagoge-Labs/LeanWarp-SDK/blob/main/docs/http-api.md).

For many workspaces at once, `LeanWarpCloud.wait_operations(ids, wait_seconds=20)`
waits on up to 100 operations in one request and returns as soon as any ends:
`{"operations": [...], "unread": [...]}`, where `unread` names finished operations
to read with `operation(id)`. Free storage as you go with
`delete_operation(id)` once you have read a result, or pass `retention="short"`
to `check`, `inspect`, `try_tactics`, `submit` or `run` so history may remove the
result a minute after it finishes, with no delete.

The client resends reads, generation-scoped stops, `cancel`, `delete` and writes with an
idempotency key after `429`, `502`, `503`, `504` or a lost connection. It waits
between attempts with jittered backoff, or as long as `Retry-After` asks, until
the call's `deadline` or, without one, for a minute (15 seconds under MCP).
`LeanWarpCloud(retries=N)` also caps the number of resends; `0` sends each
request once. A proxy that refuses the connection or asks for credentials is not
resent: the error is `proxy_refused`, and the proxy in `HTTPS_PROXY` or `ALL_PROXY`
needs fixing. `wait()` returns only a finished operation: anything transient is
a missed poll, as is a refusal without LeanWarp's error envelope, such as a
proxy's `403`, and it raises `OperationTimeout` only when its `timeout` passes,
or a definitive error such as `not_found` or `authentication_required`.

Every exception the SDK raises is a `LeanWarpError`, exported from
`leanwarp_cloud`, with `code`, `status` (the HTTP status, or `None`), `message`,
`retryable`, `retry_after` and, for a write, the `idempotency_key` it was sent
with. `LeanWarpCloudError` is a refusal from the service,
`LeanWarpTransportError` a request with no usable response, and
`OperationTimeout` a wait that ran out. `SessionError`, `UsageError`,
`ProjectError`, `ConfigurationError` and `EditError` are local. Every argument
the SDK rejects, before anything is sent, raises `UsageError`, which is also a
`ValueError`.

`logging.getLogger("leanwarp")` gets one debug line per attempt: method,
resource, status, attempt and latency. It never logs a key, token, source or
proof. When the service names the date it stops accepting this SDK release, the
library emits one `DeprecationWarning` per process.

## Recovery

| Situation | What to do |
| --- | --- |
| A create, upload or submit response was lost | If the request was saved days ago, or an upload with its operation answered `revision_conflict`, first look for its result with `export` (MCP `history`): an old request can outlive its replay record and run again, and the operation may have run. Otherwise run the next command. It first resends the saved request, with the same key, even if files changed since; running the same operation again returns the one that resend started. `recover` resends it alone. |
| `request_body_timeout` | The connection was too slow for the files the command sent, and LeanWarp used none of that request. Run the command again on a faster connection; it sends the files as they are then. If an earlier attempt of the same request may have started an operation, it stays saved and is resent first. |
| A file can't be uploaded, `base.too_large`, or `changes.too_large` with plain files | Run `files` to see every problem. Then exclude unrelated files in `.leanwarpignore`, or email contact@isagoge.in for a larger project. |
| `source_storage_limit_exceeded` | The account's stored source is full, and waiting does not free it. Tell the user; they delete files or workspaces no longer needed (never delete them yourself), then run the command again. |
| `workspace_limit_exceeded`, `environment_limit_exceeded` or `build_limit` from `connect` | Nothing was built or charged. Tell the user: the account holds as many workspaces or environments as it may, or is building as many as it may at once. They delete ones no longer needed, or wait for a build or cancel one, then run `connect` again. To build more at once or hold more workspaces, email contact@isagoge.in. |
| `success` is `null`, or `wait` timed out | Run `wait` again. To abandon it, run `cancel`, then `wait` until it ends. |
| Another LeanWarp command is using the project | Commands wait up to 10 seconds for it; after that the error is `project_busy`. Let it finish. While `connect` builds the environment, the message says so, and `environments` and `account` still work. |
| `operation_running` | An earlier operation is still running. If the wait expired before submission, run your command again when the operation ends. |
| `workspace_busy` | The workspace stayed busy, so `retryable` is false: an immediate resend meets the same state. Run the command again once the current operation (`leanwarp wait`) or worker transition finishes. Never cancel another client's work. Stop and delete can also return this error. |
| `worker_start_timeout` | No worker started within its start limit, so nothing ran, and starting is not charged. Submit the operation again with its own command; `wait` only reads the same failure. |
| `workers_unavailable`, or a build failed with `build_unavailable` | LeanWarp can't start workers right now. Nothing was charged for a refused worker, and anything charged for a build's failed start is credited back automatically. Wait at least five minutes before running the command again. |
| A build failed with `build_interrupted` | Run the same `connect` command again with `--retry` added, keeping its `--base`, `--library` and `--no-mathlib`. It waits, within the connect timeout, for the stopped build's cleanup (`environments` shows its `phase` as `retiring` meanwhile). The build's charge is credited back automatically, once its billing settles, up to $20 per build, when LeanWarp restarted or its storage failed, a step of the build failed to start, or the build stopped before the project's own configuration or build began. A build stopped that early is usually not charged at all, so its credit is zero; anything it was charged is credited, within the same $20. Any other stop while the project's own build ran is charged, because it cannot be told apart from one the build caused; LeanWarp can review it on request. |
| `revision_conflict` from another machine | Decide with the other writer which files to keep. Then run `reconcile`: it adopts the workspace's revision and lists what the next sync uploads over theirs or deletes. Don't delete `.leanwarp/` to force it. |
| The key was rotated, or lacks a permission | Sign in with a key for the same account that has the permission, then run the command again. A running MCP server keeps the key it first used: restart it. `stop` works meanwhile. |
| `base.changed` or `changes.too_large` in a Lake project | A separate base (`--base NAME`) or a new one (`--new-base`, which replaces it for every folder using it) is charged from prepaid credit: ask the user first. See [The base](#the-base) for the steps, which differ for an `--ephemeral` workspace. |
| A plain-file project's toolchain changed, or it should switch between Mathlib and core Lean | `stop`, `disconnect`, then `doctor` and `connect`, with or without `--no-mathlib`. LeanWarp never infers the choice from imports, and results are not reused between the two. |
| `.leanwarp/session.json` is damaged | Keep it. It may record an unfinished request. |
| `workspace_gone` | The project's workspace was deleted, in the dashboard or from another machine. Run `disconnect`, which forgets it, then `connect`. |
| `leanwarp_budget_exceeded` or `leanwarp_insufficient_credit` | A money stop: never retry it as it is. `scope` (`account` or `workspace`) and `money_stop` say which limit stopped it, who changes it, what to do next and, in `now`, what it has available now. Keep finished results, report what was not checked, and run only that once the limit or the credit allows. Never switch keys or folders to continue. |

Submitting an operation is one request: changed files travel with the
operation. Every create, upload and submission is saved in `.leanwarp/` before it
is sent, so resending it after a lost response runs nothing twice while the service
keeps its replay record (see the first row above).

- If `recover` returns an `operation_id`, the operation was submitted. Wait for
  it.
- If it returns only a workspace and revision, the upload or creation finished.
  Run the intended command again.
- With nothing to recover, `recover` returns the same view as `status`.

A plain `stop` is sent once. If the reply is lost, run `status` to see which
generation is active. To retry a stop for a known generation, use
`stop --generation N` (or `generation=N` in Python and MCP).
A `stopping` reply confirms billing has ended for that generation. Cleanup
continues until the workspace reports `stopped`, often 10 to 30 seconds: an operation
sent meanwhile retries while cleanup finishes. See `timing.stop_wait_ms` for the
time spent waiting between attempts. If the last attempt returns `workspace_busy`
because the worker is still stopping, the CLI error includes `"reason": "worker_stopping"`.
A saved request stays available for recovery.

The project's connection lives in its `.leanwarp/` folder. A clone of the
project on another machine can create its own workspace with `connect`. Or it
can share one with `connect --workspace ID` (IDs from `workspaces`). Connecting
to an existing workspace takes its current files as the baseline, so the next
sync uploads only what differs and leaves files you don't have in place, as in a
partial checkout. The two copies then share one revision history, and `reconcile`
resolves a `revision_conflict` between them.

`disconnect` needs a confirmed `stop` and no queued or running operation.
`delete` refuses while work is queued or running. Deleting this project's own
workspace also disconnects the project and discards any request awaiting
`recover`. Run `export` first to keep its results. You can also stop or delete
a workspace in the dashboard.

## Credentials, credit and limits

`auth login` saves the key in `$XDG_CONFIG_HOME/leanwarp/credentials.json`
(normally `~/.config/leanwarp/credentials.json`), readable only by you.
`LEANWARP_API_KEY` takes precedence. The key decides which LeanWarp service is
used, so there is no URL to configure. `auth logout` forgets the saved key. To
disable the key, revoke it in the dashboard.

Workers are billed per second while they run, including idle time. `resources`
reports one published `worker`: its starting allocation, starting minute quote,
`usage_based`, startup credit hold and idle timeout. Its CPU is in physical cores,
two vCPUs each: `customer_cpu_cores` `"2"` is 2 physical cores (4 vCPUs). Its
`memory_request_mib` is the starting size: a usage-based worker's memory is sized to
its project's libraries, never below it, so a project with large libraries such as
Mathlib gets more. LeanWarp selects the
worker. Spending is limited as [Spending limits](#spending-limits) describes.
Existing workspaces keep their saved billing terms.

LeanWarp is in beta. For larger workers, higher limits or a custom
setup for your team, email contact@isagoge.in or tell us with `leanwarp feedback`.

While a worker runs, the service holds (reserves) credit. It returns the unused
part once shutdown and final usage are confirmed. A stopped workspace can keep
reserved credit until that billing cleanup finishes.

Time a worker spends starting is not charged; charging starts when it is ready.
When LeanWarp's own systems raise a failure (its storage, no capacity to start
a worker, or a LeanWarp update stopping the worker), that worker
time is credited back automatically at the worker's average charged rate, never
more than it charged and up to $20 per operation; `account` shows the total.
Other failures can be reviewed for a credit on request, and after an incident on
LeanWarp's side it credits affected accounts itself.

When `usage_based` is true, CPU and RAM charges rise independently above their
reserved baselines. The starting rate remains a paid minimum while the worker
runs, including idle time. When `usage_based` is false, the quoted minute rate applies for
the time the worker runs.

`connect` usually starts the project's worker without waiting for it, and the
first operation uses that worker; a first verification that needs a worker of its
own releases it and starts that one instead. When few workers can start at once,
`connect` leaves the worker `stopped` and says on stderr that your first command
starts it; so does any start that failed.
A worker is billed from when it is ready, even if no operation uses it. It stays
warm (running) between operations until the idle timeout, its maximum lifetime or
`stop`. With `LEANWARP_EARLY_START=off`, or when `CI` is set to anything but empty, `0` or `false` (ignoring case and spaces), `connect` starts no
worker and the first operation does. Closing the
SDK client only closes its HTTP connection. It does not stop the worker or
billing. `stop` discards in-memory state but keeps uploaded files and completed
results. The next operation starts a new worker without another upload; that worker
builds again the project files that changed since the base, as checks need them.

`account` reports `balance_microusd`, `reserved_microusd` and
`available_microusd` as strings ($1 = 1000000).

| Limit | Value |
| --- | --- |
| Base of a Lake project | 4,096 `.lean` files, 128 MiB in all, 8 MiB each, and 1.5 MiB for their list |
| Differences from the base, or plain files | 1,024 paths and 4 MiB as stored, including paths: stored as JSON text, where a line break or a quote takes two bytes. The SDK refuses more before sending anything, by the values `connect` and `status` last read from the service, so a raise needs no SDK update |
| Paths | UTF-8, up to 1,024 bytes, no backslash |
| Paths of checked files | Up to 240 characters of ASCII letters, digits and `_`; not under `Init`, `Lean`, `Lake`, `Std`, `Mathlib`, `Aesop`, `Batteries`, `Qq`, `ProofWidgets`, `ImportGraph`, `LeanSearchClient` or `Plausible` |
| One checked file | 8 MiB, as a file of a base; 1 MiB for `verify`, and for its challenge, which refuses a larger one with `resource_limit`. Lean's time limit usually binds first: 11,000 short theorems (1 MiB) take Lean about 100 seconds and 2 GiB on Lean 4.26, past the default 60. Give `check` or `check-files` a longer `--file-timeout` (up to 300), or split the file. A file Lean runs out of stack on, as with a deep recursion in `#eval`, is `resource_limit`, not retryable, and its message says what to change |
| Statement context | 128 KiB |
| A strict check's export | 256 MiB, counting the project's own files the checked file imports; its dependencies, such as Mathlib, do not count. A file past it is `infrastructure_failure` with `resource_limit`, not retryable: strict-check the files it imports instead |
| Inline wait | 0 to 40 seconds (`wait` and `--block` can wait longer) |
| Operation time limit | 1 to 1,800 seconds; see [Time limits](#time-limits) |
| Operation history | The newest 10,000 operations per workspace\* |
| File sync history | The newest 10,000 syncs per workspace\* |
| Stored results | 512 MiB per account, across workspaces\*. Each queued or running operation reserves its request and 1 MiB |
| Stored source | 64 MiB per account, across workspaces\*: the files workspaces hold (over a base, only their differences) and their recent sync records, not the base. When full, a sync is refused with `source_storage_limit_exceeded`, which waiting does not free: delete files or workspaces you no longer need |
| Workspaces | 100 per account\*, and 500 created an hour\*. A `connect` that would make one past the account's workspaces is refused before it uploads or builds anything |
| Environments | 100 per account; `environments` lists them, and deleting one in the dashboard deletes its workspaces too. An environment that has had no workspace for 7 days is deleted; connecting again rebuilds it. A stopped or disconnected workspace still keeps its environment. |
| Environment builds | A limited number at once per account (`build_limit`; for more, email contact@isagoge.in), each up to 3 hours. A build past 3 hours fails with `build_timeout`: build less at once, such as fewer `--library` targets |
| Path dependencies | 20,000 files and 512 MiB each, 8 MiB per file, after `.gitignore` and `.leanwarpignore` |
| Operation input | 128 KiB as JSON with non-ASCII characters escaped; 256 KiB of UTF-8 for `verify-batch` |
| Operation result | 1 MiB; a larger one fails with `result_too_large`: ask for less or split the work |
| Request body | 8 MiB; the SDK splits uploads and syncs to fit |
| Private repositories | 256 connected per account, from at most 8 GitHub accounts or organizations |
| Feedback | 60 requests an hour and 300 a day per account, repeats included. Of these, 20 an hour and 100 a day may be new reports. A summary of 8 to 200 characters, and up to 4,000 characters of details. Reports expire 180 days after their last repeat. At most 500 are kept per account, and they are deleted with their workspace |
| Active API keys | 100 per account\* |

\* The default. These limits are per account, and an account's own limits may be
higher. Email contact@isagoge.in to raise them. `status` reports the account's
history limits. The limits without \* are the same for every account.

History is a window, not a lifetime allowance. When a new operation or sync
would pass a history limit, LeanWarp removes finished operations and sync
records that finished more than an hour ago (a minute for an operation with
short retention), soonest removable first, but only if that makes enough room.
Otherwise nothing is removed, and the request reports the limit with HTTP
`429` and `Retry-After`, the seconds until room frees; the client resends after
it, within the call's deadline. LeanWarp never removes queued or running work, each workspace's newest
operation and sync, or your uploaded files.

Until history removes an operation, at least an hour after it finished (a day
for `check-files`, `verify-batch` and `analyze`, a minute for short retention), retrying its request with the same idempotency key returns
the original result. Later, a removed operation reads as `not_found`. For at
least 7 days, resubmitting it returns `operation_expired` without running it
again; after that, the same key can be accepted as new work.
Keep results you need with `export`. `status` reports `history_usage`: each
limit's `used` and `limit`.

To free storage sooner, delete a finished operation's result once you have read
it (`DELETE /operations/{id}`). Resubmitting that request returns
`operation_expired`; see the [HTTP
API](https://github.com/Isagoge-Labs/LeanWarp-SDK/blob/main/docs/http-api.md#releasing-results).

A search loop that submits many `check`, `inspect` or `try_tactics` operations
can skip the delete: submit them with `retention="short"` (`--retention short`
in the CLI, `retention` in MCP, `"retention": "short"` over HTTP). Each result is then eligible for removal about 60 seconds after it
finishes. That is not an erasure time: history removes results only when it
needs room, so a quiet workspace may keep one longer, and each workspace's newest
operation is kept. Until the result is removed, a resent request returns the
original; once it has been removed, `operation_expired`. Other kinds refuse
short retention.

Hidden directories, `.lake`, `node_modules`, symlinks and, outside a Lake project,
folders named `vendor` are never uploaded, and symlinked Lean
files are rejected. A Lake project's own `lakefile.lean` and its path dependencies
are part of its environment, never of the base or a sync. Uploading never runs Lake;
the environment is built on LeanWarp.

Patterns in the project's top-level `.gitignore` and `.leanwarpignore` exclude
files, using git's syntax. `.leanwarpignore` is read last. So it can exclude
something git tracks, such as an `archive/` folder, or re-include a file git
ignores with `!path`. A file inside an excluded directory can't be re-included.
`files` lists exactly what would upload. A file that changes while the project is
read is refused by name: run the command again.

### Spending limits

Every key, workspace and build of an account draws on one shared LeanWarp limit:
a total the account owner chooses in the dashboard, or Unlimited. An account that
has not chosen yet is Unlimited, and the dashboard asks the owner to choose. Only
the owner changes it; no API key can. It counts every charge since it was first
set, and what running workers and builds have reserved. A workspace can also have
its own limit, on its total spending, what its worker has reserved included; a
workspace without one draws on the shared limit alone. Credit is a limit too.

`leanwarp budget` (Python `ProjectSession.budget()`, MCP `budget`) shows, in
exact microdollars, what new work can still spend under each limit and in credit
(`available_microusd`; null for Unlimited), what each has charged (the shared
limit counts from its first total), who can change
each (`editable_by`), the least of them (`available_microusd` at the top, with
`limited_by`), what this workspace's worker needs to start
(`startup_hold_microusd`), what it needs left to keep running
(`final_hold_microusd`), and what work can spend of it before that worker stops
(`usable_microusd`; null when the hold is unknown). A worker keeps its hold, its next
few minutes at its highest rate, reserved while it runs. Near a limit it renews for
less, down to its last minute or so, and stops when a limit cannot cover even that,
so work stops less than `final_hold_microusd` short of any limit. What a
running worker holds already is out of `available_microusd`; under a workspace limit
`usable_microusd` counts it back, and without one it is not known, so `usable_microusd`
can then be less than a running worker can spend. `summary` says it in words: what is
held for the workspace's worker besides `available_microusd`, or, when no new worker can
start, how much more a start needs. A hold does not show that a worker runs: a stopped
worker's lasts until its charge settles. It is a snapshot as of `as_of`: it reserves nothing.
It works outside a project and while a build runs, and `--workspace ID` names
any workspace of the account.

A workspace limit is one of two kinds:

- **The owner's**, which only the account owner changes, in the dashboard:
  `leanwarp connect --max-spend 2` puts one on a new workspace (Python
  `max_spend_microusd=2_000_000` on `connect`, `create_workspace` and
  `create_workspace_for_project`; MCP `connect`, in the same units). A reconnect
  without `--max-spend` keeps the workspace's limit; one with it must match a
  limit the owner set.
- **An agent's**, a task limit: `leanwarp budget set 2` sets one on a workspace
  without a limit, or changes one an agent set; `leanwarp budget clear` removes
  it (Python `set_budget`, MCP `set_budget`). The SDK reads the current limit first,
  so use a general key with read, write and execute permissions. A key restricted
  to one workspace cannot edit limits. A
  limit can't be set below what the workspace has already committed: the
  refusal, `limit_below_committed`, gives the least it can be
  (`minimum_microusd`). An edit made on a stale read is refused with
  `limit_conflict`: read the budget again.

USD amounts allow up to six decimal places, without rounding, from zero to
$1,000,000. A limit of zero blocks new compute. A task limit sets nothing aside:
siblings share the shared limit, and an agent with the same key could change
another's task limit, so it is a plan, not a guarantee.

A limit change applies to future worker starts and to renewing the credit hold
while a worker runs. When a limit cannot cover even its final hold, the worker stops, and
an unfinished operation reports `leanwarp_budget_exceeded` with `scope`
`account` or `workspace` (or `leanwarp_insufficient_credit`). A batch
(`check-files`, `verify-batch`) keeps the entries it finished in its `result`,
the rest `not_checked`, and `check --all` counts them, checks no more batches,
and says why in `stopped`. Either says plainly in `stopped` which entries
finished and which were not checked; a batch stopped before any entry finished
keeps no `result` at all. `money_stop` says which limit stopped it, who changes
it and what to do next, and in `now` what that limit has available as of a read
right after the stop (`as_of`), with what the workspace's worker needs left to start
and how much more that is (`needed_microusd`, `shortfall_microusd`), and what it
needs to keep running, when known. Its `summary` says when what is left cannot be used
until the limit is raised. For a workspace's limit, `changed_by` is `owner` or `agent`
once that read says who set it, and `owner or agent` when it cannot.
That is now, not when the work was refused: a worker stopped since can have
freed room.

When what new work can spend is less than the worker's startup hold, `connect`
says so in `spending_note`. During strict checks and `check --all`, the CLI warns
on stderr once per worker start. A running worker already has its hold and
stops once less than its final hold is left. While something is held for this
workspace's worker under a workspace limit, the note says instead how much, and what a
running worker can still spend before it stops. Python reads it with
`ProjectSession.spending_note()`. `verify_many` writes the verdicts it kept and
stops; run it again with the same output once the limit or the credit allows,
and it sends only the rest.
