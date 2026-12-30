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
   A request that will be followed by `POST /workspaces` in the environment sends
   `"new_workspace": true`: a build is then refused with `workspace_limit_exceeded`
   before anything is uploaded or built while the account holds as many workspaces as
   it may. Every build is likewise refused first with `environment_limit_exceeded`
   (100 environments per account) or `build_limit` (too many building at once).
   An environment that has had no workspace for 7 days is deleted; connecting again rebuilds it. A stopped or disconnected workspace still keeps its environment.
   Plain Lean files send `lean_toolchain`, with optional `"mathlib": false` for core Lean alone. A `409 upload_required` asks for the
   named files first: `POST /environment-uploads` with `{"blobs": {sha256:
   size}}` lists the ones missing, and `PUT
   /environment-uploads/{upload_id}/blobs` sends them, up to 64 files and 8 MiB in a
   request. Its body is, for each file, a line with the file's SHA-256, a space and its
   size in bytes, then exactly those bytes. The reply is `200`
   when the environment is ready and `202` while it builds; poll its
   `poll_url` and answer any `input_requests` it lists (see
   [A build's reads](#a-builds-reads)). `GET /versions` lists the supported Lean toolchains.
   Git dependencies are fetched at their pinned commit. A private one must be on
   GitHub and connected by a repository administrator in the dashboard. Missing
   or paused access can return `grant_required`. If the dashboard shows **Access
   paused**, the workspaces and their data are kept. Reconnect the repository
   through GitHub as an administrator to restore access. Disconnecting the
   repository, removing LeanWarp's access to it on GitHub, or suspending or
   uninstalling the LeanWarp GitHub App deletes the environments built with that
   repository and the workspaces that use them. Other private hosts return
   `private_host_unsupported`.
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

## A build's reads

A Lake project's build can read files it was not sent, such as one its lakefile
reads outside the project. While an environment is `building`, its view (the reply to
`POST /environments`, or its `poll_url`) lists those paths, relative to the project,
in `input_requests`, with the `input_token` they are asked under. Answer them with
`POST /environments/{environment_id}/inputs`:

```json
{"attempt_id": "<the view's attempt_id>", "request_token": "<its input_token>",
 "answers": {"../shared": {"kind": "directory", "entries": [["config.json", "file"]]},
             "../shared/config.json": {"kind": "file", "sha256": "<hex>", "size": 120},
             "../shared/local.json": {"kind": "absent"}}}
```

- Answer only paths the view lists (others are `422 invalid_request`), at most 64 in
  a request. A `file` answer names
  the file's SHA-256 and size: upload its bytes first, as in step 1, or the answer is
  refused with `409 upload_required`. A `directory` answer lists up to 256 entries,
  sorted by name, each `file`, `directory` or `other`; `absent` says nothing is there.
- The reply is the environment again, `202` with the reads still pending while it builds.
  The first answer to a path stands, so resending the same answers is safe.
- `409 stale_attempt` means the build has moved on, to a new attempt, a new
  `input_token` or an end. Read the environment again and answer what it lists now.
- Keep polling and answering until the environment is `ready`, `failed` or
  `cancelled`. Reads left unanswered for about 10 minutes fail the build with
  `input_unanswered`.

A path never climbs more than eight folders out of the project and never names the
project's `.lake` folder or a credential location such as `.git`, `.ssh` or `.aws`.
Answer only files you mean to share: the SDK answers a path outside the project only
below a path dependency or a folder the project's `.leanwarpread` names, and never
through a link. To refuse a read, cancel the build. A `409 inputs_required` is a
different case: a submission gets it before anything is built, when a matching
build recorded such reads, and sends `POST /environments` again with `inputs`, the
same answers keyed by path, for the listed paths.

## Bases

A Lake project's base is its `.lean` files at one moment, uploaded once, built, and
never changed. Its listing is JSON without spaces, with sorted keys and every
character beyond ASCII escaped: `{"files":{"P.lean":["<sha256>",<size>]},"schema":1}`,
and a file `Δ.lean` is the key `"\u0394.lean"` (Python's `json.dumps(listing,
sort_keys=True, separators=(",", ":"))` writes these bytes). `base_sha256` is the
SHA-256 of those bytes. The listing leaves out the project's own `lakefile.lean` and
everything inside a path dependency, which are sent as the environment's inputs.
Upload the listing and the files it names the way `upload_required` asks, at most
4,096 digests and 512 MiB in one `POST /environment-uploads`.

The environment names its `base` (`name`, `sha256`, `project`). Its `project` counts
the project's modules (`modules`), those built and kept for reuse (`built`), those
that compiled with dependencies the base could not track (`excluded`), and those that
looked at other project files during compilation (`readers`). The reader count
includes modules kept for reuse. `failed` names the first 20 that did not compile.
`module_files` says which of the listing's files those modules are: one bit for each
path in sorted order, the first the highest bit of the first byte, in base64 (null
from an older build). Where some failed, `built_files` says, in the same form, which
of them were built and kept (otherwise null). `GET /environments/{environment_id}/base` returns the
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
uploaded, so a check that needs one fails with a message saying so. The
[reference](../src/leanwarp_cloud/skills/leanwarp/references/usage.md#the-base)
says which imports a strict check builds again after an edit; `verify_target`
follows its rule for `verify`.

## Endpoints

| Method | Path | Permission | Purpose |
| --- | --- | --- | --- |
| `GET` | `/versions` | none | Supported Lean toolchains. A key is optional, but one you send must be valid. |
| `POST` | `/environment-uploads` | write | Name a project's input files by SHA-256 and size; the reply lists those the account does not hold. |
| `PUT` | `/environment-uploads/{upload_id}/blobs` | write | Send up to 64 named files. They are kept only if every file's bytes have its digest. |
| `POST` | `/environments` | write and execute | Find or build the environment for a project's inputs: `200` ready, `202` building. Equivalent submissions share one build. |
| `GET` | `/environments`, `/environments/{environment_id}` | read | Your environments: state, build phase, dependencies and any error with its file or package. |
| `GET` | `/environments/{environment_id}/base` | read | The listing of the environment's base. |
| `POST` | `/environments/{environment_id}/inputs` | write and execute | Answer the `input_requests` of a building environment, naming its `attempt_id` and `input_token`. See [A build's reads](#a-builds-reads). |
| `POST` | `/environments/{environment_id}/retry`, `/cancel` | write and execute; write or execute | Retry a failed or cancelled build, or cancel one, naming its current `attempt_id`. |
| `DELETE` | `/environments/{environment_id}?expected_workspaces=N` | write | Delete an environment and every workspace that uses it. Name the `affected_workspaces` it showed; a different count answers `409 preview_changed` with the current one. `202` with the deletion. |
| `GET` | `/deletions/{deletion_id}` | read | A deletion's state, until `completed`: every workspace, stored file and unreferenced upload it covers is gone. |
| `GET` | `/resources` | read | Published worker resources and billing metadata. |
| `GET` | `/account` | read | Balance, reserved and available credit, and credit returned after LeanWarp's own failures, in microdollars. |
| `POST` | `/workspaces` | write | Create a workspace. |
| `GET` | `/workspaces` | read | List the workspaces your key can see. |
| `GET` | `/workspaces/{workspace_id}` | read | A workspace's state and current revision, and its `check_identity`: an opaque name for what a strict check there depends on besides the project's files, `null` while it cannot run. Over a project base, `source_dirs` names the directories below the project that its libraries name modules from (Lake's `srcDir`), other than its own folder (`null` when there are none): an operation may also name a file below one by a Lean module path from there, such as `vendor/arm-64/Arm/Decode.lean` for module `Arm.Decode`. A finished operation's `check_identity` is the one its worker named; a client may reuse a strict result only while the two are the same. With `?check_inputs=true`, an account-wide key can also get `check_inputs` for a runnable project base. It contains the build report (`project`), `base_sha256`, the `files` changes as below at this revision and optional `source_reads`. This maps each reader's source path to the other source paths it probed, including absent files. A missing map with a positive reader count means the dependencies are unknown. With `?capacity_note=true`, `capacity_note` is a sentence for the user when the project's libraries are so large that checks that run at the same time may take longer than usual, and some may be retried; it is `null` otherwise, and until a worker has measured the libraries. `change_limits` is what the workspace may hold over its base, in the measures of `changes_too_large`: `paths`, deleted ones included, and `bytes` as stored. |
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
| `DELETE` | `/workspaces/{workspace_id}` | write | Delete a workspace. Optional `generation` and `revision` query parameters delete it only while it is still at them; a workspace started, synced or given work since is kept and the delete answers `409 workspace_changed`. |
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
| `check` | `file`, `strict` (default `true`; `false` is a draft check, in which `sorry` is only a warning). Optional `timeout`: the seconds of Lean's own work the file may take (1 to 300, default 60), as for a `check_files` entry; a file that needs more is `timeout`, with `failure.retryable` false. A draft check may set `through`, `"edit"` or a line number, to stop after one command (see [Checking through one command](#checking-through-one-command)). A strict check may set `recheck_libraries: true` to re-check, with Lean's kernel, what the file uses of the libraries the environment's build compiled instead of trusting them; with `strict: false` the request is invalid. |
| `inspect` | `file`, `line`, `column`. Select a proof hole or a tactic in a proof. |
| `try_tactics` | `file`, `line`, `column`, `tactics` (1 to 32), `timeout_ms` per tactic (default 30000). Near the operation's limit, tactics tried together share the time left, and those with no time left are listed in `skipped`. With `goals: true`, each result says what the tactic leaves (see [Tactics with their goals](#tactics-with-their-goals)). |
| `verify_target` | `file`, `candidate_declaration`, `target_statement`, `target_context` (imports of the environment's packages, such as Mathlib or a library the project depends on, and definitions supplied directly, never the workspace's modules; the checker re-checks what the statement and the proof use of packages built for the account, and an accepted receipt names them in `account_packages`, each with `name`, `kind` (`git` with `url` and `commit`, or `path`; nothing shows its compiled files match that commit) and `statement` (`true` when the context reaches it, `false` when only the proof does); a worker that can't re-check them answers `rejected` with `failure.kind` `unchecked_packages`; the receipt also has `library_set_sha256`, the sealed set's SHA-256, and the engine's `checker_trusted_base`), `execution_mode` (`reusable` or `fresh`), `timeout` seconds of the engine's work, re-check included (1 to 300; by default 300, or under a `timeout_seconds` over 331 that limit less 31). |
| `holes` | `file`, `goals` (default `true`: bounded goals for the first 16 unfinished or unknown placeholders). Optional `at`, 1 to 8 `{"line", "column"}`: `holes` then lists only the holes there, in that order and each with its goals, under the position as `at`; a position in no hole has `unavailable`, which says why. The counts are still the file's. |
| `proof_states` | `file`, `cursor` (default 0: the page's first tactic), `max_bytes` (4096 to 524288, default 262144). One page of every tactic Lean ran in the file, from the revision's checked elaboration. |
| `suggest` | `file`, `line`, `column`. Optional `tactics` (1 to 32) to use instead of LeanWarp's portfolio, and `timeout_ms` per tactic (5 seconds by default, and 30 for `exact?`, `apply?` and `rw?`). A `not_closed` result names in `timed_out_tactics` the tactics that ran out of time: they may still close the hole, so try them again with a longer `timeout_ms` (at most 60,000). `not_checked` means that no tactic could be tried, and `failure` says why. |
| `extract_decls` | `file`. Optional `names` (1 to 32 exact names, as Lean prints them) lists only those declarations, each with `dependency_evidence`, and adds `axiom_audits` (see [Declarations by name](#declarations-by-name)). |
| `sorry2lemma` | `file`, `max_extractions` (1 to 256, default 64), optional `name_prefix`, `strict_final_check` (default `false`). In the result `operation_timed_out` says whether the operation's time ran out, perhaps only in the last check. Targets not tried are `skipped`; one skipped because it cannot be lifted says why in `skip_reason`, as does a `have2lemma` target; a target that time stopped says what ran out in `timed_out` (`file` or `operation`). In this and the three kinds below, a result too large to return leaves out skipped entries of `targets`, counted in `targets_omitted`; `skipped` still counts all. Except for `repair_proofs`, `timed_out` on the result itself is `file` when one check of the whole file took too long: no targets were found and `status` is `failed`. For `sorry2lemma`, `status` is `extracted` only if `final_check` and, if requested, `strict_final_check` each ended `ok`, `error` or `rejected`; if one did not and at least one target was extracted, it is `partial`. A strict final check takes libraries the environment built as built, as a strict check does: when it is `ok`, `trusted_packages` names those the file's imports reach. |
| `have2lemma` | `file`, `max_extractions` (1 to 256, default 64), optional `name_prefix`. Its result reports time as that of `sorry2lemma` does, and time that ran out during the audit as `repair_proofs` does. |
| `simplify_proofs` | `file`. Optional `tactics` (1 to 32, without `sorry` or `admit`) instead of LeanWarp's default list, `timeout_ms` per attempt (1 to 60000; without it each tactic has its own budget, from 50 ms for `rfl` to 2 seconds for `aesop`, `grind` and `nlinarith`), which counts only while Lean is on the theorem the attempt changes, plus time for the rest of that theorem, `max_simplifications` (1 to 256, default 16), `min_reduction_bytes` (default 1). |
| `repair_proofs` | `file`. Optional `tactics` (1 to 32, without `sorry` or `admit`) instead of LeanWarp's default list, `timeout_ms` per attempt (1 to 60000; without it each tactic has its own budget, as for `simplify_proofs`), `max_repairs` (1 to 256, default 16). The operation attempts repairs within its time budget and repair limit; remaining holes can be `skipped`. Each theorem it edits must end complete. An edit that fails LeanWarp's audit is left out: its target is `rejected` with `reason` and, if one decided it, `blocked_by`; the rest is audited again before it is returned. If the whole result is `rejected`, every target that had an edit is `rejected` too, and the `reason` is on the result. The results of both list each target's `attempts` with the `timeout_ms` each had, the `elapsed_ms` its check of the whole file took (or, where LeanWarp settled the attempt by trying the tactic in its theorem alone, the tactic's own time) and, when time ran out, what did (`timed_out`: `declaration`, `file` or `operation`); `operation_timed_out` says whether the operation's time ran out. If that was during the attempts, edits found by then are returned only if a check of the whole file passes; during the audit, `status` is `rejected` with reason `recheck_incomplete`, the targets say what was tried, and no file is returned. |
| `check_files` | `files` (1 to 64 distinct paths), `strict` (default `true`), optional `timeout` seconds of each file's own Lean work (default 60): loading any imports not already loaded and checking the file. Waiting for a worker and LeanWarp's re-check of a strict file (its export of what Lean accepted, then the checker) count only against the operation's time limit, except in a file using `native_decide` (see below). It must fit the operation's budget for its entries (see below). Optional `recheck_libraries`, as for `check`. |
| `verify_batch` | `codes`: 1 to 64 objects `{"custom_id", "proof"}`. Each `custom_id` is unique and 1 to 128 characters, without control characters. Proofs must not be blank. The payload is at most 256 KiB of UTF-8. Also `strict` (default `true`) and optional `timeout` seconds of each proof's own Lean work (default 60), as for `check_files`; for a code with a `target`, of its whole check. It must fit the operation's budget for its entries (see below). The proofs run in the workspace's environment. They may import its packages, such as Mathlib, but not the workspace's own modules. Such a proof is refused without running: `status` `rejected`, `failure.kind` `policy`, `error.code` `unsupported_import`. A code may add `target`: `{"context", "statement", "declaration"}` (see below). Optional `recheck_libraries`, as for `check`, for the codes without a `target`: one with a `target` re-checks what it uses already. |
| `analyze` | `analyzer` (`{"file": …}`, or `{"builtin": "exports"}`), `modules` and optional `imports` (1 to 64 and up to 64 module names, each exact or `Prefix.*`), optional `timeout` seconds for each module (1 to 300, default 60). To continue, `identity` with `after`, or with `only`: up to 1,000 names to run again. See [Analyses](#analyses). |

Any `payload` may also carry `lean_options`, an object of Lean options applied as
a lakefile's `leanOptions` would be, such as `{"maxSynthPendingDepth": 3}`. Options
that could weaken checking are refused. They apply to every file of the
operation: the SDK's CLI, MCP server and `ProjectSession` send those of the
library that holds the file, and an operation for each set of options. Where a
library sets `warningAsError`, the SDK in the folder that submitted a check fails a
file Lean accepted with a warning (`rejected`, `failure.kind` `warning_as_error`);
the stored result, as this API returns it, keeps Lean's `ok`.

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
depends on the operation. For example, `check` and `inspect` default to 120 seconds
(a `check` with a `timeout` over 60, to twice that),
`suggest`, `simplify_proofs`, `repair_proofs`, `check_files`,
`verify_batch` and `analyze` to 600, and `verify_target` to its `timeout` plus 30.
For `try_tactics` with N submitted tactics the default in seconds is
`min(600, max(120, 30 + ceil((N × timeout_ms + 1000) / 1000)))`.
A per-tactic timeout above 60,000 ms is capped at 60,000 ms before calculating
the default limit or running a race. Each trial reports its `effective_timeout_ms`.
An explicit limit shorter than the sum scales the per-tactic budgets down.
Whitespace-equivalent tactics share a trial and each input position receives its
outcome. When the remaining time cannot fund a race, every input appears in
`skipped` with reason `operation_budget_exhausted`. A tactic with no answer when
the race's time ran out, because its turn had not come or a tactic did not stop, is in
`results` as a `timeout` with `elapsed_ms` 0.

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
`worker_start_unavailable`, and if LeanWarp can't start workers at all for now, with
`workers_unavailable`. All four failures are retryable, and nothing ran; wait at
least five minutes after a `workers_unavailable`, as its `Retry-After` says. If one
keeps happening, email contact@isagoge.in.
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
A batch that a spending limit or a lack of credit stops while it runs keeps the
entries it finished too: `state` is `failed`, `error_code` is
`leanwarp_budget_exceeded` (with `error_scope`) or `leanwarp_insufficient_credit`,
and `result` holds them, if it finished any.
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

### Checking through one command

A draft `check` with `through` answers without elaborating the rest of the file.
`"edit"` stops after the command (a theorem, a `def`, an `open`) that changed since Lean
last read the file that far: after several changes, the lowest one in the file. When the
worker holds no earlier check, the whole file is checked. A number stops after the command
that line is in.

```json
{"kind": "check", "expected_revision": 8,
 "payload": {"file": "Main.lean", "strict": false, "through": "edit"}}
```

Unless the last of them ends the file, its `status` is `partial`, whatever the commands
say: no verdict on the file, and nothing to retry. `diagnostics` are all that Lean says of the commands from the top of the
file to there, so no error among them means that those compile.
`coverage` says which they are:

- `commands` and `through_line`: how many commands it covers, and the last line of them.
- `reused_commands`, and `elaborated` with `from_line`, `to_line` and `commands`: which of
  them an earlier check had done, and which ran now.
- `not_checked_from_line`: where the unchecked rest of the file starts.
- `edited` and `elaborated_besides_edit`, with `"edit"`: the lines of the changed command,
  and how many other commands had to run too, as after several changes.
- `complete`: `true` when nothing is left. The result is then that of a whole draft check.

When this revision already had a whole draft check, the result is that one's, without
`coverage`.

A command that does not parse is covered with the next one, and a file with CRLF line
ends is always checked whole. The next draft check continues from there.

### Tactics with their goals

`try_tactics` with `goals: true` checks the draft through the declaration that holds
the hole, then tries each tactic in the hole's place there. The file is not edited, no
tactic sees another, and nothing after that declaration runs. Each of `results`, in the
order given, has `tactic`, `elapsed_ms`, `diagnostics` and a `state`:

- `closed`: the tactic closes this hole. Write its `replacement` over the hole's range (at a
  term, that is the tactic in `by`) and check the file: this is no verdict, and says
  nothing of other `sorry`s. If the declaration has other goals open, `goals` lists them,
  `goals_beside` counts them, and Lean's `unsolved goals` error for them is in
  `diagnostics`: they are other holes', not this one's.
- `open`: the tactic ran, and `goals` (each `target` and `hypotheses`) are left. Goals of
  the declaration that are not this hole's come last, and `goals_beside` counts them.
  `goal_count` counts them all, and `goals_omitted` those too large to list. With a
  `reason`, nothing of this hole's goal is left, but the rest of the declaration decides
  whether that holds: write the tactic in (at a term, in `by`) and check the file. Goals
  beside are only those of the hole's own tactic block: at a `?_` in a term, as in
  `refine ⟨?_, ?_⟩`, the tactic runs in a `by` of its own, so only this hole's are listed.
- `failed`: the declaration has an error with it (`diagnostics`), or it adds a `sorry` or
  another way to admit a goal (`reason`). Write `?_` in a tactic for a part to come back
  to, and its goal is listed.
- `timed_out`: it ran out of its `timeout_ms`, which says nothing about the tactic.
- `unavailable`: no answer for this tactic; `reason` says why.

`hole` gives the hole's place and its goals before any tactic, `coverage` the commands
checked, and `file_errors` the errors they already have. If no tactic could be tried,
the result has `unavailable`, the reason, and no `results`: it never means that no goal
is left. Its `status` is then `error`, or that of a check that ended there, with its `failure`. A
position in no hole fails as without `goals`: `error.code` `cursor_outside_proof`. No tactic can be tried this way in a file
with CRLF line ends: convert it to LF, or leave `goals` out. `live_document_lost: true`
says that a tactic did not stop or left work running: the answer stands, and the next
operation on the file starts it over.

### Binding a proof to its statement

Without a `target`, a strict `verify_batch` entry's `ok` means this source
compiles, its declarations pass Lean's kernel, and it uses no axiom beyond
`propext`, `Classical.choice` and `Quot.sound`; a draft entry's (`"strict": false`)
means only that Lean found no errors, and it may use `sorry`. Neither means the
source proves what you meant: `theorem x : True := trivial` is `ok`. To fix the statement, add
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

### Analyses

`analyze` runs a Lean program over modules of the workspace's environment and
returns its records, never a verdict. The
[reference](../src/leanwarp_cloud/skills/leanwarp/references/usage.md#analyze) says
how to write one. An answer is a page:

```json
{"status": "partial", "identity": "3f9a1c20…", "modules_total": 412,
 "modules_finished": 380, "modules_failed": 1, "next": "MyProject.Bad",
 "modules": [{"module": "MyProject.Algebra", "status": "ok", "ms": 84, "records": 61},
             {"module": "MyProject.Bad", "status": "timeout", "ms": 60000, "records": 0,
              "message": "…"}],
 "records_gzip": "H4sIA…", "log": "", "metrics": {"load_ms": 5400}}
```

- `metrics` times the analysis itself. Building the project's modules before it is in
  the operation's `timing`: `local_imports_ms` and `local_imports_rebuilt`.
- `modules` are this page's, in order. `records_gzip` is the base64 of gzipped JSON
  lines, `{"module": …, "record": …}`: as many for each module, in the same order,
  as its `records`. A module whose `status` is not `ok` has none.
- `partial`: send the same request with this `identity` and `next` as `after`.
  Modules finished beyond the page are kept on the worker for it. `complete`:
  nothing remains. Read each module's `status`: some may have failed.
- `only` runs the modules named again. If they take more than one page, send the
  names that are left.
- `failed`: nothing ran, and `error` has a `kind` and a `message`. With
  `analysis_changed`, a source the analysis reads is not what it was when `identity`
  was given; the answer has the new `identity`: start without `after`.

An analysis that is cancelled, or stopped by its time limit, a spending limit or a
lack of credit, returns the page it has if its worker can still give it. One whose
time ends before it has a module to return fails with `operation_timeout`. Once
its worker has said so, `execution.modules` tells how far an analysis that runs, or
failed, is: `total`, `finished`, `failed`, and `lost`, the modules that had finished
and ended with their worker before they were returned.
LeanWarp doesn't start an analysis again by itself: continue it after the last module
you have.

### Releasing results

Stored results count against the account's storage limit until history makes
room for them, an hour after they finish (a day for `check_files`,
`verify_batch` and `analyze`). A client that keeps its own copy can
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

LeanWarp selects the published worker when you create a workspace. Existing
workspaces, and identical retries of a creation request, keep their saved billing
terms.

Every key, workspace and build of an account draws on one shared spending limit,
which the account owner sets in the dashboard, or Unlimited. No key changes it.
A workspace can have a limit of its own as well:

- `max_spend_microusd` on creation sets the owner's limit, which only the owner
  changes, in the dashboard. For example, `{"environment_id": "…",
  "max_spend_microusd": 2000000}` creates a workspace limited to $2 in total,
  reserved credit included.
- `PUT /workspaces/{workspace_id}/budget` with `{"expected_limit_microusd": …,
  "limit_microusd": …}` sets, changes or clears (`null`) a task limit: on a
  workspace without a limit, or one a key set this way. It needs a general key
  with the `write` and `execute` scopes. A limit the owner set is refused with
  `403` `limit_protected`; one changed since `expected_limit_microusd` was read
  with `409` `limit_conflict`; one below what the workspace has committed with
  `409` `limit_below_committed`, whose `minimum_microusd` is the least it can be.

Limits are integers from zero to 1,000,000,000,000 microdollars, or `null` for
none.

`GET /budget[?workspace_id=…]` (any key with `read`; a workspace key names only
its own workspace) returns what new work can still commit, as of `as_of`, and
reserves nothing: `account` (`chosen`, `limit_microusd` or null for Unlimited,
`since`, `charged_microusd` since then, zero before a first total,
`available_microusd` or null, and `editable_by` `owner`), `credit`
(`available_microusd`), and the named `workspace` (`limit_microusd`, `charged_microusd`, `available_microusd`, `editable_by`
`owner` or `agent`, and `startup_hold_microusd`, what its worker reserves to
start), or null. Amounts are microdollar strings, limits integers. The
`PUT` returns the same.

`GET /resources` returns `resources`, one row per published worker, with its
`billing`, starting allocation of CPU and memory, `hold_microusd` and minute price
(`minute_microusd`, or the starting price `minimum_minute_microusd` for
usage-based billing), plus `default_resource_profile` and `idle_seconds`.
CPU is counted in physical cores (`cpu_request_cores`, `customer_cpu_cores`): one core is
two vCPUs, so `"2"` is 2 physical cores (4 vCPUs).
CLI and MCP `resources` show the default worker as `worker`: its starting
allocation, starting minute price (`starting_minute_microusd`), billing mode
(`usage_based`) and startup hold (`hold_microusd`), plus its idle timeout
(`idle_seconds`). Charges are billed by the second. One dollar is 1,000,000
microdollars. For larger workers or custom capacity, email contact@isagoge.in.

When `usage_based` is true, the service sizes the worker's reserved memory to
your project's libraries, never below `memory_request_mib`: that is the smallest
reservation, the starting size the starting price is quoted at, not the memory
every worker gets. CPU and RAM charges rise independently above their reserved
baselines. The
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
`check_files`, `verify_batch` and `analyze`), or a minute with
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
| `invalid_project_input` | 422 | Lake could not load the project, or a project file is not valid; `file` and `package` name it. |
| `environment_not_ready` | 409 | The environment is still building, failed or was cancelled. |
| `environment_reconnect_required` | 409 | The workspace's environment was built for an earlier LeanWarp release; stop, disconnect, then connect with the original options. The new build uses prepaid credit. |
| `project_builds_unavailable` | 503 | The project needs a build, and builds are not available yet. Plain Lean files still run. |
| `upload_required` | 409 | Send project input hashes and sizes to `POST /environment-uploads`, then upload the missing blobs it lists using `PUT`. |
| `build_required` | 409 | With `POST /environments?check_build=true`, a selection that would require a build stops before starting it. A matching environment is selected normally. Repeat without the query parameter to allow the build. |
| `base_missing` | 404 | The account has no base of this name for the project, and `base_action` is `reuse`. Building one (`base_action: "first"`) is charged from prepaid credit. |
| `base_changed` | 409 | The dependencies, configuration or files the build read differ from the base's; `changed` names them, and `absent` and `empty` name those where the build found nothing or an empty folder. Bases are found by `project.name`, so the base may be another project's of that name. `changed` naming only `LeanWarp` means LeanWarp was updated, not the project: it needs rebuilding with `base_action: "new"`. Nothing was built. Another `base` name with `base_action: "first"` builds a separate base; `base_action: "new"` replaces this one for every client that uses it. Both are charged from prepaid credit; send the same `libraries` list as in the original request. |
| `base_too_large`, `changes_too_large` | 413 | Over a limit: `measure`, `limit` and `value`. |
| `inputs_required` | 409 | Submit again with `inputs` for the listed paths outside the project. Nothing was built; a building environment's reads are answered as in [A build's reads](#a-builds-reads). |
| `private_host_unsupported` | 422 | A Git dependency is pinned by SSH on a host other than GitHub; private repositories are reached only on GitHub. Use a public HTTPS URL, or move it to GitHub. |
| `grant_required` | 409 | A private GitHub dependency needs access, connected or reconnected in the dashboard. |
| `preview_changed` | 409 | The deletion would affect a different number of workspaces than the request names; `affected_workspaces` is the number now. |
| `project_data_erasing` | 409 | Your project data is being erased; nothing new can be added until that completes. |
| `source_storage_limit_exceeded` | 422 | Stored source reached the account's limit (64 MiB by default). It frees only when you delete files or workspaces, so it has no `Retry-After`. |
| `workspace_limit_exceeded` | 422 | The account holds its limit of workspaces (100 by default). Delete one first. |
| `environment_limit_exceeded` | 422 | The account holds 100 environments, the most it may. One that has had no workspace for 7 days is deleted by itself. Or delete one first, which deletes its workspaces too. |
| `build_limit` | 409 | The account is already building as many environments as it may at once. Wait for one or cancel it; to build more at once, email contact@isagoge.in. |
| `request_too_large` | 413 | The body is over 8 MiB (64 KiB for a cancel, stop or delete). Send less in one request. |
| `request_body_timeout` | 408 | The request's body arrived too slowly, and nothing in it was used. Send it again on a faster connection, or send less at once. |
| `revision_conflict` | 409 | `expected_revision` is out of date. |
| `workspace_busy` | 409 or 503 | Another operation is running in the workspace (`reason`: `operation_active`, 409). With 503, `Retry-After` and `reason` `worker_starting` or `worker_stopping`, its worker is starting, or stopping as it is for some seconds after a stop: retry then. |
| `sealed_configuration_path` | 409 | The upload writes or deletes a path the environment's build depends on (`path`), such as writing a file the lakefile read when the environment was built, or, over a base, deleting one. Leave that path out of `files` and `delete_paths`. With the SDK, a new file can go in `.leanwarpignore`, but a file the base holds must be put back as the base has it, with no ignore rule for it, since ignoring it can send a deletion. To change the file, connect the changed project with `base_action: "new"` and the original `libraries` list. |
| `idempotency_conflict` | 409 | The `Idempotency-Key` was used for a different request. |
| `operation_expired` | 409 | The request already ran and its result is no longer stored. It was not run again. |
| `operation_active` | 409 | The operation has not finished, so its result cannot be deleted yet. |
| `operation_limit_exceeded` | 429 | The workspace stores the account's limit of operations (10,000 by default). |
| `operation_storage_limit_exceeded` | 429 | Stored results, and the space held for queued and running operations, reached the account's limit (512 MiB by default). |
| `source_history_limit_exceeded` | 429 | The workspace reached the account's sync limit (10,000 by default) within the last hour. |
| `workspace_creation_limit_exceeded` | 429 | The account created its limit of workspaces within the last hour (500 by default). |

The four limits above free with time, so they answer `429` with `Retry-After`:
the seconds until enough records that count can be removed, an hour after each
finished (a day for a batch or an analysis) or a minute for short retention, at most an hour (or the whole hour-long window when
nothing is waiting to leave it; for storage held only by running operations, 30
seconds). Deleting results you have read frees operation history and storage at
once. An account's limits can be raised; email contact@isagoge.in.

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
`build_interrupted` and `build_unavailable` (retry), `build_timeout` (a build runs
at most 3 hours: build less at once, such as fewer `libraries`), and
`build_resources_exhausted` (email contact@isagoge.in for a larger build).

When LeanWarp interrupts a build, because LeanWarp restarted or its storage
failed, a step of the build failed to start, or the build stopped before the
project's own configuration or build began, the time every part of that build
was charged is credited back automatically once its billing settles, up to $20
per build. A build stopped before its first billing settlement, about a minute
after it started, is usually not charged at all, so its credit is zero. Any
other stop while the project's own build runs is charged, because it cannot be told
apart from one the build caused; email contact@isagoge.in to have one reviewed. These
credits are part of `infrastructure_credit_microusd`.

## Declarations by name

`extract_decls` with `names` says why each named declaration depends on what it
does. Its `declarations` are only the named ones, each with
`dependency_evidence` (up to 128 entries, then counted in
`dependency_evidence_omitted`). An entry has:

| Field | Meaning |
| --- | --- |
| `name`, `declaration_kind` | The dependency, and what it is, such as `theorem`. |
| `roles` | Where the declaration uses it: `type` (its statement), `value` (its proof or body), or both. |
| `provider_module` | The module that declares it, or `null` when that is not known, as for one this file declares. |
| `local` | Whether this file declares it. |
| `structural_parents`, `registered_instance`, `deprecated_replacement` | Only where they apply: the structures or types it belongs to, `true` for an instance, and the name to use instead of a deprecated one. |

A declaration Lean generated, such as `foo._proof_1`, is listed when named, without
a source range. A name the file does not declare has no entry in `declarations`.

`axiom_audits` has one entry for each name, which may also be an imported
declaration's:

- `status` `ok`: `axioms` are all those the declaration depends on, through its
  imports too, `sorryAx` for a `sorry` included. Past 32, `axioms_omitted` counts the
  rest.
- `status` `unavailable`: there is no audit, and `reason` says why:
  `declaration_not_found`, `kernel_check_incomplete`, `elaboration_incomplete` or
  `axiom_collection_failed`. It has no `axioms`, and does not mean there are none.

Both are what Lean recorded while it read the file, which may have errors. They are
not a verdict, whatever the axioms: a strict `check` or `verify_target` gives that.

## Results and failed operations

An accepted operation runs after the request returns. When it ends in state
`failed`, it carries an `error_code`, an `error_message` and `retryable`: true
when LeanWarp, not the work, stopped it, so the same request may succeed if
submitted again. An operation on one file that completed without a verdict has the
`retryable` of its result's `failure`; any other is null. For example:

- `leanwarp_insufficient_credit` means there wasn't enough credit to start or
  renew a worker.
- `leanwarp_budget_exceeded` means a spending limit stopped it: `error_scope`
  says which, `account` for the shared limit or `workspace` for the workspace's.
  A limit counts what was charged and what a starting or running worker
  reserves. A refused request carries the same `scope` in its `error`.
- `option_unsupported` means LeanWarp on this Lean version does not have an option of the
  request yet, and `error_message` names it: `through`, `timeout`, `goals`, `at`,
  `names`, `targets`, `against` or `recheck_libraries`. Nothing ran, and the worker time is credited back. Send
  the request without the option; in place of `targets` or `against`, send each theorem
  as its own `candidate_declaration` and `target_statement`.

A credit hold that can't be renewed can stop an operation that is already running. The
failure keeps the financial reason.

Worker time lost to a failure LeanWarp's own systems raise (its storage being
unavailable, no capacity to start a worker, or a LeanWarp update stopping the
worker) is credited back automatically, once the worker's billing settles: the
time at that worker's average charged rate (its charge divided by its charged
time), never more than the worker charged, and up to $20 per operation. Other
failures, such as a worker that exits, stops responding or is stopped because its
credit hold lapsed, are not credited automatically; email contact@isagoge.in to have
one reviewed. After an incident on LeanWarp's side, LeanWarp credits the affected
accounts itself. `GET /account` reports the automatic
credits as `infrastructure_credit_microusd`. Time a worker spends starting is
never charged; charging starts when it is ready.

A `completed` operation can still report a failed check or a rejected proof, so
read `result.result.status`. Every verification result (a `check`, each
`check_files` and `verify_batch` entry, a `verify_target`) has one of eight,
or for [many theorems](#verify-many-theorems-at-once) also `incomplete`:

| `status` | Verdict? | Meaning |
| --- | --- | --- |
| `ok` | yes | Accepted. Strict: by the checker, which re-checks the file and the project's modules with Lean's kernel and takes libraries the environment built as built (`trusted_packages` names those the imports reach). Draft: Lean found no errors; it may contain `sorry`. |
| `error` | yes | Lean reported errors; `diagnostics` are Lean's. |
| `rejected` | yes | Elaborated but refused; `failure.kind` says why. |
| `unchecked_packages` | yes | The file checked, but packages the environment built that it was to re-check could not be. The result names the packages. Only `ok` passes. |
| `timeout` | no | It had its whole requested time and did not finish. `diagnostics` keep what Lean printed before then, when Lean returned it. |
| `infrastructure_failure` | no | The check could not finish. This includes a source that exhausts Lean’s stack (`resource_limit`) or that Lean stops reading before its end (`incomplete_reading`). |
| `not_checked` | no | Never started, or started with less than its requested time and did not finish. |
| `partial` | no (yes, a refusal, when `diagnostics` has an error) | A draft check that `through` stopped early. Never a pass, and there is nothing to retry; an error in `diagnostics` is real. |

`rejected`, `timeout` and `infrastructure_failure` carry `failure: {kind,
retryable, message}`, and so does a `not_checked` result the operation's time
limit cut off or never reached (`time_limit`, retryable). Rejection kinds:
`axioms`, `kernel`, `policy`, `target_mismatch`, `declaration_missing`,
`target_elaboration`, `candidate_elaboration`, and `unchecked_packages`, from a
`verify_target` or a targeted `verify_batch` entry whose proof or target context
imports a package the environment's own build compiled, on a worker that can't
re-check it. Non-verdict kinds: `timeout`,
`memory_limit`, `resource_limit`, `incomplete_reading`,
`certification_incomplete`, `missing_lake_input`, `lean_crash`, `internal` and `time_limit`.
A `missing_lake_input` in the `dependencies` phase names the file and the
declared inputs Lake could not find (up to three paths and a count of the
rest). LeanWarp does not upload project data files, so this failure is
non-retryable. When `retryable` is true, retry without changing the proof. For `lean_crash`, Lean
crashed while checking the file. Inspect the latest edits before checking again.
For `incomplete_reading`, Lean stopped reading the source before its end
(for example at `#exit`, or an `import` after the header). Fix the source so
Lean can read the whole file. For `resource_limit`, follow `failure.message`.
These failures are not retryable. The exception is a
`resource_limit` whose imports did not fit the worker's disk, which the proof does
not cause: when `retryable` is true, check the file again on its own; otherwise stop
the workspace and check it again on a new worker. Nor is `certification_incomplete`
retryable: Lean elaborated the file, but strict certification could not verify all
its evidence, and a retry gives the same answer; send the operation ID with
`leanwarp feedback` or to contact@isagoge.in.
Lean's own limits are verdicts, since the same source always gives the same
answer: exceeding `maxHeartbeats` or `maxRecDepth` is `error` for a proof and
`rejected` with `target_elaboration` for a target. Only wall-clock time, memory,
native stack depth, a lost process and a source Lean did not read to its end are
non-verdicts. The exception is a theorem whose statement the checker cannot match
to a fixed target within Lean's heartbeat limit: that is `resource_limit`, not
retryable; state the theorem exactly as the target does.

On every Lean version, a strict check takes the packages the environment built
(Git, path, nested and rebuilt dependencies, an own Mathlib included) as built, as a
local `lake build` does: their proofs are not re-checked. The axiom audit still
refuses a `sorry` or an extra axiom the file uses from them. An accepted check, or
batch entry, whose imports reach such a package is `ok` with `trusted_packages`:
`packages`, the names its imports reach, and a `message`. Without them it has no
such field. One that asked for `recheck_libraries` re-checks them instead: it is
`ok` without `trusted_packages`, or `unchecked_packages` where the worker cannot
re-check them. A `verify_target`, or a `verify_batch` entry with a target, re-checks
with the kernel what the theorem uses of them, and its receipt names them.
Fixed-target verification rejects a target context or a proof that reaches
account packages only on a worker that can't re-check them (see `verify_target`
above). Unknown imports count as reaching all account packages. Draft checks are unchanged. The receipt trusts Lean's kernel, the
checker, the toolchain and the packages LeanWarp serves.

A strict check audits the axioms of every declaration, each `example` included;
the [verification policy](../src/leanwarp_cloud/skills/leanwarp/references/usage.md#verification-policy)
gives the axioms allowed and the wording of an `axioms` rejection's
`failure.message`. A file whose expected
error leaves a `sorry` in an `example`, such as a `#guard_msgs` negative control,
cannot pass a strict check. Keep negative controls in their own files and check
those with `"strict": false`, which they pass as they pass `lake build`.

A batch's `status` is `ok` when every entry is, `failed` when at least one was
refused (`error` or `rejected`), `incomplete` when one has no verdict, and
otherwise `unchecked_packages`. `passed`, `failed` (`error` and `rejected`
only), `unchecked_packages`, `timed_out`, `infrastructure_failures` and
`not_checked` count every entry exactly once. In `check_files`, if several
files need the same local imports and building them fails, the file that tried
the build reports its error. Files skipped because of that earlier error report
`not_checked` with the import diagnostics. A new batch retries the build.

A verification of one `candidate_declaration` and `target_statement` passed only
when its status is `ok` and its receipt's `policy` is `fixed_target_kernel_check_v3`
or `fixed_target_kernel_check_v2`. One sent with `targets` or `against`, even
naming a single theorem, answers in the form below instead.

#### Verify many theorems at once

One `verify_target` can check up to 256 theorems of a file, reading the file once. In
place of `candidate_declaration` and `target_statement`, send one of:

- `targets`: a list of `{"declaration": …, "statement": …}`, read over one
  `target_context`;
- `against`: the path of a challenge, another file of the workspace that states each
  theorem with `sorry` for its proof. `theorems` names those to check; without it, all
  the challenge leaves unproved are. It takes no `target_context`: the challenge holds
  its own imports and definitions, under the same rules, in at most 1 MiB.

`stop_at_first_rejection: true` leaves the theorems after a rejected one unchecked.

```json
{
  "status": "rejected",
  "counts": {"targets": 2, "verified": 1, "rejected": 1, "not_checked": 0},
  "targets": [
    {"declaration": "a", "status": "verified", "statement": "…", "line": 3,
     "receipt": {"policy": "fixed_target_kernel_check_v4", "candidate_declaration": "a"}},
    {"declaration": "b", "status": "rejected", "statement": "…", "line": 5,
     "failure": {"kind": "axioms", "retryable": false, "message": "…"}}
  ],
  "proved_in_challenge": [],
  "diagnostics": []
}
```

`status` is `ok` only when every theorem is `verified`, each by its own receipt with the
policy `fixed_target_kernel_check_v4`. It is `rejected` when one is, or when what they
share is. `incomplete` is no verdict: none was refused, but some are `not_checked`, whose
`failure.kind` says why (`stopped`, `shared_failure`, `time_limit` or a non-verdict kind
above). When what they share fails, the result has a `failure` with a `stage` (`solution`,
`challenge` or `audit`, the solution's axioms) and its `diagnostics`. A challenge with an
unfinished definition is refused with the kind `challenge_placeholder`. The
[reference](../src/leanwarp_cloud/skills/leanwarp/references/usage.md#many-theorems-at-once)
describes the rest. An operation that fails with `option_unsupported` ran on a Lean
version that cannot do this yet: verify each theorem on its own.

`result` holds the receipt's `operation_id`, `revision` and `generation`, and
`build`: the `environment_id` and an opaque `build_id` of the public build that
checked it. Include the operation ID when you report a problem. The operation's
`build` field names the same build as soon as the operation is dispatched to a
worker, while it runs, and is `null` until then. An
operation that was interrupted and rerun names the worker that reran it. A
workspace's `environment_id` names its environment. After a build update, the next
operation starts a new worker. The API never rebuilds an environment on its own
(the SDK can, after the project's dependencies change); an update that needs a new build answers `environment_reconnect_required`, and a connect
answers `base_changed` with `changed` naming only `LeanWarp`. The
operation's own fields are under `result.result`, and the
[reference](../src/leanwarp_cloud/skills/leanwarp/references/usage.md#results)
lists them. Completed operations also have `execution`, which says which worker
ran them and what was reused, and `timing`, with `queued_ms`, `worker_ms`,
`upload_ms` and `run_ms`. On terminal operations, `timing.total_ms` measures
elapsed service time from enqueue until completion, failure, or cancellation,
including time spent in earlier attempts after recovery.

`execution.elapsed_ms` reports the time used against the operation's limit
(`timeout_seconds`) across all workers, in milliseconds. You can read it while
the operation runs and after it ends. It can be absent when less than one
millisecond of execution has elapsed and the operation has never restarted.

`execution.worker` and the `timing` fields mean what the
[reference](../src/leanwarp_cloud/skills/leanwarp/references/usage.md#how-it-ran)
gives; `temporary` is a worker of the operation's own (`execution_mode` `fresh`).
When a worker was started for the operation, `worker_ms` has the parts
`start_wait_ms` (after the wait in `queued_ms`), `create_ms`, `ready_ms` and
`start_kind` (`copy` or `cold`), and may also include other work. A copy of your
connected environment never starts another account's worker. A `cold` start's
`isolation_ms`, `library_ms`, `project_ms` and `engine_start_ms` are timed by the
worker itself, so they can overlap `create_ms` and need not add up to `ready_ms`. A
start that ran out of time (`worker_start_timeout`) keeps how far it got: `port_ms`
(part of `ready_ms`: until the worker first answered; absent if it never did), and
`isolation_ms` and `library_ms` once it reported them. Parts of `run_ms` appear when they were timed: `local_imports_ms` (it
counts against the operation's `timeout_seconds`) with `local_imports_modules` and
`local_imports_rebuilt`, `elaboration_ms` with `imports_ms` inside it for draft and
strict checks (zero is a measurement), `export_ms` and `checker_ms` (a strict
check's re-check), and `proof_state_ms` and `tactics_ms` (`try_tactics` without
`goals`). After dispatch recovery, `queued_ms` is absent rather than an estimate of
earlier attempts. Clients should tolerate absent timing.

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
as `2027-06-01`. The Python library warns once with a `DeprecationWarning`, and the
CLI and MCP report it as `update_available.sunset`.
