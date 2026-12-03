"""A project journal shared by Python, CLI and MCP. No credentials are stored here."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from .amounts import validate_spending_cap
from .client import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    MAX_BATCH_FILES,
    MAX_FEEDBACK_DETAILS,
    MAX_FEEDBACK_SUMMARY,
    MIN_FEEDBACK_SUMMARY,
    OPERATION_KINDS,
    RETENTIONS,
    FeedbackKind,
    FeedbackSeverity,
    LeanWarpCloud,
    Retention,
)
from .compact import summary
from .edits import EDITING_KINDS, edited_sha256, edited_source
from .environment import (
    ProjectInputs,
    build_may_read,
    observations_match,
    project_inputs,
    refuse_core_lake,
    subfolder_problem,
)
from .errors import (
    EditError,
    LeanWarpCloudError,
    LeanWarpError,
    LeanWarpTransportError,
    OperationTimeout,
    ProjectError,
    SessionError,
    UsageError,
    WaitError,
)
from .outcome import BATCH_COUNTERS, OperationOutcome, judge_batch, reported
from .project import (
    MAX_UPLOAD_FILES,
    UploadPlan,
    collect_lean_sources,
    listed_toolchains,
    newest_toolchain,
    plan_upload,
    project_lean_options,
)
from .resources import published_worker_resources

_MAX_JOURNAL_BYTES = 8 * 1024 * 1024
_MAX_CACHE_BYTES = 4096
_TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})
# Account overrides allow 100,000 retained operations. A byte-bounded page may
# hold only one; allow the full history while still bounding a broken server.
_MAX_HISTORY_PAGES = 100_001
# Polling shares this budget (see LeanWarpCloud.wait). Even one bounded overrun
# read keeps an inline wait under the common 60-second MCP client tool deadline.
MAX_INLINE_WAIT_SECONDS = 40
# Commands on one project queue for its lock, so parallel tool calls run in turn.
# Longer than a healthy request, and short enough to report a stuck one.
_LOCK_WAIT_SECONDS = 10.0
_LOCK_POLL_SECONDS = 0.05
#: Every account's operation time limit, and so the default execution timeout.
MAX_EXECUTION_SECONDS = 600
#: The longest limit an account may be given; the service holds each to its own.
MAX_OPERATION_LIMIT_SECONDS = 1800
# Starting a worker and queueing come before the execution timeout starts.
_BLOCK_GRACE_SECONDS = 300
# How long tearing down waits for a cancelled operation to end.
_TEARDOWN_WAIT_SECONDS = 120
_JOURNAL_DAMAGED = (
    ".leanwarp/session.json is damaged; keep it, since it may record an unfinished request"
)
# A newer client may journal a kind this one does not know; the server, not the
# journal, decides which kinds exist, so any well-formed name is recoverable.
_OPERATION_KIND = re.compile(r"[a-z][a-z0-9_]{0,63}")
_OPERATION_EXPIRED = (
    "the last operation finished and LeanWarp no longer stores its result; "
    "submit it again to repeat the work"
)


class ProjectSession:
    """One local project and one durable hosted workspace.

    Mutations journal their exact payload before sending. An unresolved request is
    resent once, with its idempotency key, by the next command that would write, and
    by recover(); it is never replaced by a new request. A process lock serializes
    CLI/MCP clients on this project; server revisions protect separate devices.
    Closing the HTTP client does not stop paid compute.
    """

    def __init__(self, cloud: LeanWarpCloud, root: str | Path = ".") -> None:
        self.cloud = cloud
        self.root = Path(root).resolve(strict=True)
        self.directory = self.root / ".leanwarp"
        self.path = self.directory / "session.json"
        # Which files the latest operation was asked about. It lives beside the
        # journal, not in it, so clients that predate it still read the journal.
        self.submitted = self.directory / "operation.json"
        # Saves requests only; see `_cached`.
        self.cache = self.directory / "cache.json"
        # Names the one workspace `connect(ephemeral=True)` created, or the key of its
        # unresolved creation: `stop(delete=True)` deletes that workspace and no
        # other. It lives beside the journal so that older clients still read it.
        self.ephemeral = self.directory / "ephemeral.json"

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        if os.name != "posix":
            raise SessionError("project sessions require macOS, Linux or WSL")
        import fcntl

        self.directory.mkdir(mode=0o700, exist_ok=True)
        if self.directory.is_symlink() or not self.directory.is_dir():
            raise SessionError(".leanwarp must be a directory, not a symlink")
        fd = os.open(self.directory / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            give_up = time.monotonic() + _LOCK_WAIT_SECONDS
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as error:
                    if time.monotonic() >= give_up:
                        raise SessionError(
                            "another LeanWarp command is using this project; let it finish",
                            code="project_busy",
                            retryable=True,
                        ) from error
                    time.sleep(_LOCK_POLL_SECONDS)
            state = self._read()
            # A key belongs to one account. A binding this key made to the saved
            # account needs no request; otherwise the account is read and compared.
            saved = state.get("owner_id")
            binding = getattr(self.cloud, "account_binding", None)
            if (
                isinstance(saved, str)
                and binding is not None
                and (proof := binding(saved)) is not None
                and hmac.compare_digest(str(self._cached("account")).encode(), proof.encode())
            ):
                yield state
                return
            owner = self.cloud.owner_id()
            if not isinstance(owner, str) or not owner:
                raise SessionError("API returned an invalid account identity")
            if state.get("owner_id", owner) != owner:
                raise SessionError(
                    "this project was connected with another account; sign in with a key "
                    "from that account"
                )
            state["owner_id"] = owner
            if binding is not None and (proof := binding(owner)) is not None:
                self._cache("account", proof)
            yield state
        finally:
            os.close(fd)

    def _read(self) -> dict[str, Any]:
        return _read_journal(self.path, self.cloud.base_url)

    def _sources(self, state: Mapping[str, Any]) -> dict[str, str]:
        return collect_lean_sources(
            self.root, environment_files=state.get("input_observations", {})
        )

    def _cached(self, name: str) -> Any:
        """A value saved by `_cache`, or None. The cache only saves requests: a
        missing, foreign or damaged one is ignored, and older SDKs never read it."""
        try:
            fd = os.open(self.cache, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(_MAX_CACHE_BYTES + 1) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
        try:
            cache = json.loads(raw) if len(raw) <= _MAX_CACHE_BYTES else None
        except ValueError:
            return None
        return cache.get(name) if isinstance(cache, dict) else None

    def _cache(self, name: str, value: Any) -> None:
        cache = {key: self._cached(key) for key in ("account", "finished_operation") if key != name}
        cache[name] = value
        with suppress(OSError):
            self._write(self.cache, json.dumps(cache, ensure_ascii=False).encode("utf-8"))

    def _save(self, state: dict[str, Any]) -> None:
        # Never persist an intent that recovery cannot read. Validation happens
        # before replacing the last good journal or sending the request.
        _validate_journal(state)
        raw = json.dumps(state, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(raw) > _MAX_JOURNAL_BYTES:
            raise SessionError("this request is too large to record for recovery")
        self._write(self.path, raw)

    def _write(self, path: Path, raw: bytes) -> None:
        """Replace a file in .leanwarp atomically and durably."""
        fd, name = tempfile.mkstemp(prefix="session-", dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            Path(name).unlink(missing_ok=True)

    @staticmethod
    def _workspace(state: Mapping[str, Any]) -> str:
        workspace = state.get("workspace_id")
        if not isinstance(workspace, str) or not workspace:
            raise SessionError("this project is not connected; run `leanwarp connect`")
        return workspace

    def _settle(self, state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Resend an unresolved request before acting on a newer one.

        Returns the request and its result, or None if nothing was unresolved. A
        transient failure is never the end of a project: the saved request and key
        are resent here once, and any failure this raises leaves the request saved
        for the next command unless the service definitely refused it.
        """
        pending = state.get("pending")
        if pending is None:
            return None
        if pending.get("method") != "reconcile_upload":
            # A lost request may never have reached the server. Only explicit
            # recovery may resend a write from a legacy subfolder session.
            _refuse_subfolder(self.root)
        if pending.get("method") in {"submit", "run"} and state.get("workspace_id"):
            # Work never starts on inputs that changed since connecting; `recover`
            # resends it deliberately.
            self._environment(state)
        return pending, self._replay(state)

    def _inputs(self, state: Mapping[str, Any] | None = None) -> ProjectInputs:
        """The project's environment inputs; plain files keep the toolchain, and the
        choice of Mathlib or core Lean alone, made when they connected."""
        journal = (state or {}).get("environment")
        if isinstance(journal, list) and len(journal) == 3:
            connected = str(journal[2])
            # A connected project may have deleted its last file and still sync that.
            return project_inputs(
                self.root,
                default_toolchain=lambda: connected,
                allow_empty=True,
                mathlib=_mathlib(state or {}),
                libraries=(state or {}).get("libraries", ()),
            )
        return project_inputs(
            self.root,
            default_toolchain=lambda: newest_toolchain(
                listed_toolchains(self.cloud.versions(), require_mathlib=True)
            ),
        )

    def _environment(self, state: dict[str, Any]) -> None:
        """Refuse to run a project whose toolchain, lakefile, lockfile or path
        dependencies changed since it connected: they define its environment."""
        journal = state.get("environment")
        if (
            not isinstance(journal, list)
            or len(journal) != 3
            or not self._matches_environment(state, self._inputs(state))
        ):
            raise SessionError(
                "the project's toolchain, lakefile, lockfile or path dependencies changed "
                "since it was connected; run `leanwarp stop`, `leanwarp disconnect` and "
                "`leanwarp connect`"
            )

    def _matches_environment(self, state: Mapping[str, Any], inputs: ProjectInputs) -> bool:
        journal = state.get("environment")
        if not isinstance(journal, list) or len(journal) != 3 or inputs.digest != journal[1]:
            return False
        observed = state.get("input_observations")
        if observed is None:
            # Older Lake journals did not record which helper files selected their libraries.
            return inputs.plain
        return observations_match(self.root, observed)

    def _previous_operation(self, state: Mapping[str, Any]) -> dict[str, Any] | None:
        """This project's last operation, or None once LeanWarp no longer stores it.

        LeanWarp keeps a window of finished history and never removes queued or
        running work, so a missing operation has finished and must not strand the
        project. Every other failure still propagates.
        """
        try:
            return self._checked_operation(state, self.cloud.operation(state["operation_id"]))
        except LeanWarpCloudError as error:
            if error.status == 404 and error.code == "not_found":
                return None
            raise

    @staticmethod
    def _checked_operation(state: Mapping[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        # Workspace sync can advance revision after submission. Compare against
        # the saved submission, not the workspace's current revision. Older
        # journals have no operation_revision; keep their existing ID binding.
        revision = state.get("operation_revision")
        if result.get("operation_id") != state.get("operation_id") or (
            revision is not None
            and (type(result.get("revision")) is not int or result["revision"] != revision)
        ):
            raise SessionError(
                "LeanWarp returned a different operation than this project submitted; "
                "run `leanwarp status`"
            )
        return result

    def _checked_named(
        self, state: Mapping[str, Any], operation_id: str | None, result: dict[str, Any]
    ) -> dict[str, Any]:
        """Bind a result to the operation asked for: the latest, or one this workspace ran."""
        if operation_id is None:
            return self._checked_operation(state, result)
        if result.get("workspace_id") != state.get("workspace_id"):
            raise SessionError(f"operation {operation_id} belongs to another workspace")
        return result

    def connect(
        self,
        *,
        resource_profile: str | None = None,
        max_resource_profile: str | None = None,
        max_spend_microusd: int | None = None,
        workspace_id: str | None = None,
        ephemeral: bool = False,
        retry: bool = False,
        timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        progress: Callable[[Mapping[str, Any]], None] | None = None,
        mathlib: bool = True,
        libraries: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Connect the project to a workspace. A new environment build uses prepaid
        credit separately from the workspace cap. ``progress`` reports build changes.

        The project's `lean-toolchain`, lakefile, `lake-manifest.json` and path
        dependencies define its environment: LeanWarp builds it once from them,
        fetching pinned Git dependencies itself, and this waits until it is ready.
        Each dependency's default libraries are built; ``libraries`` names others
        to build beside them, each `package/Target` (such as `mathlib/Archive`).
        They define the environment too: other libraries need a new connection.
        Plain Lean files outside a Lake project run on the newest supported Lean with
        Mathlib, or with ``mathlib`` false on core Lean alone, which builds nothing.
        The choice is the connection's: changing it means stopping, disconnecting and
        connecting again. LeanWarp never runs Lake on this machine. ``retry``
        retries a build that failed once its cause is fixed.

        With ``workspace_id``, connect to an existing workspace in the same
        environment instead, such as one from another machine. Its current files
        become this project's baseline, so the next sync uploads only the files that
        differ; the result lists them. A file only the workspace has stays there and
        is listed under ``remote_only``.

        A cap limits total workspace spending, including reserved credit. On an
        existing connection, an omitted cap keeps its current limit; a supplied
        cap must match. Change an existing cap in the account dashboard.

        With ``ephemeral``, the new workspace is this project's alone to delete:
        ``stop(delete=True)`` then deletes it, as a CI job's last step should.
        """
        try:
            validate_spending_cap(max_spend_microusd)
        except ValueError as error:
            raise UsageError(str(error)) from error
        if workspace_id is not None and (
            resource_profile is not None or max_resource_profile is not None
        ):
            raise UsageError("an existing workspace keeps its own worker size")
        if workspace_id is not None and ephemeral:
            raise UsageError("only a workspace this project creates can be ephemeral")
        # Before anything is sent or replayed.
        _refuse_subfolder(self.root)
        if not mathlib:
            refuse_core_lake(self.root)
        with self._locked() as state:
            self._settle(state)
            if state.get("workspace_id") and ephemeral and not self._ephemeral_matches(state):
                raise SessionError(
                    "this project is connected to a lasting workspace; run `leanwarp stop` and "
                    "`leanwarp disconnect` before connecting an ephemeral one"
                )
            if workspace_id is not None and state.get("workspace_id") not in (None, workspace_id):
                raise SessionError(
                    f"this project is connected to workspace {state['workspace_id']}; run "
                    "`leanwarp stop` and `leanwarp disconnect` before connecting to another"
                )
            if state.get("workspace_id"):
                if libraries is not None and sorted(set(libraries)) != state.get("libraries", []):
                    raise SessionError(
                        "this project is connected with other libraries; run `leanwarp stop`, "
                        "`leanwarp disconnect` and `leanwarp connect` with the ones you need"
                    )
                if _mathlib(state) != mathlib:
                    connected = "Mathlib" if _mathlib(state) else "core Lean alone"
                    raise SessionError(
                        f"this project's environment is {connected}; to change it, run "
                        "`leanwarp stop` and `leanwarp disconnect`, then connect again"
                    )
                self._environment(state)
                workspace = self.cloud.workspace(self._workspace(state))
                _check_cap(workspace, max_spend_microusd)
                return workspace
            selected = sorted(set(libraries or ()))
            environment = self._ready_environment(
                retry=retry, timeout=timeout, progress=progress, libraries=selected, mathlib=mathlib
            )
            # Nothing is connected or being created, so any earlier mark is stale.
            self.ephemeral.unlink(missing_ok=True)
            journal = [
                environment["environment_id"],
                environment["inputs_sha256"],
                environment["lean_toolchain"],
            ]
            state["input_observations"] = environment["input_observations"]
            if mathlib:
                state.pop("mathlib", None)
            else:
                state["mathlib"] = False
            state["libraries"] = selected
            if workspace_id is not None:
                return self._attach(state, journal, workspace_id, max_spend_microusd)
            state["environment"] = journal
            arguments: dict[str, Any] = {
                "environment_id": environment["environment_id"],
                "max_spend_microusd": max_spend_microusd,
            }
            if resource_profile is not None:
                arguments["resource_profile"] = resource_profile
            if max_resource_profile is not None:
                arguments["max_resource_profile"] = max_resource_profile
            key = uuid4().hex
            if ephemeral:
                # Before the request, so that a lost response still leaves it deletable.
                self._mark_ephemeral({"create": key})
            workspace = self._request(state, "create_workspace", arguments, idempotency_key=key)
            return {**workspace, "environment": _environment_report(environment)}

    def _ready_environment(
        self,
        *,
        retry: bool,
        timeout: float,
        progress: Callable[[Mapping[str, Any]], None] | None = None,
        mathlib: bool = True,
        libraries: Sequence[str] = (),
    ) -> dict[str, Any]:
        return self.cloud.connect_environment(
            self.root,
            timeout=timeout,
            progress=progress,
            retry=retry,
            libraries=libraries,
            mathlib=mathlib,
        )

    def _attach(
        self,
        state: dict[str, Any],
        journal: list[Any],
        workspace_id: str,
        max_spend_microusd: int | None,
    ) -> dict[str, Any]:
        workspace = self.cloud.workspace(workspace_id)
        if workspace.get("workspace_id") != workspace_id:
            raise SessionError("LeanWarp returned a different workspace; try again")
        _check_cap(workspace, max_spend_microusd)
        if workspace.get("environment_id") != journal[0]:
            raise SessionError(
                f"workspace {workspace_id} runs another environment than this project's; "
                "run `leanwarp connect` without a workspace to create one"
            )
        revision, remote = self._manifest(workspace_id)
        files, changes = self._baseline(state, remote, tracked=())
        state.update(workspace_id=workspace_id, revision=revision, files=files, environment=journal)
        self._save(state)
        return {**workspace, "connected_existing": True, **changes}

    def _manifest(self, workspace_id: str) -> tuple[int, dict[str, str]]:
        """The workspace's committed revision and each file's SHA-256."""
        remote = self.cloud.workspace_files(workspace_id)
        files = remote.get("files")
        if (
            remote.get("workspace_id") != workspace_id
            or type(remote.get("revision")) is not int
            or not 0 <= remote["revision"] <= 2**31 - 1
            or not isinstance(files, dict)
            or not all(
                isinstance(path, str)
                and isinstance(digest, str)
                and len(digest) == 64
                and all(c in "0123456789abcdef" for c in digest)
                for path, digest in files.items()
            )
        ):
            raise SessionError("LeanWarp's file list was incomplete; try again")
        return remote["revision"], dict(files)

    def _baseline(
        self, state: Mapping[str, Any], remote: Mapping[str, str], *, tracked: Collection[str]
    ) -> tuple[dict[str, str], dict[str, list[str]]]:
        """The baseline adopting ``remote`` gives this project, and what the next sync does.

        Removing a file this project tracked is an edit the next sync publishes.
        A file it never had says nothing about the workspace's copy, which may be
        beyond a partial checkout or a teammate's new work, so that copy stays.
        """
        local = {
            name: hashlib.sha256(text.encode()).hexdigest()
            for name, text in self._sources(state).items()
        }
        remote_only = {name for name in remote if name not in local and name not in tracked}
        return {name: digest for name, digest in remote.items() if name not in remote_only}, {
            "upload": sorted(name for name in local if remote.get(name) != local[name]),
            "delete": sorted(name for name in remote if name not in local and name in tracked),
            "remote_only": sorted(remote_only),
        }

    def workspaces(self) -> dict[str, Any]:
        """The account's workspaces, marking the one this project is connected to."""
        if self.directory.is_symlink():
            raise SessionError(".leanwarp must be a directory, not a symlink")
        connected = self._read().get("workspace_id")
        listed = self.cloud.workspaces().get("workspaces")
        if not isinstance(listed, list) or not all(isinstance(item, dict) for item in listed):
            raise SessionError("LeanWarp's workspace list was incomplete; try again")
        return {
            "workspaces": [
                {**item, "this_project": item.get("workspace_id") == connected} for item in listed
            ]
        }

    def history_page(
        self, *, workspace_id: str | None = None, cursor: str | None = None
    ) -> dict[str, Any]:
        """One page of a workspace's operations with their results, newest first.

        Defaults to this project's workspace. Pass ``next_cursor`` for the next,
        older page; it is None after the last one.
        """
        if workspace_id is None:
            if self.directory.is_symlink():
                raise SessionError(".leanwarp must be a directory, not a symlink")
            workspace_id = self._workspace(self._read())
        page = self.cloud.operations(workspace_id, cursor=cursor)
        operations, following = page.get("operations"), page.get("next_cursor")
        if (
            not isinstance(operations, list)
            or not all(
                isinstance(item, dict) and item.get("workspace_id") == workspace_id
                for item in operations
            )
            or not (following is None or (isinstance(following, str) and operations))
        ):
            raise SessionError("LeanWarp's operation history was incomplete; try again")
        return {"workspace_id": workspace_id, "operations": operations, "next_cursor": following}

    def history(self, workspace_id: str | None = None) -> Iterator[dict[str, Any]]:
        """Every stored operation of a workspace with its result, newest first.

        LeanWarp keeps a window of finished history, so export what you want to
        keep. Pages are read as the iterator advances.
        """
        cursor = None
        seen: set[str] = set()
        for _ in range(_MAX_HISTORY_PAGES):
            page = self.history_page(workspace_id=workspace_id, cursor=cursor)
            workspace_id, cursor = page["workspace_id"], page["next_cursor"]
            if cursor is not None:
                if cursor in seen:
                    raise SessionError("LeanWarp's operation history repeated a cursor; try again")
                seen.add(cursor)
            yield from page["operations"]
            if cursor is None:
                return
        raise SessionError("LeanWarp's operation history did not end; try again")

    def delete(self, workspace_id: str) -> dict[str, Any]:
        """Delete a workspace with its files and results; account credit is kept.

        This cannot be undone, so the workspace is named explicitly, never
        implied. LeanWarp refuses while work is queued or running. Deleting this
        project's workspace also disconnects the project, discarding any request
        that awaits `recover`, since that request's workspace no longer exists.
        This also disconnects a workspace already deleted from the dashboard or
        by an earlier deletion whose response was lost.
        """
        with self._locked() as state:
            connected = state.get("workspace_id")
            if not connected:
                # An unresolved create could be the very workspace named here.
                self._settle(state)
                connected = state.get("workspace_id")
            try:
                self.cloud.delete(workspace_id)
            except LeanWarpCloudError as error:
                # The account was checked by _locked. Only the explicitly named,
                # known connection can converge on absence; a typo or an unknown
                # workspace must still report the server's error.
                if not (
                    workspace_id == connected and error.status == 404 and error.code == "not_found"
                ):
                    raise
            if workspace_id == connected:
                self._forget(state)
            return {
                "status": "deleted",
                "workspace_id": workspace_id,
                "disconnected": workspace_id == connected,
            }

    def doctor(self) -> dict[str, Any]:
        """Report the saved connection and the project's inputs without writes or compute."""
        if self.directory.is_symlink():
            raise SessionError(".leanwarp must be a directory, not a symlink")
        state = self._read()
        versions = self.cloud.versions()
        resources = self.cloud.resources()
        report: dict[str, Any] = {
            "toolchains": listed_toolchains(versions),
            **published_worker_resources(resources),
            "base_url": self.cloud.base_url,
            "connected": bool(state.get("workspace_id")),
            "recovery_required": state.get("pending") is not None,
        }
        if problem := subfolder_problem(self.root):
            return {**report, "compatible": False, "message": problem}
        if state.get("pending") is not None:
            return {
                **report,
                "compatible": False,
                "message": "run `leanwarp recover` before connecting",
            }
        try:
            inputs = self._inputs(state if state.get("workspace_id") else None)
        except ProjectError as error:
            return {**report, "compatible": False, "message": str(error)}
        report.update(
            _project_report(
                self.root,
                inputs,
                versions,
                environment_files=(
                    state.get("input_observations", {}) if state.get("workspace_id") else None
                ),
            )
        )
        if not state.get("workspace_id"):
            return report
        owner = self.cloud.owner_id()
        if not isinstance(owner, str) or not owner or owner != state.get("owner_id", owner):
            raise SessionError("this project belongs to another account; restore its credentials")
        try:
            matches = self._matches_environment(state, inputs)
        except ProjectError as error:
            return {**report, "compatible": False, "message": str(error)}
        if not matches:
            return {
                **report,
                "compatible": False,
                "message": (
                    "the project's toolchain, lakefile, lockfile or path dependencies "
                    "changed; stop, disconnect and reconnect"
                ),
            }
        environment = self.cloud.environment(str(state["environment"][0]))
        return {
            **report,
            # A ready environment still cannot take sources its next sync refuses.
            "compatible": environment.get("state") == "ready" and not report["upload"]["problems"],
            "environment": _environment_report(environment),
        }

    def sync(self) -> dict[str, Any]:
        _refuse_subfolder(self.root)
        with self._locked() as state:
            self._settle(state)
            return self._sync(state)

    def _sync(self, state: dict[str, Any]) -> dict[str, Any]:
        update, hashes = self._source_update(state)
        if update is None:
            return {"workspace_id": self._workspace(state), "revision": state["revision"]}
        return self._request(state, "sync_files", update, hashes=hashes)

    def _source_update(self, state: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, str]]:
        """The update this project's sources need, or None, and every source's hash."""
        _check_apply_recovery(self.directory)
        workspace = self._workspace(state)
        self._environment(state)
        # Files the configuration read are supplied by the environment as the
        # build read them, not by workspace sources. Validate their observations
        # above before omitting them. A listed directory fixes its entries, not the contents
        # of every source below it, so exclude only exact observed paths.
        sources = self._sources(state)
        hashes = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in sources.items()}
        files = {
            name: text for name, text in sources.items() if state["files"].get(name) != hashes[name]
        }
        deleted = sorted(set(state["files"]) - set(sources))
        if not files and not deleted:
            return None, hashes
        return {
            "workspace_id": workspace,
            "expected_revision": state["revision"],
            "files": files,
            "delete_paths": deleted,
        }, hashes

    def submit(
        self,
        kind: str,
        payload: Mapping[str, Any],
        *,
        resource_profile: str | None = None,
        timeout_seconds: int | None = None,
        retention: Retention | None = None,
    ) -> dict[str, Any]:
        """Sync acknowledged source, then submit without hiding a second paid operation."""
        _refuse_subfolder(self.root)
        if kind not in OPERATION_KINDS:
            raise UsageError(f"{kind!r} is not a LeanWarp operation")
        if retention is not None and retention not in RETENTIONS:
            raise UsageError('retention must be "standard" or "short"')
        if timeout_seconds is not None and (
            type(timeout_seconds) is not int
            or not 1 <= timeout_seconds <= MAX_OPERATION_LIMIT_SECONDS
        ):
            raise UsageError(
                "the execution timeout must be a whole number of seconds from 1 to "
                f"{MAX_OPERATION_LIMIT_SECONDS}"
            )
        try:
            json.dumps(dict(payload), allow_nan=False)
        except ValueError as error:
            raise UsageError(
                "the payload holds NaN or infinity, which JSON cannot carry"
            ) from error
        with self._locked() as state:
            settled = self._settle(state)
            update, hashes = self._source_update(state)
            options = project_lean_options(self.root).applied
            body: dict[str, Any] = {
                "workspace_id": self._workspace(state),
                "kind": kind,
                "expected_revision": state["revision"],
                # A project's lakefile options apply to this operation as Lake would.
                "payload": {"lean_options": options, **payload} if options else dict(payload),
            }
            if resource_profile is not None:
                body["resource_profile"] = resource_profile
            if timeout_seconds is not None:
                body["timeout_seconds"] = timeout_seconds
            # Standard is the default: sending it changes nothing, so it is never
            # sent, and a resend compares the same request however it was asked for.
            if retention == "short":
                body["retention"] = retention
            # One owned copy, as JSON: compared and sent as asked for now, whatever
            # the caller's objects become while the previous operation is read.
            body = json.loads(json.dumps(body, ensure_ascii=False, allow_nan=False))
            # Running the same command again after a lost response asks for the work
            # the resent request just started; submitting it too would pay twice.
            if update is None and settled is not None and _same_submission(settled[0], body):
                return settled[1]
            # A finished operation never runs again, so only an unfinished one is read.
            if (
                state.get("operation_id")
                and self._cached("finished_operation") != state["operation_id"]
            ):
                previous = self._previous_operation(state)
                if previous is not None and previous.get("state") not in _TERMINAL_STATES:
                    raise SessionError(
                        "the previous operation is still running; run `leanwarp wait` or "
                        "`leanwarp cancel` first"
                    )
            if update is None:
                return self._request(state, "submit", body)
            # Changed sources travel with the operation: one request, not two.
            return self._request(state, "run", {**update, **body}, hashes=hashes)

    def submit_and_wait(
        self,
        kind: str,
        payload: Mapping[str, Any],
        *,
        wait_seconds: float,
        resource_profile: str | None = None,
        timeout_seconds: int | None = None,
        retention: Retention | None = None,
    ) -> dict[str, Any]:
        """Submit, then poll briefly for the result in the same call.

        An acknowledged submission is durable, so neither an expired wait nor a
        failed poll raises: the still-running operation is returned and the caller
        continues with wait(). Polling never cancels server work.
        """
        if (
            isinstance(wait_seconds, bool)
            or not isinstance(wait_seconds, int | float)
            or not 0 <= wait_seconds <= MAX_INLINE_WAIT_SECONDS
        ):
            raise WaitError(
                f"the inline wait must be between 0 and {MAX_INLINE_WAIT_SECONDS} seconds; "
                "poll longer with wait"
            )
        operation = self.submit(
            kind,
            payload,
            resource_profile=resource_profile,
            timeout_seconds=timeout_seconds,
            retention=retention,
        )
        if wait_seconds == 0 or operation.get("state") in _TERMINAL_STATES:
            self._note_finished(operation)
            return operation
        submitted = {
            "operation_id": operation["operation_id"],
            "operation_revision": operation["revision"],
        }
        # Poll this exact operation without the project lock, which another local
        # command may hold; the receipt check below binds the result to it.
        try:
            latest = self.cloud.wait(operation["operation_id"], timeout=wait_seconds)
        except OperationTimeout as error:
            latest = error.operation or operation
        except (LeanWarpTransportError, LeanWarpCloudError):
            latest = operation
        latest = self._checked_operation(submitted, latest)
        self._note_finished(latest)
        return latest

    def _note_finished(self, operation: Mapping[str, Any]) -> None:
        """Remember a finished operation so the next submission need not read it.

        It names the operation, so it applies only while that operation is this
        project's latest; an operation never runs again once it has finished.
        """
        if operation.get("state") in _TERMINAL_STATES:
            self._cache("finished_operation", operation.get("operation_id"))

    def _request(
        self,
        state: dict[str, Any],
        method: str,
        arguments: dict[str, Any],
        *,
        hashes: dict[str, str] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        pending = {
            "method": method,
            # Own the JSON snapshot before saving or sending it. Caller-owned
            # lists and dictionaries must not diverge from the durable intent.
            "arguments": json.loads(json.dumps(arguments, ensure_ascii=False, allow_nan=False)),
            "idempotency_key": idempotency_key or uuid4().hex,
            "hashes": hashes,
        }
        state["pending"] = pending
        self._save(state)
        return self._replay(state)

    def _replay(self, state: dict[str, Any], *, deliberate: bool = False) -> dict[str, Any]:
        pending = state["pending"]
        if (
            not isinstance(pending, dict)
            or pending.get("method")
            not in {"create_workspace", "sync_files", "submit", "run", "reconcile_upload"}
            or not isinstance(pending.get("arguments"), dict)
            or not isinstance(pending.get("idempotency_key"), str)
        ):
            raise SessionError(_JOURNAL_DAMAGED)
        method = pending["method"]
        try:
            if method == "reconcile_upload":
                return self._reconcile_upload(state, pending)
            if method == "create_workspace":
                # Replay the exact creation body, including older journals that
                # omit defaults. Adding or stripping a cap changes its identity.
                result = self.cloud._request(
                    "POST",
                    "workspaces",
                    body=pending["arguments"],
                    idempotency_key=pending["idempotency_key"],
                )
            else:
                # Work never starts on inputs that changed since connecting, not even
                # through a resend within this command; `recover` resends deliberately.
                check = (
                    (lambda: self._environment(state))
                    if method in {"submit", "run"} and not deliberate
                    else (lambda: None)
                )
                with self.cloud.resends_checked(check):
                    result = getattr(self.cloud, method)(
                        **pending["arguments"], idempotency_key=pending["idempotency_key"]
                    )
        except LeanWarpCloudError as error:
            # Definite rejection has no accepted effect. Auth/transient/ambiguous
            # errors keep the intent recoverable, including a rotated key later.
            if error.status in {400, 404, 409, 413, 422}:
                if method == "run":
                    self._settle_rejected_run(state, pending)
                else:
                    state["pending"] = None
                    self._save(state)
            raise
        if method == "run":
            result = self._ran_operation(pending, result)
        # A successful but malformed response is still an uncertain request.
        # Preserve the exact journal and idempotency key for recovery.
        identifier = "operation_id" if method in {"submit", "run"} else "workspace_id"
        if (
            not isinstance(result.get(identifier), str)
            or not 0 < len(result[identifier]) <= 256
            or type(result.get("revision")) is not int
            or not 0 <= result["revision"] <= 2**31 - 1
            or (
                method != "create_workspace" and result.get("workspace_id") != state["workspace_id"]
            )
            or (
                method == "submit"
                and (
                    result["revision"] != pending["arguments"]["expected_revision"]
                    or result.get("kind") != pending["arguments"]["kind"]
                )
            )
            or (method == "run" and result.get("kind") != pending["arguments"]["kind"])
        ):
            raise SessionError("LeanWarp's response was incomplete; run `leanwarp recover`")
        if method == "create_workspace":
            # Bind an ephemeral mark to the workspace before the journal names it, so
            # an interruption between the two leaves a mark resending can confirm.
            if self._ephemeral_mark() == {"create": pending["idempotency_key"]}:
                self._mark_ephemeral({"workspace_id": result["workspace_id"]})
            state["workspace_id"] = result["workspace_id"]
            state["revision"] = result["revision"]
        elif method == "sync_files":
            state["revision"] = result["revision"]
            state["files"] = pending["hashes"]
        else:
            if method == "run":
                state["revision"] = result["revision"]
                state["files"] = pending["hashes"]
            state["operation_id"] = result["operation_id"]
            state["operation_revision"] = result["revision"]
        if method in {"submit", "run"}:
            payload = pending["arguments"]["payload"]
            files = payload.get("files") if isinstance(payload.get("files"), list) else None
            # Inline proofs (verify_batch) name no source file.
            file = payload.get("file")
            sources = files if files is not None else [file] if isinstance(file, str) else []
            record = {"operation_id": result["operation_id"], "sources": sources}
            # Keep the exact request replayable until its apply binding is durable.
            # Replaying after either write is interrupted uses the same idempotency key.
            self._write(self.submitted, json.dumps(record, ensure_ascii=False).encode("utf-8"))
        state["pending"] = None
        self._save(state)
        return result

    @staticmethod
    def _ran_operation(pending: Mapping[str, Any], result: Mapping[str, Any]) -> dict[str, Any]:
        """The operation a combined request submitted, checked against its revision.

        Anything malformed is returned as an empty operation, which the caller's
        identity check reports as an uncertain request to recover.
        """
        operation = result.get("operation")
        if (
            result.get("workspace_id") != pending["arguments"]["workspace_id"]
            or type(result.get("revision")) is not int
            or not isinstance(operation, dict)
            or operation.get("revision") != result["revision"]
            or operation.get("workspace_id") != result["workspace_id"]
        ):
            return {}
        return operation

    def _settle_rejected_run(self, state: dict[str, Any], pending: Mapping[str, Any]) -> None:
        """Learn from the service whether a rejected combined request committed its sources.

        The update commits before the submission, so a rejection can follow a
        committed update or none at all. The manifest says which, and the project
        adopts only what the service already holds: a rejection never writes. That
        read replaces the rejected intent in one save, so if it fails, recovery
        retries the read and nothing else.
        """
        arguments = pending["arguments"]
        state["pending"] = {
            "method": "reconcile_upload",
            "arguments": {
                key: arguments[key] for key in ("workspace_id", "expected_revision", "delete_paths")
            },
            "idempotency_key": pending["idempotency_key"],
            "hashes": pending["hashes"],
        }
        self._save(state)
        with suppress(LeanWarpError):
            self._replay(state)

    def _reconcile_upload(
        self, state: dict[str, Any], pending: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Adopt a rejected request's upload if the service holds what it asked for."""
        workspace_id = pending["arguments"]["workspace_id"]
        revision, files = self._manifest(workspace_id)
        if files.items() >= pending["hashes"].items() and not (
            files.keys() & set(pending["arguments"]["delete_paths"])
        ):
            state["revision"], state["files"] = revision, pending["hashes"]
        state["pending"] = None
        self._save(state)
        return {"workspace_id": workspace_id, "revision": state["revision"]}

    def _submitted_sources(self, operation_id: str) -> list[str]:
        """The files this project asked the operation about, or none if unknown."""
        try:
            fd = os.open(self.submitted, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:  # Absent, or a link: no record.
            return []
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return []
            raw = stream.read(_MAX_JOURNAL_BYTES + 1)
        try:
            record = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(record, dict) or record.get("operation_id") != operation_id:
            return []
        sources = record.get("sources")
        if not isinstance(sources, list):
            return []
        return [source for source in sources if isinstance(source, str)]

    def recover(self) -> dict[str, Any]:
        """Replay the exact saved request even if local files have since changed."""
        with self._locked() as state:
            if state.get("pending") is None:
                return self._status(state)
            return self._replay(state, deliberate=True)

    def _status(self, state: dict[str, Any], operation_id: str | None = None) -> dict[str, Any]:
        workspace = self._workspace(state)
        result = {
            "workspace": self.cloud.workspace(workspace),
            "local_revision": state.get("revision"),
            "recovery_required": state.get("pending") is not None,
            **project_lean_options(self.root).public(),
        }
        if (self.directory / "apply-recovery.txt").exists():
            result["recovery_required"] = True
            result["apply_recovery"] = str(self.directory / "apply-recovery.txt")
        # Supplemental: status and recover must keep working without it, as with a
        # service from before usage was published.
        with suppress(LeanWarpCloudError, LeanWarpTransportError):
            result["history_usage"] = self.cloud.workspace_usage(workspace)
        if operation_id is not None:
            try:
                result["operation"] = self._checked_named(
                    state, operation_id, self.cloud.operation(operation_id)
                )
            except LeanWarpCloudError as error:
                if error.status != 404 or error.code != "not_found":
                    raise
                result["operation_expired"] = True
        elif state.get("operation_id"):
            operation = self._previous_operation(state)
            if operation is None:
                result["operation_expired"] = True
            else:
                result["operation"] = operation
        return result

    def status(self, *, operation_id: str | None = None) -> dict[str, Any]:
        """The workspace and an operation: the latest, or the one named."""
        with self._locked() as state:
            return self._status(state, operation_id)

    def _target(self, state: dict[str, Any], operation_id: str | None) -> str:
        """The operation a command acts on: the one named, or this project's latest."""
        if operation_id is not None:
            self._workspace(state)
            return operation_id
        self._settle(state)
        latest = state.get("operation_id")
        if not isinstance(latest, str):
            raise SessionError("this project has not submitted an operation")
        return latest

    def wait(self, *, timeout: float = 300, operation_id: str | None = None) -> dict[str, Any]:
        """Wait for an operation, the latest unless one is named, to finish."""
        with self._locked() as state:
            target = self._target(state, operation_id)
        # Do not hold the project lock while polling; another process may cancel.
        try:
            latest = self._checked_named(
                state, operation_id, self.cloud.wait(target, timeout=timeout)
            )
        except LeanWarpCloudError as error:
            if error.status == 404 and error.code == "not_found":
                raise SessionError(_OPERATION_EXPIRED) from error
            raise
        self._note_finished(latest)
        return latest

    def cancel(self, *, operation_id: str | None = None) -> dict[str, Any]:
        """Ask to cancel an operation, the latest unless one is named.

        A named operation is read and bound to this project's workspace before
        anything is sent, so an operation elsewhere is never cancelled.
        """
        with self._locked() as state:
            target = self._target(state, operation_id)
            try:
                if operation_id is not None:
                    self._checked_named(state, operation_id, self.cloud.operation(target))
                return self._checked_named(state, operation_id, self.cloud.cancel(target))
            except LeanWarpCloudError as error:
                if error.status == 404 and error.code == "not_found":
                    raise SessionError(_OPERATION_EXPIRED) from error
                raise

    def disconnect(self) -> dict[str, Any]:
        """Forget a stopped connection so this project can connect to another environment."""
        with self._locked() as state:
            self._settle(state)
            workspace_id = self._workspace(state)
            if state.get("operation_id"):
                operation = self._previous_operation(state)
                if operation is not None and operation.get("state") not in _TERMINAL_STATES:
                    raise SessionError(
                        "the previous operation is still running; run `leanwarp wait` or "
                        "`leanwarp cancel` first"
                    )
            workspace = self.cloud.workspace(workspace_id)
            if workspace.get("state") != "stopped":
                raise SessionError("run `leanwarp stop` before disconnecting this project")
            # Runtime state alone does not exclude queued or temporary work.
            # The server's guarded stop also checks work submitted elsewhere.
            generation = workspace["generation"]
            stopped = self.cloud.stop(workspace_id, generation=generation, require_idle=True)
            if (
                stopped.get("workspace_id") != workspace_id
                or stopped.get("state") != "stopped"
                or stopped.get("generation") != generation
            ):
                raise SessionError(
                    "LeanWarp did not confirm the stop; run `leanwarp status` and try again"
                )
            self._forget(state)
            return {"status": "disconnected", "workspace_id": workspace_id}

    def _ephemeral_mark(self) -> dict[str, str] | None:
        """The ephemeral mark, or None if absent or not one this SDK wrote."""
        try:
            fd = os.open(self.ephemeral, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(_MAX_CACHE_BYTES + 1) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
        try:
            mark = json.loads(raw)
        except ValueError:
            return None
        if (
            isinstance(mark, dict)
            and len(mark) == 1
            and set(mark) <= {"workspace_id", "create"}
            and all(isinstance(value, str) and value for value in mark.values())
        ):
            return mark
        return None

    def _mark_ephemeral(self, mark: dict[str, str]) -> None:
        self._write(self.ephemeral, json.dumps(mark).encode("utf-8"))

    def _ephemeral_matches(self, state: Mapping[str, Any]) -> bool:
        """Whether the mark names this project's connected workspace."""
        workspace = state.get("workspace_id")
        return isinstance(workspace, str) and self._ephemeral_mark() == {"workspace_id": workspace}

    def _forget(self, state: dict[str, Any]) -> None:
        """Disconnect: forget the workspace, and any request that named it."""
        for key in ("workspace_id", "revision", "operation_id", "operation_revision"):
            state.pop(key, None)
        state["files"] = {}
        state["pending"] = None
        self._save(state)
        self.ephemeral.unlink(missing_ok=True)

    def apply(self) -> dict[str, Any]:
        """Write the latest suggest or file-rewrite result into its file, then upload it.

        The edit applies only to the bytes the operation read: the operation must
        have completed at the revision this project last uploaded, and the file must
        be unchanged since then. Other changed files are uploaded with it, as by sync.
        If the upload fails after the file is written, running apply again uploads it;
        after a revision conflict, run reconcile and then sync instead.
        """
        _refuse_subfolder(self.root)
        with self._locked() as state:
            pending = state.get("pending")
            try:
                self._settle(state)
            except LeanWarpCloudError as error:
                # An earlier apply's upload, resent: it meets the same conflict.
                if (
                    error.code != "revision_conflict"
                    or not isinstance(pending, dict)
                    or pending.get("method") != "sync_files"
                ):
                    raise
                raise _kept_for_reconcile(
                    error, "Your local files are kept, any edit apply wrote included, but"
                ) from None
            _check_apply_recovery(self.directory)
            if not isinstance(state.get("operation_id"), str):
                raise SessionError("this project has not submitted an operation")
            operation = self._previous_operation(state)
            if operation is None:
                raise SessionError(_OPERATION_EXPIRED)
            kind = operation.get("kind")
            if kind not in EDITING_KINDS:
                raise SessionError(
                    "only a suggest, sorry2lemma, have2lemma, simplify_proofs or "
                    "repair_proofs result can be applied"
                )
            if operation.get("state") != "completed":
                raise SessionError("the latest operation has not completed; run `leanwarp wait`")
            result = OperationOutcome(operation).result
            file = result.get("file") if result is not None else None
            if result is None or not isinstance(file, str) or file not in state["files"]:
                raise SessionError("the result names no file this project uploaded")
            # The result must edit the file this project asked about, not merely
            # one it uploaded.
            if file not in self._submitted_sources(operation["operation_id"]):
                raise SessionError(
                    f"this project did not ask the latest operation about {file}; "
                    "run the operation again"
                )
            if not OperationOutcome(operation).successful:
                raise SessionError("the latest result is not a verified edit")
            promised = edited_sha256(str(kind), result)
            current = self._sources(state).get(file)
            digest = hashlib.sha256(current.encode()).hexdigest() if current is not None else None
            # An earlier apply whose response was lost can have uploaded the edit;
            # settling recorded that upload, so only other changed files remain.
            if operation.get("revision") != state["revision"] and not (
                digest == promised and state["files"][file] == promised
            ):
                raise SessionError(
                    "files were uploaded after this result was computed; run it again"
                )
            # Fail on a changed toolchain before the file is written, not after.
            self._environment(state)
            if digest == promised:
                pass  # Written by an earlier apply whose upload did not finish.
            elif digest == state["files"][file] and current is not None:
                try:
                    edited = edited_source(str(kind), result, current)
                except EditError as error:
                    raise SessionError(str(error)) from None
                _replace_file(self.root / file, edited, expected=current, recovery=self.directory)
            else:
                raise SessionError(
                    f"{file} changed locally after the result was computed; run it again"
                )
            try:
                uploaded = self._sync(state)
            except LeanWarpCloudError as error:
                if error.code != "revision_conflict":
                    raise
                # Applying again would meet the same conflict; say the edit is kept.
                raise _kept_for_reconcile(error, f"{file} now holds the edit, but") from None
            return {
                "status": "applied",
                "backup_directory": str(self.directory / "apply-backups"),
                "kind": kind,
                "file": file,
                "operation_id": operation["operation_id"],
                "workspace_id": uploaded.get("workspace_id"),
                "revision": uploaded.get("revision"),
            }

    def prune(self, confirm: str | None = None) -> dict[str, Any]:
        """Delete the files only the workspace has, once exactly those are approved.

        Without ``confirm`` this deletes nothing: it lists the files and returns
        the token that approves that list. The deletion cannot be undone, and the
        files may be a teammate's, so show the list to whoever owns the decision
        before passing the token. A token approves one list at one revision; if
        either changes, it is refused and the new list must be approved instead.
        A workspace another client changed since this project's revision gets no
        token: the deletion would be refused, so the project must reconcile first.
        """
        _refuse_subfolder(self.root)
        with self._locked() as state:
            self._settle(state)
            workspace = self._workspace(state)
            revision, remote = self._manifest(workspace)
            if revision != state["revision"]:
                raise SessionError(
                    f"the workspace is at revision {revision}, ahead of this project's "
                    f"revision {state['revision']}; run `leanwarp reconcile`, then "
                    "`leanwarp prune` again"
                )
            local = self._sources(state)
            remote_only = sorted(set(remote) - set(local) - set(state["files"]))
            token = hashlib.sha256(json.dumps([revision, remote_only]).encode()).hexdigest()[:16]
            if confirm is None or not remote_only:
                return {
                    "status": "confirmation_required" if remote_only else "nothing_to_prune",
                    "workspace_id": workspace,
                    "revision": revision,
                    "remote_only": remote_only,
                    **({"confirm": token} if remote_only else {}),
                }
            if confirm != token:
                raise SessionError(
                    "the workspace changed since that list; run `leanwarp prune` and "
                    "confirm the new list"
                )
            pruned = self._request(
                state,
                "sync_files",
                {
                    "workspace_id": workspace,
                    "expected_revision": state["revision"],
                    "files": {},
                    "delete_paths": remote_only,
                },
                hashes=dict(state["files"]),
            )
            return {
                "status": "pruned",
                "workspace_id": workspace,
                "revision": pruned.get("revision"),
                "deleted": remote_only,
            }

    def stop(self, *, delete: bool = False, generation: int | None = None) -> dict[str, Any]:
        """Stop the worker. An unresolved request never blocks this.

        With ``delete``, also delete a workspace made by ``connect(ephemeral=True)``
        and disconnect, leaving nothing behind; see `_tear_down`.

        Stopping changes no source or operation, so an unresolved request stays
        recorded instead of keeping compute running; it is not resent, which could
        start the work this is ending. A workspace whose creation is unresolved has
        never run anything, so there is nothing to stop.
        """
        if delete:
            if generation is not None:
                raise SessionError("a generation-scoped stop cannot delete the workspace")
            return self._tear_down()
        with self._locked() as state:
            if not state.get("workspace_id") and state.get("pending") is not None:
                return {"status": "no_worker", "recovery_required": True}
            result = self.cloud.stop(self._workspace(state), generation=generation)
            if state.get("pending") is not None:
                result = {**result, "recovery_required": True}
            return result

    def _tear_down(self) -> dict[str, Any]:
        """Stop and delete this project's ephemeral workspace, whatever state a job left.

        Only the workspace the ephemeral mark names is ever deleted; any other is
        refused. The worker is stopped first and stopped again if deletion fails, so
        shutting down never depends on the rest succeeding. A saved request is then
        resent, so that nothing it started runs unseen, and a running operation is
        cancelled and waited for, since LeanWarp refuses to delete busy workspaces.

        A saved request that cannot be resent is never discarded here: its effect is
        unknown, so the workspace is only stopped and the request stays for
        `recover`. To discard it deliberately, delete the workspace by name.
        """
        with self._locked() as state:
            mark = self._ephemeral_mark()
            pending = state.get("pending")
            creating = (
                not state.get("workspace_id")
                and isinstance(pending, dict)
                and pending.get("method") == "create_workspace"
                and mark is not None
                and mark.get("create") in {pending.get("idempotency_key"), None}
            )
            if not (self._ephemeral_matches(state) or creating):
                raise SessionError(
                    "this project's workspace was not created by `connect --ephemeral`, so it "
                    "is not deleted; run `leanwarp stop`, or delete it with `leanwarp delete`"
                )
            errors: list[dict[str, Any]] = []

            failed = object()

            def attempt(step: str, action: Callable[[], object]) -> object:
                try:
                    return action()
                except LeanWarpError as error:
                    errors.append(
                        {
                            "step": step,
                            "code": error.code,
                            "message": str(error),
                            "retryable": error.retryable,
                        }
                    )
                    return failed

            if creating:
                # An unconfirmed creation has never run anything; learn its identity.
                if attempt("resend", lambda: self._settle(state)) is failed:
                    return _teardown_report(None, status="stopped", errors=errors)
                if not self._ephemeral_matches(state):
                    raise SessionError("the ephemeral workspace's creation did not confirm it")
            workspace_id = self._workspace(state)

            def fallback_stop() -> dict[str, Any]:
                receipt = attempt("stop", lambda: self.cloud.stop(workspace_id))
                status = receipt.get("state") if isinstance(receipt, dict) else None
                return _teardown_report(
                    workspace_id,
                    status=status if status in ("stopping", "stopped") else "failed",
                    errors=errors,
                )

            attempt("stop", lambda: self.cloud.stop(workspace_id))
            if (
                state.get("pending") is not None
                and attempt("resend", lambda: self._settle(state)) is failed
            ):
                # The service may have accepted the resend and lost only its response,
                # starting a worker after the first stop; what is reported is the last.
                return fallback_stop()
            latest = state.get("operation_id")
            if isinstance(latest, str):
                attempt("cancel", lambda: self._cancel_running(state, latest))
            if attempt("delete", lambda: self._delete_workspace(workspace_id)) is failed:
                # A resend may have started a worker that the refused deletion left up.
                return fallback_stop()
            self._forget(state)
            return _teardown_report(workspace_id, status="deleted", errors=errors)

    def _cancel_running(self, state: Mapping[str, Any], operation_id: str) -> None:
        operation = self._previous_operation(state)
        if operation is not None and operation.get("state") not in _TERMINAL_STATES:
            self.cloud.cancel(operation_id)
            self.cloud.wait(operation_id, timeout=_TEARDOWN_WAIT_SECONDS)

    def _delete_workspace(self, workspace_id: str) -> None:
        try:
            self.cloud.delete(workspace_id)
        except LeanWarpCloudError as error:
            # Deleted already, by the dashboard or a run whose response was lost.
            if error.status != 404 or error.code != "not_found":
                raise

    def check_all(
        self, *, strict: bool = True, timeout_seconds: int | None = None
    ) -> dict[str, Any]:
        """Check every file this project uploads, as one result.

        Files go in sorted order, up to 64 to a ``check_files`` operation, each run
        to completion before the next, since a workspace runs one operation at a
        time. The counts (`passed`, `failed`, `timed_out`,
        `infrastructure_failures`, `not_checked`) count every file once: a file
        an operation did not report on, because it failed or was cancelled, is
        `not_checked`. ``status`` is ``ok``, ``failed`` (a file was refused) or
        ``incomplete``, and ``success`` and ``decided`` follow it as for one
        ``check_files`` operation. Both are null if an operation outlived its
        wait (see `block_seconds`); its files and the rest are then
        ``not_checked``, and ``running`` names it.
        """
        _refuse_subfolder(self.root)
        files = sorted(self._sources(self._read()))
        if not files:
            raise UsageError("this project has no .lean files to check")
        report: dict[str, Any] = {
            "success": None,
            "decided": None,
            "kind": "check_all",
            "status": None,
            "strict": strict,
            "files": len(files),
            **dict.fromkeys(_COUNTS, 0),
            "operations": [],
            "results": [],
        }
        for start in range(0, len(files), MAX_BATCH_FILES):
            chunk = files[start : start + MAX_BATCH_FILES]
            operation = self.submit_and_wait(
                "check_files",
                {"files": chunk, "strict": strict},
                wait_seconds=0,
                timeout_seconds=timeout_seconds,
            )
            if not OperationOutcome(operation).terminal:
                try:
                    operation = self.wait(
                        timeout=block_seconds(timeout_seconds),
                        operation_id=operation["operation_id"],
                    )
                except OperationTimeout:
                    report.update(running=operation["operation_id"])
                    report["not_checked"] += len(files) - start
                    report["operations"].append(summary(reported(operation)))
                    return report
            outcome = OperationOutcome(operation)
            report["operations"].append(summary(reported(operation)))
            result = outcome.result or {}
            entries = result.get("results")
            counts = [result.get(name) for name in _COUNTS]
            valid = [count for count in counts if type(count) is int and count >= 0]
            if (
                outcome.operation.get("state") == "completed"
                and isinstance(entries, list)
                and len(valid) == len(_COUNTS)
                and sum(valid) == len(chunk) == len(entries)
                and all(
                    isinstance(entry, dict)
                    and isinstance(entry.get("file"), str)
                    and isinstance(entry.get("status"), str)
                    for entry in entries
                )
                and sorted(entry["file"] for entry in entries) == sorted(chunk)
                and all(
                    result[name] == sum(entry.get("status") in statuses for entry in entries)
                    for name, statuses in BATCH_COUNTERS.items()
                )
                and result.get("status")
                == (
                    "failed"
                    if result["failed"]
                    else "ok"
                    if result["passed"] == len(chunk)
                    else "incomplete"
                )
            ):
                report["results"].extend(entries)
                for name, count in zip(_COUNTS, counts, strict=True):
                    report[name] += count
            else:
                # A failed or cancelled operation, or one whose counts do not
                # cover its files, checked nothing it can vouch for.
                report["not_checked"] += len(chunk)
        status = (
            "ok"
            if report["passed"] == len(files)
            else "failed"
            if report["failed"]
            else "incomplete"
        )
        judgement = judge_batch(
            {"status": status, **{name: report[name] for name in _COUNTS}}, entries=len(files)
        )
        report.update(status=status, success=judgement.success, decided=judgement.decided)
        return report

    def feedback(
        self,
        kind: FeedbackKind,
        summary: str,
        *,
        details: str = "",
        severity: FeedbackSeverity = "minor",
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Send the LeanWarp team a report, naming this project's workspace and, unless
        another is given, its latest operation, so the report needs no source.

        It reads the journal without the project lock, so it works while another
        command runs, and starts no compute. Over-long text is shortened, not refused.
        """
        summary = " ".join(summary.split())
        if len(summary) < MIN_FEEDBACK_SUMMARY:
            raise UsageError(f"a feedback summary needs at least {MIN_FEEDBACK_SUMMARY} characters")
        details = details.strip()
        shortened = len(summary) > MAX_FEEDBACK_SUMMARY or len(details) > MAX_FEEDBACK_DETAILS
        summary = _shorten(summary, MAX_FEEDBACK_SUMMARY)
        details = _shorten(details, MAX_FEEDBACK_DETAILS)
        try:
            state = self._read()
        except (SessionError, OSError):
            state = {}
        workspace = state.get("workspace_id")
        if operation_id is None and isinstance(state.get("operation_id"), str):
            operation_id = state["operation_id"]
        # An identifier that is not one is dropped, so the report itself still goes.
        operation_id = _uuid(operation_id)
        receipt = self.cloud.feedback(
            kind,
            summary,
            details=details,
            severity=severity,
            workspace_id=_uuid(workspace),
            operation_id=operation_id,
        )
        return {"recorded": True, **receipt, "operation_id": operation_id, "shortened": shortened}

    def reconcile(self) -> dict[str, Any]:
        """Adopt the workspace's current revision after another client changed it.

        A sync is refused while the saved revision is older than the workspace's,
        which protects the other client's write. This deliberate step instead
        records the workspace's current files as the baseline, so the next sync
        uploads this project's files over them. It reports which paths that sync
        will upload or delete, and which files only the workspace has, which stay;
        nothing is uploaded here.
        """
        _refuse_subfolder(self.root)
        with self._locked() as state:
            self._settle(state)
            workspace = self._workspace(state)
            self._environment(state)
            revision, remote = self._manifest(workspace)
            files, changes = self._baseline(state, remote, tracked=state["files"])
            previous = state["revision"]
            state["revision"] = revision
            state["files"] = files
            self._save(state)
            return {
                "workspace_id": workspace,
                "revision": revision,
                "previous_revision": previous,
                **changes,
            }


def _read_journal(path: Path, base_url: str | None = None) -> dict[str, Any]:
    if path.parent.is_symlink():
        raise SessionError(".leanwarp must be a directory, not a symlink")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {"schema": 1, "base_url": base_url, "files": {}, "pending": None}
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise SessionError("project journal must be a regular file")
        raw = stream.read(_MAX_JOURNAL_BYTES + 1)
    try:
        state = json.loads(raw) if len(raw) <= _MAX_JOURNAL_BYTES else None
    except ValueError as error:
        raise SessionError(_JOURNAL_DAMAGED) from error
    if (
        not isinstance(state, dict)
        or state.get("schema") != 1
        or not isinstance(state.get("base_url"), str)
        or (base_url is not None and state["base_url"] != base_url)
        or not isinstance(state.get("files"), dict)
        or not set(state).issubset(
            {
                "schema",
                "base_url",
                "owner_id",
                "files",
                "pending",
                "workspace_id",
                "revision",
                "environment",
                "mathlib",
                "input_observations",
                "libraries",
                "operation_id",
                "operation_revision",
            }
        )
    ):
        raise SessionError(
            ".leanwarp/session.json belongs to another LeanWarp service or is damaged; "
            "keep it and sign in with a key for the service it was created with"
        )
    _validate_journal(state)
    return state


def project_upload_plan(root: str | Path) -> UploadPlan:
    """Preview workspace sources from the local journal without signing in."""
    state = _read_journal(Path(root) / ".leanwarp" / "session.json")
    environment_files = state.get("input_observations", {}) if state.get("workspace_id") else ()
    plan = plan_upload(root, environment_files=environment_files)
    problem = subfolder_problem(root)
    return plan if problem is None else replace(plan, problems=(problem, *plan.problems))


def _refuse_subfolder(root: Path) -> None:
    """Every call that starts or changes a session's work, before it sends anything."""
    if problem := subfolder_problem(root):
        raise ProjectError(problem)


def check_project(root: str | Path, versions: Mapping[str, Any]) -> dict[str, Any]:
    """Whether a project runs on LeanWarp, before signing up: no key, writes or compute.

    ``versions`` is the public toolchain list, from ``LeanWarpCloud(None).versions()``.
    """
    try:
        _refuse_subfolder(Path(root))
        inputs = project_inputs(
            root,
            default_toolchain=lambda: newest_toolchain(
                listed_toolchains(versions, require_mathlib=True)
            ),
        )
    except ProjectError as error:
        return {
            "toolchains": listed_toolchains(versions),
            "compatible": False,
            "message": str(error),
        }
    return {
        "toolchains": listed_toolchains(versions),
        **_project_report(Path(root), inputs, versions),
    }


def _build_can_reduce_upload(root: Path, upload: UploadPlan) -> bool:
    """Could omitting build inputs bring the remaining source under both upload limits?"""
    count, total = len(upload.sizes), upload.total_bytes
    for path, size in upload.sizes.items():
        if build_may_read(root, path):
            count -= 1
            total -= size + len(path.encode("utf-8"))
            if count <= MAX_UPLOAD_FILES and total <= upload.max_total_bytes:
                return True
    return False


def _project_report(
    root: Path,
    inputs: ProjectInputs,
    versions: Mapping[str, Any],
    *,
    environment_files: Collection[str] | None = None,
) -> dict[str, Any]:
    """Whether the project runs: ``compatible`` is True, False or ``"undecided"``.

    Before a connect (``environment_files`` None) only the hosted build can tell which
    files a ``lakefile.lean`` reads, and those are never uploaded: a problem that would
    end there is undecided, not a refusal."""
    upload = plan_upload(root, environment_files=environment_files or ())
    decided = (
        environment_files is not None
        or inputs.request.get("lakefile", {}).get("name") != "lakefile.lean"
    )
    undecided = [
        problem
        for problem, path in upload.unless_read
        if not decided
        and (_build_can_reduce_upload(root, upload) if path is None else build_may_read(root, path))
    ]
    problems = [problem for problem in upload.problems if problem not in undecided]
    toolchain = str(inputs.request["lean_toolchain"])
    supported = toolchain in listed_toolchains(
        versions, require_mathlib=inputs.plain and inputs.request.get("mathlib", True) is not False
    )
    report: dict[str, Any] = {
        "project": {
            "lean_toolchain": toolchain,
            "lake_project": not inputs.plain,
            "path_dependencies": len(inputs.request.get("path_trees", [])),
        },
        "upload": {
            "file_count": len(upload.sizes),
            "total_bytes": upload.total_bytes,
            "problems": problems,
            **({"undecided": undecided} if undecided else {}),
        },
        "compatible": supported,
    }
    if not supported:
        report["message"] = (
            f"{toolchain} has no ready Mathlib; connect with --no-mathlib for core Lean "
            "alone, or pin a Lean version with Mathlib (see `leanwarp versions`)"
            if toolchain in listed_toolchains(versions)
            else f"LeanWarp does not serve {toolchain}; `leanwarp versions` lists the Lean "
            "versions it serves"
        )
    elif problems:
        # The first sync refuses the project for the same reason.
        report["compatible"] = False
        report["message"] = problems[0]
    elif undecided:
        report["compatible"] = "undecided"
        report["message"] = (
            f"undecided until `leanwarp connect`: {undecided[0]}. Files the lakefile reads come "
            "from the project's environment and are not uploaded, so connect decides whether "
            "this applies. If it does, the environment is built and the first upload refused"
        )
    return report


def _environment_report(environment: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: environment.get(key)
        for key in ("environment_id", "state", "lean_toolchain", "dependencies", "error")
    }


# A batch's counts, which partition its files.
_COUNTS = tuple(BATCH_COUNTERS)


def _teardown_report(
    workspace_id: str | None, *, status: str, errors: list[dict[str, Any]]
) -> dict[str, Any]:
    """What tearing down did; ``errors`` lists each step that failed, in order."""
    deleted = status == "deleted"
    return {
        "status": status,
        "workspace_id": workspace_id,
        "deleted": deleted,
        "disconnected": deleted,
        "recovery_required": not deleted and any(error["step"] == "resend" for error in errors),
        "errors": errors,
    }


def block_seconds(timeout_seconds: int | None) -> float:
    """How long a blocking wait lasts: the execution timeout, plus time to start a worker.

    The service ends an operation at its execution timeout, so a wait this long
    sees it end unless the service itself is unreachable.
    """
    return (timeout_seconds or MAX_EXECUTION_SECONDS) + _BLOCK_GRACE_SECONDS


def _same_submission(pending: Mapping[str, Any], body: Mapping[str, Any]) -> bool:
    """Whether a resent request submitted exactly the operation now being asked for."""
    arguments = pending["arguments"]

    # As the JSON sent: a tuple is the list the journal saved, and `1` is not `true`.
    def sent(value: Any) -> str:
        return json.dumps(value, sort_keys=True, ensure_ascii=False)

    return (
        pending["method"] in {"submit", "run"}
        and all(
            sent(arguments.get(field)) == sent(body.get(field))
            for field in ("kind", "payload", "resource_profile", "timeout_seconds")
        )
        # Leaving retention out asks for the standard one.
        and arguments.get("retention", "standard") == body.get("retention", "standard")
    )


def _check_cap(workspace: Mapping[str, Any], max_spend_microusd: int | None) -> None:
    if max_spend_microusd is not None and (
        type(workspace.get("max_spend_microusd")) is not int
        or workspace["max_spend_microusd"] != max_spend_microusd
    ):
        raise SessionError(
            "this project's workspace has a different spending cap; "
            "change it in the account dashboard, or omit the cap to keep it"
        )


def _mathlib(state: Mapping[str, Any]) -> bool:
    """Whether the connection's plain files run with Mathlib, its default."""
    return state.get("mathlib", True) is not False


def _validate_journal(state: dict[str, Any]) -> None:
    def text(value: object) -> bool:
        return isinstance(value, str) and 0 < len(value) <= 256

    def revision(value: object) -> bool:
        return type(value) is int and 0 <= value <= 2**31 - 1

    def hashes(value: object) -> bool:
        return isinstance(value, dict) and all(
            text(k)
            and isinstance(v, str)
            and len(v) == 64
            and all(c in "0123456789abcdef" for c in v)
            for k, v in value.items()
        )

    valid = text(state.get("owner_id")) and hashes(state.get("files"))
    # Recorded only for core Lean alone; Mathlib is the default.
    valid = valid and state.get("mathlib", False) is False
    if "input_observations" in state:
        observed = state["input_observations"]
        valid = (
            valid
            and isinstance(observed, dict)
            and all(
                isinstance(path, str)
                and isinstance(digest, str)
                and re.fullmatch(r"(?:git:|gitblob:)?[0-9a-f]{64}", digest)
                for path, digest in observed.items()
            )
        )
    if "libraries" in state:
        valid = (
            valid
            and isinstance(state["libraries"], list)
            and all(text(library) for library in state["libraries"])
        )
    environment = state.get("environment")
    valid = (
        valid
        and isinstance(environment, list)
        # [environment, inputs digest, toolchain]; a journal from before project
        # environments has two entries and must reconnect.
        and len(environment) in (2, 3)
        and all(map(text, environment))
    )
    if "workspace_id" in state:
        valid = valid and text(state["workspace_id"]) and revision(state.get("revision"))
    if "operation_id" in state:
        valid = valid and text(state["operation_id"]) and "workspace_id" in state
    if "operation_revision" in state:
        valid = valid and "operation_id" in state and revision(state["operation_revision"])
    pending = state.get("pending")
    if pending is not None:
        valid = valid and isinstance(pending, dict)
        if valid:
            valid = set(pending) == {"method", "arguments", "idempotency_key", "hashes"}
        if valid:
            method, args, key = pending["method"], pending["arguments"], pending["idempotency_key"]
            valid = (
                isinstance(method, str)
                and method
                in {"create_workspace", "sync_files", "submit", "run", "reconcile_upload"}
                and isinstance(args, dict)
                and isinstance(key, str)
                and len(key) == 32
                and all(c in "0123456789abcdef" for c in key)
            )
        if valid and method == "create_workspace":
            selection = "bundle_id" if len(state["environment"]) == 2 else "environment_id"
            valid = (
                selection in args
                and set(args).issubset(
                    {
                        selection,
                        "resource_profile",
                        "max_resource_profile",
                        "max_spend_microusd",
                    }
                )
                and all(
                    text(args[k])
                    for k in (selection, "resource_profile", "max_resource_profile")
                    if k in args
                )
                and (
                    args.get("max_spend_microusd") is None
                    or (
                        type(args["max_spend_microusd"]) is int
                        and 0 <= args["max_spend_microusd"] <= 10**12
                    )
                )
                and "workspace_id" not in state
                and pending["hashes"] is None
            )
            if valid and selection == "bundle_id":
                raise SessionError(
                    "this project has an unfinished workspace creation from an older SDK. "
                    "Keep .leanwarp/session.json and check your workspaces in the dashboard "
                    "before reconnecting. Contact support if its outcome is unclear."
                )
        elif valid:
            valid = (
                args.get("workspace_id") == state.get("workspace_id")
                and text(args.get("workspace_id"))
                and revision(args.get("expected_revision"))
            )
            update = {"files", "delete_paths"}
            submission = {"kind", "payload", "resource_profile", "timeout_seconds", "retention"}
            if method in {"sync_files", "run"}:
                valid = (
                    valid
                    and update.issubset(args)
                    and isinstance(args["files"], dict)
                    and all(text(k) and isinstance(v, str) for k, v in args["files"].items())
                    and isinstance(args["delete_paths"], list)
                    and all(map(text, args["delete_paths"]))
                    and hashes(pending["hashes"])
                )
            if method == "reconcile_upload":
                valid = (
                    valid
                    and set(args) == {"workspace_id", "expected_revision", "delete_paths"}
                    and isinstance(args["delete_paths"], list)
                    and all(map(text, args["delete_paths"]))
                    and hashes(pending["hashes"])
                )
            elif method == "sync_files":
                valid = valid and set(args) == {"workspace_id", "expected_revision", *update}
            else:
                valid = (
                    valid
                    and set(args).issubset(
                        {"workspace_id", "expected_revision", *submission}
                        | (update if method == "run" else set())
                    )
                    and isinstance(args.get("kind"), str)
                    and _OPERATION_KIND.fullmatch(args["kind"]) is not None
                    and isinstance(args.get("payload"), dict)
                    and (method == "run" or pending["hashes"] is None)
                    and (
                        "timeout_seconds" not in args
                        or (
                            type(args["timeout_seconds"]) is int
                            and 1 <= args["timeout_seconds"] <= MAX_OPERATION_LIMIT_SECONDS
                        )
                    )
                    and (
                        "retention" not in args
                        or (isinstance(args["retention"], str) and args["retention"] in RETENTIONS)
                    )
                )
    if not valid:
        raise SessionError(_JOURNAL_DAMAGED)


def _kept_for_reconcile(error: LeanWarpCloudError, kept: str) -> LeanWarpCloudError:
    """Apply's upload met a revision conflict: what is kept, and what to do next."""
    return LeanWarpCloudError(
        error.status_code,
        error.code,
        f"{kept} another client changed the workspace since this project's last sync, so "
        "nothing was uploaded. Decide with the other writer which files to keep, then run "
        "reconcile and sync.",
        idempotency_key=error.idempotency_key,
    )


def _check_apply_recovery(directory: Path) -> None:
    marker = directory / "apply-recovery.txt"
    if marker.exists() or marker.is_symlink():
        raise SessionError(
            f"an interrupted or conflicting apply needs recovery; read {marker}, "
            "restore or reconcile the source, then remove that marker before retrying"
        )


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _replace_file(path: Path, text: str, *, expected: str, recovery: Path) -> None:
    """Preserve the displaced inode and publish without overwriting an editor save.

    A pathname briefly disappears between rename and exclusive link. A crash or
    conflict leaves recovery instructions, and prevents upload until reconciled.
    Backups remain even on success: an editor can still write through an old fd.
    """
    if path.is_symlink() or not path.is_file():
        raise SessionError(f"{path.name} is not a regular file")
    status = path.stat()
    if status.st_nlink > 1:
        raise SessionError(f"{path.name} has other hard links; apply the edit by hand")
    if not os.access(path, os.W_OK):
        raise SessionError(f"{path.name} is read-only")
    _check_apply_recovery(recovery)
    backups = recovery / "apply-backups"
    backups.mkdir(mode=0o700, exist_ok=True)
    if backups.is_symlink() or not backups.is_dir():
        raise SessionError("apply-backups must be a directory, not a symlink")
    backup = Path(tempfile.mkdtemp(prefix="apply-", dir=backups))
    original = backup / "original"
    descriptor, temporary = tempfile.mkstemp(prefix="proposed-", dir=backup)
    marker = recovery / "apply-recovery.txt"
    displaced = False
    rename_attempted = False
    complete = False
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, stat.S_IMODE(status.st_mode))
        if path.read_bytes() != expected.encode("utf-8"):
            raise SessionError(f"{path.name} changed while the edit was applied; run it again")
        # Persist instructions before moving any source. In particular, never
        # infer success from the patched hash after an interrupted replacement.
        with marker.open("x", encoding="utf-8") as stream:
            stream.write(
                f"Interrupted or conflicting LeanWarp apply.\nSource: {path}\n"
                f"Displaced source: {original}\nProposed edit: {temporary}\n\n"
                "Close editors first. Inspect the source and backup; reconcile or restore "
                "the desired bytes at the source path. Remove this marker only after "
                "reconciliation, then rerun the operation if the source changed. "
                "If the source was restored as a hard link, save it as a new file first. "
                "Keep the backup until all editors with the old file open are closed.\n"
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.link(marker, backup / "RECOVERY.txt")
        _fsync_directory(backup)
        _fsync_directory(backups)
        _fsync_directory(recovery)
        # Rename captures whichever inode currently occupies the path, including
        # an atomic editor save after the comparison. Cross-device moves fail
        # here without touching the source; copying would reopen the loss race.
        rename_attempted = True
        os.rename(path, original)
        displaced = True
        _fsync_directory(backup)
        _fsync_directory(path.parent)
        moved = original.lstat()
        if not stat.S_ISREG(moved.st_mode) or moved.st_nlink != 1:
            raise SessionError(f"{path.name} changed while applying; inspect {marker}")
        if original.read_bytes() != expected.encode("utf-8"):
            raise SessionError(f"{path.name} changed while applying; inspect {marker}")
        # Unlike replace(), link() never destroys a concurrently recreated path.
        try:
            os.link(temporary, path)
        except FileExistsError:
            raise SessionError(f"{path.name} changed while applying; inspect {marker}") from None
        os.unlink(temporary)
        _fsync_directory(path.parent)
        _fsync_directory(backup)
        if original.read_bytes() != expected.encode("utf-8"):
            raise SessionError(f"{path.name} changed while applying; inspect {marker}")
        complete = True
    finally:
        if rename_attempted and not displaced:
            # A signal can interrupt after rename succeeds but before Python
            # records success. Inspect the unique backup, not just the flag;
            # retain recovery instructions whenever that inspection is uncertain.
            try:
                original.lstat()
            except FileNotFoundError:
                pass
            except OSError:
                displaced = True
            else:
                displaced = True
        if displaced and not complete:
            # Restore only an absent pathname. A newer editor save always stays;
            # both versions remain available in the durable backup either way.
            with suppress(OSError):
                os.link(original, path, follow_symlinks=False)
                _fsync_directory(path.parent)
        if not displaced or complete:
            marker.unlink(missing_ok=True)
            _fsync_directory(recovery)
            with suppress(FileNotFoundError):
                os.unlink(temporary)
        if not displaced:
            (backup / "RECOVERY.txt").unlink(missing_ok=True)
            backup.rmdir()


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _uuid(value: object) -> str | None:
    try:
        return str(UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None
