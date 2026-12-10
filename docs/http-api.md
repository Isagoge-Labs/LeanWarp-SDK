# HTTP API

The SDK handles uploads, revisions, retries and recovery for you, so most users
never call the API directly. Use it when you build your own client.

Base URL: `https://api.isagoge.in/v1/leanwarp`

Authenticate every request with an API key from the
[dashboard](https://isagoge.in/dashboard):

```http
Authorization: Bearer lw_live_…
```

## Workflow

1. `POST /environments` with your project's inputs finds or builds its
   environment: `lean_toolchain` (the text of `lean-toolchain`), `lakefile`
   (`name` and the SHA-256 of its bytes), `manifest` (the text of
   `lake-manifest.json`), optional `package_overrides`, per path dependency
   `path_trees` (its `dir` and the SHA-256 of its canonical file listing), and
   optional `libraries`: dependencies' libraries to build beside their default
   ones, each `package/Target` (`unknown_library` if Lake finds no such library).
   A Lake project also sends its base: `project` (`name`, from the manifest, and
   the SHA-256 of the project's file listing), `base` (a name of 1 to 64 letters,
   digits, `.`, `_` or `-`, usually `default`) and `base_action`: `reuse` the base
   there is, build the `first` if there is none, or build a `new` one. See
   [Bases](#bases). After a new base finishes building, repeat the same project inputs with
   `base_action: "reuse"` and `confirm_environment_id` set to the ID you polled. This
   checks that build’s recorded inputs without moving the name or starting another build.
   If the original selection’s response is lost, check the current base before choosing it again.
   Plain Lean files send `lean_toolchain`, with optional `"mathlib": false` for core Lean alone. A `409 upload_required` asks for the
   named files first: `POST /environment-uploads` with `{"blobs": {sha256:
   size}}` lists the ones missing, and `PUT
   /environment-uploads/{upload_id}/blobs/{sha256}` sends each. The reply is `200`
   when the environment is ready and `202` while it builds; poll its
   `poll_url`. `GET /versions` lists the supported Lean toolchains.
   Git dependencies are fetched at their pinned commit. A private one must be on
   GitHub and connected by a repository administrator in the dashboard. Missing
   or paused access can return `grant_required`. If the dashboard shows **Access
   paused**, the workspaces and their data are kept. Reconnect the repository
   through GitHub as an administrator to restore access. A confirmed removal or
   explicit disconnect deletes the environments that used the repository and
   their workspaces. Other private hosts return `private_host_unsupported`.
2. `POST /workspaces` with `{"environment_id": …}` creates a workspace at
   revision `0` in a ready environment. No worker (the server that runs Lean)
   starts. `POST /workspaces/{workspace_id}/start` starts one early, so the
   first shared check waits less. Send the workspace’s latest `updated_at` as
   `expected_updated_at`; a stale hint leaves the workspace as it is.
3. `PUT /workspaces/{workspace_id}/files` uploads `.lean` files and returns the
   new `revision`. A write or delete that the environment's build depends on, such
   as writing a file its lakefile read (or, over a base, deleting one), is refused
   with `409 sealed_configuration_path`.
   Over a base, send only what differs from it: `files` (each text), `delete_paths`
   (files of the base that are gone) and `restore_paths` (paths that are as the base
   has them again). Without a base, `delete_paths` removes files.
4. `POST /workspaces/{workspace_id}/operations` submits an operation against
   that revision. It returns `202 Accepted` with an `operation_id`.
5. `GET /operations/{operation_id}?wait_seconds=20` until `state` is
   `completed`, `failed` or `cancelled`. The server holds each read until the
   operation ends or `wait_seconds` (0 to 20) pass, so you don't need to poll
   quickly.
6. `POST /workspaces/{workspace_id}/stop` ends billing for the current workspace generation. A running worker returns `202` with `state: stopping`, its `generation`, and `charge_cutoff_at`. Poll the workspace until it is `stopped`. A workspace with nothing to clean up returns `200`.

Steps 3 to 5 can be one request: `POST /workspaces/{workspace_id}/run` takes the
files to upload, delete or restore (`files`, `delete_paths`, `restore_paths`) with the operation (`kind`,
`payload`, and optionally `resource_profile`, `timeout_seconds` and
`retention`). `timeout_seconds` limits running the operation; starting a worker
does not count against it (see below). It returns the new `revision` and the
`operation`. Add `?wait_seconds=20` to hold it until the operation ends. One
`Idempotency-Key` covers the upload and the operation; resending replays
whichever already happened. The upload's record can leave history before the
operation's, so a late resend can answer `revision_conflict` although the
operation ran: look for it in `GET /workspaces/{workspace_id}/operations` first. Use a new key for each different
request: the upload commits first, so files sent under a key already used for
another operation are committed before that conflict is reported. After a
rejected request, `GET /workspaces/{workspace_id}/files` shows whether the upload
was committed. Uploading needs write permission as well as execute. Without files
it only submits.

```sh
curl -s https://api.isagoge.in/v1/leanwarp/workspaces/$WORKSPACE/operations \
  -H "Authorization: Bearer $LEANWARP_API_KEY" \
  -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"kind": "check", "expected_revision": 1, "payload": {"file": "Main.lean"}}'
```

That is a strict check: it passes only without `sorry`, Lean errors or extra
axioms. Send `"strict": false` for a faster draft check while editing.

## Bases

A Lake project's base is its `.lean` files at one moment, uploaded once, built, and
never changed. Its listing is JSON without spaces, with sorted keys and every
character beyond ASCII escaped: `{"files":{"P.lean":["<sha256>",<size>]},"schema":1}`,
and a file `Δ.lean` is the key `"\u0394.lean"` (Python's `json.dumps(listing,
sort_keys=True, separators=(",", ":"))` writes these bytes). `base_sha256` is the
SHA-256 of those bytes. The listing leaves out the project's own `lakefile.lean` and
everything inside a path dependency, which are sent as the environment's inputs.
Upload the listing and the files it names the way `upload_required` asks, at most
4,096 digests in one `POST /environment-uploads`.

The environment names its `base` (`name`, `sha256`, `project`). Its `project` counts
the project's modules (`modules`), those built and kept for reuse (`built`), those
that compiled but are built again in each workspace because they read other files or
code the build made (`excluded`), and names the first that did not compile (`failed`).
`module_files` says which of the listing's files those modules are: one bit for each
path in sorted order, the first the highest bit of the first byte, in base64 (null
from an older build). `GET /environments/{environment_id}/base` returns the
listing: check its digest before you use it. A workspace's `files` then lists only
its differences, with `null` for a deleted file, beside `base_sha256`, and each
operation carries the `base_sha256` it ran on.

A base is at most 4,096 files, 128 MiB, 8 MiB each, with a listing of at most 1.5 MiB.
A workspace's differences are at most 1,024 paths and 4 MiB as stored JSON, and one
request names at most 2,048 paths.

In a Lake project, a `check` or `check_files` with `strict: false`, `inspect`,
`try_tactics`, `holes` and `proof_states` may
reuse an older build of an imported file that reads another file as text (such as
with `include_str`). A strict check, `verify_target` and every other operation never do.

Files that Lean reads while compiling, such as with `include_str`, are not
uploaded, so a check that needs one fails with a message saying so.

## Endpoints

| Method | Path | Permission | Purpose |
| --- | --- | --- | --- |
| `GET` | `/versions` | none | Supported Lean toolchains. A key is optional, but one you send must be valid. |
| `POST` | `/environment-uploads` | write | Name a project's input files by SHA-256 and size; the reply lists those the account does not hold. |
| `PUT` | `/environment-uploads/{upload_id}/blobs/{sha256}` | write | Send one named file; it is kept only if its bytes have that digest. |
| `POST` | `/environments` | write and execute | Find or build the environment for a project's inputs: `200` ready, `202` building. Equivalent submissions share one build. |
| `GET` | `/environments`, `/environments/{environment_id}` | read | Your environments: state, build phase, dependencies and any error with its file or package. |
| `GET` | `/environments/{environment_id}/base` | read | The listing of the environment's base. |
| `POST` | `/environments/{environment_id}/retry`, `/cancel` | write and execute; write or execute | Retry a failed or cancelled build, or cancel one, naming its current `attempt_id`. |
| `DELETE` | `/environments/{environment_id}?expected_workspaces=N` | write | Delete an environment and every workspace that uses it. Name the `affected_workspaces` it showed; a different count answers `409 preview_changed` with the current one. `202` with the deletion. |
| `GET` | `/deletions/{deletion_id}` | read | A deletion's state, until `completed`: every workspace, stored file and unreferenced upload it covers is gone. |
| `GET` | `/resources` | read | Published worker resources and billing metadata. |
| `GET` | `/account` | read | Balance, reserved and available credit, and credit returned after LeanWarp's own failures, in microdollars. |
| `POST` | `/workspaces` | write | Create a workspace. |
| `GET` | `/workspaces` | read | List the workspaces your key can see. |
| `GET` | `/workspaces/{workspace_id}` | read | A workspace's state and current revision, and its `check_identity`: an opaque name for what a strict check there depends on besides the project's files, `null` while it cannot run. A finished operation's `check_identity` is the one its worker named; a client may reuse a strict result only while the two are the same. |
| `GET` | `/workspaces/{workspace_id}/files` | read | The current revision and each file's SHA-256, without contents. Over a base, only the differences, `null` for a deleted file, and `base_sha256`. |
| `PUT` | `/workspaces/{workspace_id}/files` | write | Upload, delete or restore files. Returns the new revision. |
| `POST` | `/workspaces/{workspace_id}/operations` | execute | Submit an operation. See [Operations](#operations). |
| `POST` | `/workspaces/{workspace_id}/run` | execute, and write to upload | Upload files and submit an operation on the new revision. `?wait_seconds=N` waits up to 20 seconds for it to end. |
| `GET` | `/workspaces/{workspace_id}/operations` | read | Stored operations with results, newest first. See below. |
| `GET` | `/workspaces/{workspace_id}/usage` | read | Each history limit's `used` and the account's `limit`. |
| `GET` | `/operations/{operation_id}` | read | An operation's state and result. `?wait_seconds=N` waits up to 20 seconds for it to end. |
| `GET` | `/operations?ids=A,B,…` | read | Up to 100 operations at once. `&wait_seconds=N` returns as soon as any of them ends, waiting up to 20 seconds. See [Waiting on many operations](#waiting-on-many-operations). |
| `POST` | `/operations/{operation_id}/cancel` | execute | Ask to cancel, then poll until it ends. |
| `DELETE` | `/operations/{operation_id}` | write or execute | Delete a finished operation's stored request and result. See [Releasing results](#releasing-results). |
| `POST` | `/workspaces/{workspace_id}/start` | execute | Send `{"expected_updated_at": "…"}` using the workspace timestamp to start its worker without waiting. Returns `202` with the workspace. If its `state` is still `stopped`, no worker was started, and the first operation starts one. If a worker is already starting or running, nothing changes. Uploads and operations are accepted while the worker starts. A first verification that needs a worker of its own stops the unused worker before starting its own. It stops after the same idle time as any worker. |
| `POST` | `/workspaces/{workspace_id}/stop` | write or execute | End billing and request cleanup. An optional `generation` query parameter scopes a retry to the generation from the first answer. A retry returns the saved close even if new work has queued, and answers `409 generation_superseded` once a newer worker has replaced that generation. Disconnect sends `require_idle=true` to check for active work on that generation. Files are kept. |
| `DELETE` | `/workspaces/{workspace_id}` | write | Delete a workspace. |
| `POST` | `/feedback` | any | Report a problem with LeanWarp itself. See [Feedback](#feedback). |

A key can be limited to one workspace. It then sees only that workspace: another
workspace's operations answer `not_found` to it.

Each operation records which key submitted it. In the dashboard, the account's key
list shows each key's `last_used_at`, recorded to the hour, and
`GET /account/key-usage?hours=N` (signed-in account, 1 to 2,160 hours, default 24)
returns each key's `operations` submitted and the `worker_seconds` they held a
worker over the last `N` hours. Per-key use is kept for 90 days, even after the
operations themselves are deleted.

The environment list is paged, oldest first. It takes `limit` (1 to 100,
default 50) and returns `{"environments": […]}`. To read the next page, pass the
last environment's `created_at` as `after_created_at` and its `environment_id`
as `after_id`; send both or neither. A page with fewer than `limit` environments
is the last.

The operation list takes `limit` (1 to 25, default 25) and `cursor`. It returns
`{"operations": […], "next_cursor": …}`. To read the next, older page, pass
`next_cursor` back unchanged. It is `null` after the last page. A page can hold
fewer than `limit` operations, to keep the response near a 1 MiB UTF-8 target.
A nonempty page always includes its first operation, even if that operation
exceeds the target. Legal pages stay below the SDK's 2 MiB response limit.
LeanWarp keeps only a window of finished history, so export results you need.

## Operations

Each operation reads the revision named by `expected_revision` and never changes
its files. `file` is a `.lean` path relative to the project. Lines and columns
start at 1, and columns count characters (Unicode code points).

| `kind` | `payload` |
| --- | --- |
| `check` | `file`, `strict` (default `true`; `false` is a draft check, in which `sorry` is only a warning). Lean has 60 seconds of its own work on the file, as a `check_files` entry has by default: a file that needs more is `timeout`, with `failure.retryable` false; use `check_files` with a longer `timeout`. |
| `inspect` | `file`, `line`, `column`. Select a proof hole or a tactic in a proof. |
| `try_tactics` | `file`, `line`, `column`, `tactics` (1 to 32), `timeout_ms` per tactic (default 30000). Near the operation's limit, tactics tried together share the time left, and those with no time left are listed in `skipped`. |
| `verify_target` | `file`, `candidate_declaration`, `target_statement`, `target_context` (it may import only the environment's packages, never the workspace's modules), `execution_mode` (`reusable` or `fresh`), `timeout` seconds (1 to 300, default 300). |
| `holes` | `file`, `goals` (default `true`: bounded goals for the first 16 unfinished or unknown placeholders). |
| `proof_states` | `file`, `cursor` (default 0: the page's first tactic), `max_bytes` (4096 to 524288, default 262144). One page of every tactic Lean ran in the file, from the revision's checked elaboration. |
| `suggest` | `file`, `line`, `column`. Optional `tactics` (1 to 32) to use instead of LeanWarp's portfolio, and `timeout_ms` per tactic (learned budgets by default; up to 30 seconds for `exact?`, `apply?` and `rw?`). Near the operation's limit, tactics tried together share the time left. |
| `extract_decls` | `file`. |
| `sorry2lemma` | `file`, `max_extractions` (1 to 256, default 64), optional `name_prefix`, `strict_final_check` (default `false`). In the result `operation_timed_out` says whether the operation's time ran out, perhaps only in the last check. Targets not tried are `skipped`; one skipped because it cannot be lifted says why in `skip_reason`, as does a `have2lemma` target; a target that time stopped says what ran out in `timed_out` (`file` or `operation`). In this and the three kinds below, a result too large to return leaves out skipped entries of `targets`, counted in `targets_omitted`; `skipped` still counts all. Except for `repair_proofs`, `timed_out` on the result itself is `file` when one check of the whole file took too long: no targets were found and `status` is `failed`. For `sorry2lemma`, `status` is `extracted` only if `final_check` and, if requested, `strict_final_check` each ended `ok`, `error` or `rejected`; if one did not and at least one target was extracted, it is `partial`. |
| `have2lemma` | `file`, `max_extractions` (1 to 256, default 64), optional `name_prefix`. Its result reports time as that of `sorry2lemma` does, and time that ran out during the audit as `repair_proofs` does. |
| `simplify_proofs` | `file`. Optional `tactics` (1 to 32, without `sorry` or `admit`) instead of LeanWarp's default list, `timeout_ms` per attempt (1 to 60000; without it each tactic has its own budget, from 50 ms for `rfl` to 2 seconds for `aesop`, `grind` and `nlinarith`), which counts only while Lean is on the theorem the attempt changes, plus time for the rest of that theorem, `max_simplifications` (1 to 256, default 16), `min_reduction_bytes` (default 1). |
| `repair_proofs` | `file`. Optional `tactics` (1 to 32, without `sorry` or `admit`) instead of LeanWarp's default list, `timeout_ms` per attempt (1 to 60000; without it each tactic has its own budget, as for `simplify_proofs`), `max_repairs` (1 to 256, default 16). The operation attempts repairs within its time budget and repair limit; remaining holes can be `skipped`. Each theorem it edits must end complete. An edit that fails LeanWarp's audit is left out: its target is `rejected` with `reason` and, if one decided it, `blocked_by`; the rest is audited again before it is returned. If the whole result is `rejected`, every target that had an edit is `rejected` too, and the `reason` is on the result. The results of both list each target's `attempts` with the `timeout_ms` each had and, when time ran out, what did (`timed_out`: `declaration`, `file` or `operation`); `operation_timed_out` says whether the operation's time ran out. If that was during the attempts, edits found by then are returned only if a check of the whole file passes; during the audit, `status` is `rejected` with reason `recheck_incomplete`, the targets say what was tried, and no file is returned. |
| `check_files` | `files` (1 to 64 distinct paths), `strict` (default `true`), optional `timeout` seconds of each file's own Lean work (default 60): loading any imports not already loaded and checking the file. Waiting for a worker and LeanWarp's re-check of a strict file (its export of what Lean accepted, then the checker) count only against the operation's time limit, except in a file using `native_decide` (see below). It must fit the operation's budget for its entries (see below). |
| `verify_batch` | `codes`: 1 to 64 objects `{"custom_id", "proof"}`. Each `custom_id` is unique and 1 to 128 characters, without control characters. Proofs must not be blank. The payload is at most 256 KiB of UTF-8. Also `strict` (default `true`) and optional `timeout` seconds of each proof's own Lean work (default 60), as for `check_files`; for a code with a `target`, of its whole check. It must fit the operation's budget for its entries (see below). The proofs run in the workspace's environment. They may import its packages, such as Mathlib, but not the workspace's own modules. Such a proof is refused without running: `status` `rejected`, `failure.kind` `policy`, `error.code` `unsupported_import`. A code may add `target`: `{"context", "statement", "declaration"}` (see below). |

Any `payload` may also carry `lean_options`, an object of Lean options applied as
a lakefile's `leanOptions` would be, such as `{"maxSynthPendingDepth": 3}`. Options
that could weaken checking are refused.

An operation's `timeout_seconds` limits execution to 1–1,800 seconds, every
account's operation time limit; a longer one is refused. A strict check's re-check
counts against it, so the SDK's CLI, MCP server and `ProjectSession` ask for 1,800
for every strict check whose caller names no limit (see its
[time limits](../src/leanwarp_cloud/skills/leanwarp/references/usage.md#time-limits)).
Lean works for all of it but the last second (a tenth of a limit under ten
seconds). Settling the result is allowed 4 seconds beyond the limit. When a
`check_files` or `verify_batch` reply has not arrived by then, one more read of
up to 5 seconds recovers the entries it finished: together these bound how long
an operation can run and recover past its limit. The default
depends on the operation. For example, `check` and `inspect` default to 120 seconds,
`suggest`, `simplify_proofs`, `repair_proofs`, `check_files` and
`verify_batch` to 600, and `verify_target` to its `timeout` plus 30.
For `try_tactics` with N submitted tactics the default in seconds is
`min(600, max(120, 30 + ceil((N × timeout_ms + 100) / 1000)))`.
A per-tactic timeout above 60,000 ms is capped at 60,000 ms before calculating
the default limit or running a race. Each trial reports its `effective_timeout_ms`.
An explicit limit shorter than the sum scales the per-tactic budgets down.
Whitespace-equivalent tactics share a trial and each input position receives its
outcome. When the remaining time cannot fund a race, every input appears in
`skipped` with reason `operation_budget_exhausted`. A zero-duration engine
timeout appears in `results`.

Inspection returns `selected_hole` or `selected_tactic` and one complete list
in `goal_contexts`. With `goal_status: no_goals` Lean observed an empty tactic
state. With `omitted`, `context_omitted.goal_contexts` counts the hidden goals.
Both have public `status: unavailable`. A usable observation has
`status: metadata_only`, `observation_only: true` and `retained_proof_state: false`.
An unknown draft hole may recover goals by capture, with `observation_only: false`.

Every stage shares that one limit: preparing the file's local imports,
capturing its proof state, checking it and running tactic trials. A check or
verification whose Lean run reaches it returns a `timeout` non-verdict, retryable
with more time, and so does one that reaches it while its imports are still being
prepared, unless that import build cannot be stopped in time: then the operation
fails with `operation_timeout`. A batch keeps the entries it finished (see below).
Otherwise the operation fails with `operation_timeout`. A rewrite (`sorry2lemma`,
`have2lemma`, `simplify_proofs`, `repair_proofs`) that LeanWarp answered in time
completes instead, with `operation_timed_out: true` and the targets it tried, or
`status: rejected` with reason `recheck_incomplete` when its audit ran out.

Starting a worker does not count against `timeout_seconds`, so a file gets the
same limit on a warm worker as on a cold one. A start has its own limits. It
fails with `capacity_unavailable` if no capacity frees up in time, and with
`worker_start_timeout` if the worker takes too long to start. If LeanWarp's
storage is briefly unavailable while a worker starts, the operation fails with
`worker_start_unavailable`. All three failures are retryable, and nothing ran. If
one keeps happening, email contact@isagoge.in.
Uploading files counts against neither limit.

`suggest`, `check_files` and `verify_batch` start new work until the operation's
limit; their default `timeout_seconds` is 600. Any sources they do not reach are
`not_checked`.

Sources that share the same imports run together on one worker, so results keep
your order but the order they ran in may differ. Cancelling either operation keeps
the entries that finished: `state` is `cancelled`, `result` holds them, and the
rest are `not_checked`. A batch still running when its `timeout_seconds` expires
keeps them the same way, with `state` `completed`. When its reply is missing, the
finished entries are read once more (up to 5 seconds, after the 4-second
settlement): recovered entries are published as above and the worker is
retired (the next operation starts a new one); if that read fails too, the
operation fails with `operation_timeout`.
A batch that a spending cap or a lack of credit stops while it runs keeps the
entries it finished too: `state` is `failed`, `error_code` is
`leanwarp_budget_exceeded` or `leanwarp_insufficient_credit`, and `result` holds
them, if it finished any.
Where it is known, `execution.stopped_by` says what stopped the batch: `caller` (a
request to cancel it) or `time_limit`. Every entry the time limit cut off or
never reached is `not_checked` with `failure.kind` `time_limit` and `retryable:
true`; one a cancellation left `not_checked` has no `failure`. Every cancelled operation that had started
keeps the `execution` and `timing` recorded before it stopped; one that is not a
batch has no `result`.

`native_decide` runs in its own fresh Lean process, so a source that uses it
loads its imports again, and in a strict check exports what Lean accepted,
within its `timeout`. Allow for that when setting one.

Each entry is promised its `timeout`, or 60 seconds without one. A `timeout`
larger than the operation's budget for its entries (`timeout_seconds` less 31
seconds, about half of a limit under a minute, and at most 300) is refused at
submission, so with the default `timeout_seconds` of 600 an entry can have up to
300 seconds. An entry that had its whole budget and did not finish is `timeout`.
One that started with less, because the batch's time ran short, and did not finish
is `not_checked`, not `timeout`: retry it on its own. An entry on the default 60
seconds under a shorter `timeout_seconds` can come back `not_checked` this way,
with `failure.kind` `time_limit`.

An entry's `elapsed_ms` is its whole run after the wait for a worker. An entry
that ran has `timing`, in milliseconds, with the parts the engine timed: `wait_ms`
(waiting for a worker), `elaboration_ms` (Lean loading the imports and checking
the source: what `timeout` bounds), `imports_ms` (the part of `elaboration_ms`
spent loading imports; a worker loads them before the batch's first entry, so it
is usually 0) and, when LeanWarp re-checked a strict entry, `export_ms` (exporting
what Lean accepted) and `checker_ms` (the checker). Waiting and the re-check count
only against the operation's time limit: one it stops is `not_checked` with
`failure.kind` `time_limit`. So a `timeout` entry's `elaboration_ms` shows Lean
using its time, and a `time_limit` entry's parts show where the operation's time
went. An entry with a `target` (see below) is the exception: its `timeout` covers
its fixed-target work, LeanWarp's re-check included. Its waits to be admitted (for
a worker, the target elaborator or the checker) count only against the operation's
time limit, and its `elapsed_ms` includes them, so it can exceed the `timeout`.

### Binding a proof to its statement

Without a `target`, a `verify_batch` entry's `ok` means this source compiles, its
declarations pass Lean's kernel, and it uses no axiom beyond `propext`,
`Classical.choice` and `Quot.sound`. It does not mean the source proves what you
meant: `theorem x : True := trivial` is `ok`. To fix the statement, add
`target`: `context` (the imports and definitions the statement needs, such as
`import Mathlib`; only the environment's packages), `statement` (a closed Lean
`Prop`) and `declaration` (the theorem the proof introduces). The entry is then
checked as `verify_target` would check it, and an accepted entry carries the
checker's `receipt`. A refused one is `rejected` with `failure.kind`
`target_mismatch`, `declaration_missing`, and so on. `target` requires
`"strict": true`; a draft batch with one is refused at submission. The context
and statement count toward the 256 KiB payload.

```json
{"custom_id": "p1", "proof": "theorem t (n : Nat) : n + 0 = n := rfl",
 "target": {"context": "", "statement": "∀ n : Nat, n + 0 = n", "declaration": "t"}}
```

### Releasing results

Stored results count against the account's storage limit until history makes
room for them, an hour after they finish (a day for `check_files` and
`verify_batch`). A client that keeps its own copy can
release them sooner: read the result, then `DELETE /operations/{operation_id}`.
That deletes the finished operation's request and result at once and answers
`204`; repeating it also answers `204`. A queued or running operation is refused
with `operation_active`; cancel it or wait. Reading an operation never deletes it.

Resubmitting a deleted request with the same `Idempotency-Key` answers
`operation_expired` and does not run it again.

A `check`, `inspect` or `try_tactics` can instead ask for short retention: send
`"retention": "short"` with the operation. Its result is then eligible for
removal about 60 seconds after it finishes, instead of an hour, so a search loop
stays within its limits without a `DELETE` for each result. This is not an
erasure time: history removes results only when it needs room, so a quiet
workspace may keep one longer, and each workspace's newest operation is always
kept. Until it is removed, resending the request returns the original result;
afterwards it answers `operation_expired`, as a deleted one does. Other kinds
refuse `"short"` with `invalid_request`. The default is `"standard"`.

### Waiting on many operations

`GET /operations?ids=A,B,…&wait_seconds=N` names up to 100 operations and holds the
request until any of them ends, or `N` seconds pass. The reply is
`{"operations": […], "unread": […]}`, in the order you listed them. A pending
operation appears without its result; a finished one in full, as
`GET /operations/{operation_id}` returns it. To keep the response near 1 MiB,
finished operations that do not fit are listed by ID in `unread` instead: read
each with its own `GET`; so are finished operations not yet read when the wait's
`N` seconds are up, as the wait never holds the request longer. If storage cannot
answer even the first read in time, the reply is `503`
`persistence_request_unavailable`; retry it. An operation your
key cannot see, or whose result was already deleted, is left out.

### Applying an edit

A completed `suggest` with `status` `closed` returns `patch`. To apply it,
replace the UTF-8 bytes from `start_utf8_offset` to `end_utf8_offset` with
`replacement`. A `sorry2lemma`, `have2lemma`, `simplify_proofs` or
`repair_proofs` with `source_changed` returns the whole `transformed_source`.
The last three return it only once LeanWarp's audit has accepted the rewritten
file. If the audit rejects it, the response gives the reason and marks the
proposed edits as rejected. It returns zero accepted edits and no replacements.
When only some edits of `simplify_proofs` or `repair_proofs` fail it, those alone
are left out and the rest is returned.
To apply an accepted edit:

1. Check that your copy of the file hashes to `source_sha256`. If it doesn't,
   don't apply the result.
2. Check that the result hashes to `patched_source_sha256` or
   `transformed_source_sha256`.
3. Upload it with `PUT /files`, with `expected_revision` set to the operation's
   revision.

A `409` revision conflict means the workspace changed meanwhile, so rerun
the operation. The Python SDK's `leanwarp_cloud.edits.edited_source` performs
these checks.

## Worker resources and billing

LeanWarp selects the published worker when you create a workspace. Set
`max_spend_microusd` to limit its total spending, or change the cap in the
dashboard. Existing workspaces, and identical retries of a creation request,
keep their saved billing terms.

For example, `{"environment_id": "…", "max_spend_microusd": 2000000}` creates a
workspace capped at $2, including reserved credit. The cap is an integer from
zero to 1,000,000,000,000 microdollars, or `null` for no workspace cap.

`GET /resources` returns `resources`, one row per published worker, with its
`billing`, CPU and memory values, `hold_microusd` and minute price
(`minute_microusd`, or `minimum_minute_microusd` and `maximum_minute_microusd`
for usage-based billing), plus `default_resource_profile` and `idle_seconds`.
The CLI and MCP `resources` command reports the default one as `worker`: its
`starting_minute_microusd`, `usage_based`, `hold_microusd` and resource limits,
plus `idle_seconds`. CPU and memory values describe the worker’s allocated resources
and limits. Charges are billed by the second. One dollar is 1,000,000 microdollars.

When `usage_based` is true, the worker's reserved memory is sized to your
project's libraries, from `memory_request_mib` up to `maximum_memory_request_mib`,
and CPU and RAM charges rise independently above their reserved baselines. The
starting rate is the smallest reservation's; your project's reservation remains a
paid minimum while the worker runs, including idle time. When
`usage_based` is false, the starting minute quote is the fixed rate for the time
the worker runs.

Stop the worker yourself when you finish. Disconnecting HTTP does not stop
billing. Stopping discards in-memory state but keeps uploaded files and
completed results. The next operation rebuilds the worker. Unused reserved
credit is released after shutdown and final usage are confirmed.

## Feedback

`POST /feedback` sends the LeanWarp team a report about the service itself. It
needs an `Idempotency-Key` and accepts a key with any permission. It is free and
starts no worker:

```json
{
  "kind": "bug",
  "severity": "worked_around",
  "summary": "inspect returned goal_status unavailable inside a by block",
  "details": "What you did, what you expected and what happened.",
  "workspace_id": "…",
  "operation_id": "…"
}
```

`kind` is `bug`, `missing_feature`, `confusing_result`, `docs`, `performance` or
`other`. `severity` is `blocking`, `worked_around` or `minor` (the default). The
summary is one line of 8 to 200 characters. `details` holds up to 4,000.

Name the workspace and operation the report is about instead of quoting source.
A workspace or operation your account does not hold is dropped. A key limited to
one workspace always reports about that workspace.

The reply is `201` with `feedback_id`, `duplicate` and `occurrences`. The same
kind and summary within a day counts as another occurrence of the first report.
Resending a request with the same `Idempotency-Key` within a day returns its
first reply and counts nothing again.

An account can send 60 feedback requests an hour and 300 a day, repeats and
refused reports included. Of these, 20 an hour and 100 a day may be new reports.
Beyond that, the reply is `feedback_limit_exceeded`. A request the API rejects
before it reaches storage, such as a malformed body, stores nothing and is not
counted. A report expires 180 days after its last repeat and is not shown after
that. An account keeps at most 500. Deleting a workspace deletes the reports
about it. Deleting reports never resets these limits. The SDK sends a report
once and never retries it.

## Writes are safe to retry

Creating a workspace, uploading files and submitting operations require an
`Idempotency-Key` header of 8 to 200 printable ASCII characters. Resending the
same request with the same key returns the original result instead of acting
twice. Use a new key for each new request.

LeanWarp keeps a window of finished history, not all of it (see
[limits](../src/leanwarp_cloud/skills/leanwarp/references/usage.md#credentials-credit-and-limits)).
A replay returns the original result while it is stored. Unless you explicitly
delete it, history keeps a finished result for at least an hour (a day for
`check_files` and `verify_batch`), or a minute with
[short retention](#releasing-results). After deletion or removal by history,
replaying the submission returns `operation_expired` for at least 7 days.
After that, the same key can be accepted as a new request and run again: before
resending an older request, look for its result in
`GET /workspaces/{workspace_id}/operations`.
Reading the removed operation returns `not_found`. `retention` is part of the
request: leaving it out is the same as `"standard"`, and resending a key with a
different `retention` is an `idempotency_conflict`.

Creating a workspace replays this way until 7 days after the workspace is
deleted; after that, the same key creates a new workspace.

Stop, cancel and delete requests need no idempotency key. To retry a stop,
specify the original workspace generation. A stop without a generation acts on
the current worker, which may have changed since the first request.
A repeated workspace delete answers
`not_found`, so after a lost response treat that as deleted. A repeated result
delete answers `204`.

Uploads and submissions also carry `expected_revision`, the revision you last
saw. If someone else changed the workspace since then, the request fails with
`revision_conflict` instead of overwriting their work.

## Errors

A rejected request has this shape:

```json
{"error": {"code": "revision_conflict", "message": "The workspace changed since your last sync, …"}}
```

`code` is stable, so branch on it. `message` explains what happened and what to
do next. It may change. Common codes:

| Code | Status | Meaning |
| --- | --- | --- |
| `authentication_required` | 401 | Missing, invalid, expired or revoked key. |
| `leanwarp_key_scope_denied` | 403 | The key lacks the permission, or is limited to another workspace. |
| `invalid_request` | 422 | The body doesn't match the API. The message names the field. |
| `invalid_cursor` | 422 | The page cursor was altered. Pass `next_cursor` unchanged. |
| `unsupported_toolchain` | 422 | LeanWarp doesn't serve this Lean version, or serves it without Mathlib for plain files. `GET /versions` lists the served versions and their Mathlib commits; plain files on a version without Mathlib need `"mathlib": false`. |
| `invalid_project_input` | 422 | A project file LeanWarp reads is not valid; `file` and `package` name it. |
| `environment_not_ready` | 409 | The environment is still building, failed or was cancelled. |
| `environment_reconnect_required` | 409 | The workspace's environment was built for an earlier LeanWarp release; stop, disconnect, then connect with the original options. The new build uses prepaid credit. |
| `project_builds_unavailable` | 503 | The project needs a build, and builds are not available yet. Plain Lean files still run. |
| `upload_required` | 409 | Send project input hashes and sizes to `POST /environment-uploads`, then upload the missing blobs it lists using `PUT`. |
| `base_missing` | 404 | The account has no base of this name for the project, and `base_action` is `reuse`. Building one (`base_action: "first"`) is charged from prepaid credit. |
| `base_changed` | 409 | The dependencies, configuration or files the build read differ from the base's; `changed` names them. Bases are found by `project.name`, so the base may be another project's of that name. Nothing was built. Another `base` name with `base_action: "first"` builds a separate base; `base_action: "new"` replaces this one for every client that uses it. Both are charged from prepaid credit; send the same `libraries` list as in the original request. |
| `base_too_large`, `changes_too_large` | 413 | Over a limit: `measure`, `limit` and `value`. |
| `inputs_required` | 409 | Submit again with `inputs` for the listed paths outside the project. |
| `private_host_unsupported` | 422 | A Git dependency is pinned by SSH on a host other than GitHub; private repositories are reached only on GitHub. Use a public HTTPS URL, or move it to GitHub. |
| `grant_required` | 409 | A private GitHub dependency needs access, connected or reconnected in the dashboard. |
| `preview_changed` | 409 | The deletion would now affect a different number of workspaces; `affected_workspaces` is the current one. |
| `project_data_erasing` | 409 | Your project data is being erased; nothing new can be added until that completes. |
| `revision_conflict` | 409 | `expected_revision` is out of date. |
| `workspace_busy` | 409 or 503 | Another operation is running in the workspace (`reason`: `operation_active`, 409). With 503, `Retry-After` and `reason` `worker_starting` or `worker_stopping`, its worker is starting, or stopping as it is for some seconds after a stop: retry then. |
| `sealed_configuration_path` | 409 | The upload writes or deletes a path the environment's build depends on (`path`), such as writing a file the lakefile read when the environment was built, or, over a base, deleting one. Leave that path out of `files` and `delete_paths`. With the SDK, a new file can go in `.leanwarpignore`, but a file the base holds must be put back as the base has it, with no ignore rule for it, since ignoring it can send a deletion. To change the file, connect the changed project with `base_action: "new"` and the original `libraries` list. |
| `idempotency_conflict` | 409 | The `Idempotency-Key` was used for a different request. |
| `operation_expired` | 409 | The request already ran and its result is no longer stored. It was not run again. |
| `operation_active` | 409 | The operation has not finished, so its result cannot be deleted yet. |
| `operation_limit_exceeded` | 429 | The workspace stores the account's limit of operations (10,000 by default). |
| `operation_storage_limit_exceeded` | 429 | Stored results, and the space held for queued and running operations, reached the account's limit (512 MiB by default). |
| `source_history_limit_exceeded` | 429 | The workspace reached the account's sync limit (10,000 by default) within the last hour, or stored source reached the account's limit (64 MiB by default). |
| `workspace_creation_limit_exceeded` | 429 | The account created its limit of workspaces within the last hour (500 by default). |

The four limits above free with time, so they answer `429` with `Retry-After`:
the seconds until enough records that count can be removed, an hour after each
finished (a day for a batch) or a minute for short retention, at most an hour (or the whole hour-long window when
nothing is waiting to leave it; for storage held only by running operations, 30
seconds). Deleting results you have read frees operation history and storage at
once. Stored source frees only when you delete files or workspaces, so waiting
does not help that case. An account's limits can be
raised; email contact@isagoge.in.

A failed build's `error` is shown with its environment (`GET /environments/{id}`
answers `200`). It can carry `grant_required` or `private_host_unsupported` when
a dependency turns out to be private only while the build fetches it.
`stored_file_missing` means LeanWarp lost a file it held: retry with the files
uploaded again (`leanwarp connect --retry` does both). `configuration_not_reproducible`
means a worker cannot load the project the same way from its configuration and
the project's files the lakefile read, for example because the lakefile reads
files outside the project when Lake loads it. A project with both `lakefile.lean`
and `lakefile.toml` uses `lakefile.lean`, as Lake does. Other build errors, each
with a message saying what to do: `dependency_fetch_failed` and
`dependency_build_failed` (check the pin, or that it builds locally),
`unknown_library` (a `libraries` entry Lake does not find), `seed_incompatible`
(a public Mathlib package built with other options), `input_unanswered` (no
connected client answered the files the build asked for), `insufficient_credit`,
`build_interrupted` and `build_unavailable` (retry), and `build_timeout` and
`build_resources_exhausted` (email contact@isagoge.in for a larger build).

A build that LeanWarp interrupted is not charged: when LeanWarp restarted or its
storage failed, a step of the build failed to start, or the build stopped before
the project's own configuration or build began, the time every part of that build was charged is credited back
automatically, once its billing settles, up to $20 per build. A build stopped
before its first billing settlement, about a minute after it started, is usually
not charged at all, so its credit is zero. Any other stop
while the project's own build runs is charged, because it cannot be told
apart from one the build caused; contact LeanWarp to have one reviewed. These
credits are part of `infrastructure_credit_microusd`.

## Results and failed operations

An accepted operation runs after the request returns. When it ends in state
`failed`, it carries an `error_code`, an `error_message` and `retryable`: true
when LeanWarp, not the work, stopped it, so the same request may succeed if
submitted again (null for an operation that did not fail). For example:

- `leanwarp_insufficient_credit` means there wasn't enough credit to start or
  renew a worker.
- `leanwarp_budget_exceeded` means the workspace reached its spending cap, which
  counts what it spent and the hold a starting or running worker reserves.

A credit hold that can't be renewed can stop an operation that is already running. The
failure keeps the financial reason.

Worker time lost to a failure LeanWarp's own systems raise (its storage being
unavailable, no capacity to start a worker, or a LeanWarp update stopping the
worker) is credited back automatically, once the worker's billing settles: the
time at that worker's average charged rate (its charge divided by its charged
time), never more than the worker charged, and up to $20 per operation. Other
failures, such as a worker that exits, stops responding or is stopped because its
credit hold lapsed, are not credited automatically; contact LeanWarp to have one
reviewed. After an incident on LeanWarp's side, LeanWarp credits the affected
accounts itself. `GET /account` reports the automatic
credits as `infrastructure_credit_microusd`. Time a worker spends starting is
never charged; charging starts when it is ready.

A `completed` operation can still report a failed check or a rejected proof, so
read `result.result.status`. Every verification result (a `check`, each
`check_files` and `verify_batch` entry, a `verify_target`) has one of six:

| `status` | Verdict? | Meaning |
| --- | --- | --- |
| `ok` | yes | Accepted. Strict: by the checker, which re-checks every declaration with Lean's kernel. Draft: Lean elaborated it. |
| `error` | yes | Lean reported errors; `diagnostics` are Lean's. |
| `rejected` | yes | Elaborated but refused; `failure.kind` says why. |
| `timeout` | no | It had its whole requested time and did not finish. `diagnostics` keep what Lean printed before then, when Lean returned it. |
| `infrastructure_failure` | no | LeanWarp could not complete the check, or Lean stopped reading the source before its end (`incomplete_reading`). |
| `not_checked` | no | Never started, or started with less than its requested time and did not finish. |

`rejected`, `timeout` and `infrastructure_failure` carry `failure: {kind,
retryable, message}`, and so does a `not_checked` result the operation's time
limit cut off or never reached (`time_limit`, retryable). Rejection kinds:
`axioms`, `kernel`, `policy`, `target_mismatch`, `declaration_missing`,
`target_elaboration`, `candidate_elaboration`. Non-verdict kinds: `timeout`,
`memory_limit`, `resource_limit`, `incomplete_reading`, `internal` and
`time_limit`. A non-verdict says nothing
about the proof: retry it when `retryable` is true; do not change the proof
because of it. The exception is `incomplete_reading`: Lean stopped reading the
source before its end (for example at `#exit`, or an `import` after the header),
so the rest was never checked; not retryable: change the source.
Lean's own limits are verdicts, since the same source always gives the same
answer: exceeding `maxHeartbeats` or `maxRecDepth` is `error` for a proof and
`rejected` with `target_elaboration` for a target. Only wall-clock time, memory,
native stack depth, a lost process and a source Lean did not read to its end are
non-verdicts.

A strict check audits the axioms of every declaration, each `example` included.
An `axioms` rejection's `failure.message` ends with LeanWarp's reason
(`LeanWarp reported: …`), cut to 2,000 characters. A file whose expected error
leaves a `sorry` in an `example`, such as a `#guard_msgs` test of an elaboration
error, cannot pass a strict check. It passes a draft check (`"strict": false`),
as it passes `lake build`.

A batch's `status` is `ok` when every entry is, `failed` when at least one was
refused (`error` or `rejected`), and otherwise `incomplete`. `passed`, `failed`
(`error` and `rejected` only), `timed_out`, `infrastructure_failures` and
`not_checked` count every entry exactly once. In `check_files`, if several
files need the same local imports and building them fails, the file that tried
the build reports its error. Files skipped because of that earlier error report
`not_checked` with the import diagnostics. A new batch retries the build.

A verification passed only when its status is `ok` and its receipt's `policy`
is `fixed_target_kernel_check_v3` or `fixed_target_kernel_check_v2`.

`result` holds the receipt's `operation_id`, `revision` and `generation`, and
`build`: the `bundle_id`, `engine_commit` and `environment_id` of the build that
produced it. The operation's `build` field names the same build as soon as the
operation is dispatched to a worker, while it runs, and is `null` until then. An
operation that was interrupted and rerun names the worker that reran it. A
workspace's `environment_id` names its environment. After a build update, the next
operation starts a new worker. LeanWarp never rebuilds the environment on its own;
an update that needs a new build answers `environment_reconnect_required`. The
operation's own fields are under `result.result`, and the
[reference](../src/leanwarp_cloud/skills/leanwarp/references/usage.md#results)
lists them. Completed operations also have `execution`, which says which worker
ran them and what was reused, and `timing`, with `queued_ms`, `worker_ms`,
`upload_ms` and `run_ms`. On terminal operations, `timing.total_ms` measures
elapsed service time from enqueue until completion, failure, or cancellation,
including time spent in earlier attempts after recovery. `execution.worker` is
`warm` when a worker that was already running ran it, `temporary` when a worker of
its own ran it and stopped afterwards (`execution_mode` `fresh`), and `started`
when a worker was started for the operation, or when it waited for the worker that
connecting started (that wait is then in `queued_ms`). When a worker was started
for the operation, `worker_ms` has parts, and may also include other work:
`start_wait_ms` (waiting for capacity to start one, after the wait in
`queued_ms`), `create_ms` (creating it) and `ready_ms` (waiting for it to answer).
The worker also reports its own measures of its start: `isolation_ms` (its whole
setup before the project, including unpacking and checking the Lean libraries),
`library_ms` (the part of `isolation_ms` spent unpacking and checking the Lean
libraries), `project_ms` (preparing the project) and `engine_start_ms` (starting
the Lean engine, which first loads Mathlib where the environment holds it,
including any start again without it after a failed load; a first strict check of
exactly `import Mathlib` then need not load it). It times these itself, so they
can overlap `create_ms` and need not add up to `ready_ms`. A start that ran out of
time (`worker_start_timeout`) keeps how far it got: `port_ms` (part of `ready_ms`:
until the worker first answered, once it had unpacked its libraries and set its
limits; absent if it never did), and `isolation_ms` and `library_ms` once it
reported them. Parts of `run_ms` appear when they were timed: `local_imports_ms`
(building the project's own imported files; it counts against the operation's
`timeout_seconds`), with `local_imports_modules` (how many of the project's own
modules that covered) and `local_imports_rebuilt` (how many of them Lean built
rather than reuse), `elaboration_ms` (checks: importing
and checking the file), with `imports_ms` (loading the imports, such as Mathlib)
inside it for draft and strict checks when measured (zero is a measurement),
`export_ms` and `checker_ms` (LeanWarp's independent re-check of a strict check:
exporting what Lean accepted, then the checker), `proof_state_ms` and `tactics_ms`
(tactic trials: capturing the proof state, then running the tactics). After
dispatch recovery, `queued_ms` is absent rather than an estimate of earlier
attempts. Clients should tolerate absent timing.

A service update can interrupt an operation that is running. Most finish during
the update. Others continue or restart on a new worker automatically, so a result
can take several minutes longer; after repeated interruptions the operation fails
with `recovery_limit_exceeded` and you can retry it. A warm worker keeps running
through an update. A completed operation that was interrupted has
`execution.restarted`: `count`, and `reason` `release` (an update moved it) or
`worker_lost` (its worker or server stopped responding).

A failure to prepare dependencies is also a completed receipt, for any operation
kind, with `diagnostics_complete: false`. A local import that fails to build is
`status: error` with Lean's errors. One that stopped without them (a time
limit, the memory limit, a cancellation) is, for `check`, `verify_target` and
each `check_files` entry, the non-verdict it was (`timeout` or
`infrastructure_failure`), except that a `check_files` entry whose imports ran
out of time is `not_checked`; other kinds report `status: error` with its
`error.code`. It contains no successful tactic trials.

Held operation reads count against the API's per-account and overall request
limits. A busy service returns HTTP 503 with `Retry-After`. If a proxy cannot
hold the connection, the SDK falls back to ordinary polling, within the original
wait deadline.

## SDK releases

Every response under `/v1/leanwarp` carries `LeanWarp-SDK-Latest` and
`LeanWarp-SDK-Minimum`: the newest SDK release, and the oldest one the service
accepts. A request that would start work (creating a workspace, uploading or
submitting) is refused with `426` and `sdk_upgrade_required` when its
`User-Agent` is the SDK's (`leanwarp-sdk/VERSION (cli|mcp|python)`) and older
than the minimum. Reads, cancelling, stopping and deleting are always served, so
an outdated SDK can still collect results and stop billing. Other clients are
never refused for their version.

When a rise in the minimum is scheduled, every response to an SDK older than the
latest release also carries `LeanWarp-SDK-Sunset`: the date it takes effect, such
as `2026-12-01`. The Python library warns once with a `DeprecationWarning`, and the
CLI and MCP report it as `update_available.sunset`.
