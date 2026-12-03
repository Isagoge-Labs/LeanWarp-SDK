# Changelog

Update an installed SDK with `leanwarp update`.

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
  (unpacking and checking the Lean libraries when a worker starts).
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
  set LeanWarp up from https://isagoge.in/leanwarp/skill.md.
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
