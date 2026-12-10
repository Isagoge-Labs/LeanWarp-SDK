"""A project journal shared by Python, CLI and MCP. No credentials are stored here."""

from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import json
import math
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from .amounts import validate_spending_cap
from .check_cache import CheckCache, file_keys
from .client import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    MAX_BATCH_FILES,
    MAX_FEEDBACK_DETAILS,
    MAX_FEEDBACK_SUMMARY,
    MIN_FEEDBACK_SUMMARY,
    OPERATION_KINDS,
    RETENTIONS,
    BaseAction,
    FeedbackKind,
    FeedbackSeverity,
    LeanWarpCloud,
    Pin,
    Retention,
    base_changed,
)
from .compact import summary
from .config import early_start_enabled
from .edits import EDITING_KINDS, edited_sha256, edited_source
from .environment import (
    ProjectInputs,
    changed_observations,
    lake_root,
    lakefile_part,
    project_inputs,
    refuse_core_lake,
    refuse_unknown_libraries,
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
    reworded,
)
from .outcome import (
    BATCH_COUNTERS,
    OperationOutcome,
    financially_stopped,
    judge_batch,
    reported,
)
from .project import listed_toolchains, newest_toolchain, project_lean_options
from .resources import published_worker_resources
from .sources import (
    BASE_NAME,
    DEFAULT_BASE,
    MAX_LISTING_BYTES,
    MAX_PATH_LENGTH,
    Listing,
    Sources,
    UploadPlan,
    inside_project,
    module_path_problem,
    plan_upload,
    read_file,
    read_sources,
)

_MAX_JOURNAL_BYTES = 8 * 1024 * 1024
_MAX_CACHE_BYTES = 4096
_MAX_LAKEFILE_BYTES = 1 << 20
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
# `disconnect` right after `stop` waits this long for the worker to finish stopping.
_STOPPING_WAIT_SECONDS = 120.0
_STOPPING_POLL_SECONDS = 2.0
#: The longest limit the service gives an operation whose caller names none.
MAX_EXECUTION_SECONDS = 600
#: Every account's operation time limit, the longest an operation may have.
MAX_OPERATION_LIMIT_SECONDS = 1800
#: What a strict check asks for when its caller names no limit: all of it, so that
#: LeanWarp's re-check of a large file can finish. A check that ends sooner is no slower.
STRICT_CHECK_SECONDS = MAX_OPERATION_LIMIT_SECONDS
_CHECK_KINDS = frozenset({"check", "check_files", "verify_batch"})
# The service's limit on the time a check_files file's own Lean work may take.
MAX_FILE_TIMEOUT_SECONDS = 300
# Starting a worker and queueing come before the execution timeout starts.
_BLOCK_GRACE_SECONDS = 300
# How long connecting may spend asking for the worker to start.
_EARLY_START_SECONDS = 5.0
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
        # The path as the caller named it, through any link: a connect holds to it.
        self._asked = Path(root).absolute()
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
        # The connected base's file list: fetched again whenever it is missing or does
        # not have the digest the journal names.
        self.listing = self.directory / "base.json"
        # The `lakefile.toml` this folder last connected with: one that differs from it
        # only in comments or layout is sent as it, so it keeps its base.
        self.lakefile = self.directory / "lakefile.toml"
        # The base this folder was last connected to, written as it disconnects: only
        # named in a refusal of another. Beside the journal, so older clients read it.
        self.last_base = self.directory / "last-base"
        # The project folder each command holding a lock began with, in that command's
        # own thread: its journal is written there alone, never in a folder put at its
        # path since, whatever another command of this session holds.
        self._command = threading.local()

    @contextmanager
    def _locked(self, folder: Pin | None = None) -> Iterator[dict[str, Any]]:
        """The journal, under the project's lock: read from and written to ``folder`` (by
        default, the one at the project's path now) alone."""
        if os.name != "posix":
            raise SessionError("project sessions require macOS, Linux or WSL")
        import fcntl

        try:
            # Its lakefile too, if it has one now: no file is written, nor journal
            # kept, once Lake would read another.
            held, installed = folder or Pin.now(self.root), False
            # Nothing is made in a folder put in its place.
            held.check()
        except ProjectError as error:
            raise _Unentered(str(error)) from None
        before = getattr(self._command, "folder", None)
        try:
            self.directory.mkdir(mode=0o700, exist_ok=True)
            if self.directory.is_symlink() or not self.directory.is_dir():
                raise SessionError(".leanwarp must be a directory, not a symlink")
            _ignore_in_git(self.directory)
            fd = os.open(self.directory / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except (OSError, SessionError):
            # Its folder gone or replaced meanwhile is that, not a problem of .leanwarp.
            try:
                held.check()
            except ProjectError as error:
                raise _Unentered(str(error)) from None
            raise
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
            try:
                held.check()
                self._command.folder, installed = held, True
                state = self._read()
                self._bind_account(state)
            except ProjectError as error:
                # Its folder replaced before the journal was handed over (by the lock,
                # an account request or the cache write): nothing of it was entered.
                raise _Unentered(str(error)) from None
            yield state
        finally:
            if installed:
                self._command.folder = before
            os.close(fd)

    def _read(self) -> dict[str, Any]:
        return _read_journal(self.path, self.cloud.base_url)

    def _bind_account(self, state: dict[str, Any]) -> None:
        """Refuse a journal another account connected. A key belongs to one account: a
        binding this key made to the saved account needs no request; otherwise the
        account is read and compared."""
        saved = state.get("owner_id")
        binding = getattr(self.cloud, "account_binding", None)
        if (
            isinstance(saved, str)
            and binding is not None
            and (proof := binding(saved)) is not None
            and hmac.compare_digest(str(self._cached("account")).encode(), proof.encode())
        ):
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

    def _sources(self, state: Mapping[str, Any], *, confirm: bool = True) -> Sources:
        """The project's files and what they change over its base; nothing is sent
        that could not be. Within `_one_scan`, a read like the last one reuses it for
        every file whose status says it has not changed."""
        base = _base(state)
        supplied = state.get("input_observations", {})
        directories = None if base is None else base["directories"]
        scans: dict[Any, Sources] | None = getattr(self._command, "scans", None)
        key = (
            base and base["sha256"],
            tuple(sorted(supplied)),
            None if directories is None else tuple(directories),
        )
        sources = read_sources(
            self.root,
            base=self._listing(state).digests if base is not None else {},
            supplied=supplied,
            directories=directories,
            confirm=confirm,
            # A project over a base is a Lake project, whatever its lakefile is doing.
            lake=None if base is None else True,
            previous=scans.get(key) if scans is not None and confirm else None,
        )
        sources.refuse_problems()
        sources.refuse_oversize()
        if scans is not None and confirm:
            scans.clear()
            scans[key] = sources
        return sources

    @contextmanager
    def _one_scan(self) -> Iterator[None]:
        """This thread's reads of the project, while it holds, reuse the last one."""
        self._command.scans = {}
        try:
            yield
        finally:
            self._command.scans = None

    def _held(self, state: Mapping[str, Any]) -> list[str]:
        """Every file the workspace holds at the journal's revision: its base's files
        it has not deleted, even one its environment's build also read, and its own
        but those the environment supplies."""
        changes: Mapping[str, str | None] = state["files"]
        supplied = set(state.get("input_observations", {}))
        held = set(self._base_paths(state))
        held |= {path for path, digest in changes.items() if digest is not None} - supplied
        held -= {path for path, digest in changes.items() if digest is None}
        return sorted(held)

    def _base_paths(self, state: Mapping[str, Any]) -> Collection[str]:
        """The connected base's paths, or none without a base."""
        return self._listing(state).digests.keys() if _base(state) is not None else ()

    def _listing(self, state: Mapping[str, Any], *, save: bool = True) -> Listing:
        """The connected base's file list, with the digest the journal names: saved
        here for later, unless not ``save``."""
        sha256 = state["base"]["sha256"]
        saved = _read_listing(self.listing, sha256)
        if saved is None:
            environment = str(state["environment"][0])
            saved = Listing.read(self.cloud.environment_base(environment), sha256)
            if save and self.directory.is_dir():
                with suppress(OSError):
                    self._write(self.listing, saved.document)
        return saved

    def _connected_lakefile(self) -> bytes | None:
        try:
            fd = os.open(self.lakefile, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as stream:
            regular = stat.S_ISREG(os.fstat(fd).st_mode)
            raw = stream.read(_MAX_LAKEFILE_BYTES + 1) if regular else b""
        return raw if 0 < len(raw) <= _MAX_LAKEFILE_BYTES else None

    def _keep_lakefile(self, project: Path | None, inputs: Mapping[str, str]) -> None:
        """Keep the `lakefile.toml` the environment was made from, if it is the one in
        the project now; one only like it leaves the kept one as it is."""
        digest = inputs.get("lakefile.toml")
        if project is None or digest is None:
            return
        try:
            current = (project / "lakefile.toml").read_bytes()
        except OSError:
            return
        if lakefile_part(current) == digest:
            with suppress(OSError):
                self._write(self.lakefile, current)

    def _synced(self, state: Mapping[str, Any], path: str) -> str | None:
        """The digest of the file the workspace holds at ``path``: its change, or else
        its base's file."""
        if path in state["files"] or _base(state) is None:
            digest: str | None = state["files"].get(path)
            return digest
        return self._listing(state).digests.get(path)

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

    def _cache(self, name: str, value: Any, folder: Pin | None = None) -> None:
        """Save a value for `_cached`. After the lock, ``folder`` is the one the command
        held: saved only there, never through a link, or else left out."""
        cache = {key: self._cached(key) for key in ("account", "finished_operation") if key != name}
        cache[name] = value
        if folder is not None:
            # Once its contents are read, right before it is written.
            try:
                folder.check()
            except ProjectError:
                return
            if self.directory.is_symlink():
                return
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

    def _in_folder(self) -> None:
        """Refuse to write once another folder is at the project's path than the one
        the command holding the lock began with, or a connect's lakefile went."""
        if (folder := getattr(self._command, "folder", None)) is not None:
            folder.check()

    def _write(self, path: Path, raw: bytes) -> None:
        """Replace a file in .leanwarp atomically and durably."""
        self._in_folder()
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
            inputs = (state or {}).get("inputs")
            if isinstance(inputs, dict) and self._connected_lakefile() is None:
                # Connected before this folder kept its lakefile.toml: kept now, if it
                # is still the one the environment was made from.
                self._keep_lakefile(lake_root(self.root), inputs)
            # A connected project may have deleted its last file and still sync that.
            return project_inputs(
                self.root,
                default_toolchain=lambda: connected,
                allow_empty=True,
                mathlib=_mathlib(state or {}),
                libraries=(state or {}).get("libraries", ()),
                lakefile_like=self._connected_lakefile(),
            )
        return project_inputs(
            self.root,
            default_toolchain=lambda: newest_toolchain(
                listed_toolchains(self.cloud.versions(), require_mathlib=True)
            ),
        )

    def _environment(self, state: dict[str, Any]) -> ProjectInputs:
        """Refuse to run a project whose toolchain, lakefile, lockfile or path
        dependencies changed since it connected: they define its environment. The
        inputs read are returned."""
        inputs = self._inputs(state)
        changed = self._changed_environment(state, inputs)
        if changed is None:
            return inputs
        if changed and _base(state) is not None:
            raise SessionError(base_changed(changed, connected=True), code="base.changed")
        raise SessionError(
            "the project's toolchain, lakefile, lockfile or path dependencies changed "
            "since it was connected; run `leanwarp stop`, `leanwarp disconnect` and "
            "`leanwarp connect`"
        )

    def _changed_environment(
        self, state: Mapping[str, Any], inputs: ProjectInputs
    ) -> list[str] | None:
        """What changed since the project connected, as far as its journal names it;
        None if nothing did."""
        journal = state.get("environment")
        if not isinstance(journal, list) or len(journal) != 3:
            return []
        if not inputs.plain and _base(state) is None:
            # Connected before a project's own files were part of its environment.
            return []
        changed = changed_observations(self.root, state.get("input_observations", {}))
        if inputs.digest != journal[1]:
            then, now = state.get("inputs", {}), {} if inputs.plain else inputs.parts
            changed += [name for name in {**then, **now} if then.get(name) != now.get(name)]
        elif not changed:
            return None
        return sorted(changed)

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
        if (
            result.get("operation_id") != state.get("operation_id")
            or (
                revision is not None
                and (type(result.get("revision")) is not int or result["revision"] != revision)
            )
            or not _same_base(state, result)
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
        if not _same_base(state, result):
            raise SessionError(f"operation {operation_id} ran on another base than this project's")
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
        base: str | None = None,
        new_base: bool = False,
        build: bool = True,
    ) -> dict[str, Any]:
        """Connect the project to a workspace. A new environment build uses prepaid
        credit separately from the workspace cap. ``progress`` reports build changes.

        A Lake project's own files are built with it once, as its base: the first
        connect builds the base named ``default``, and later ones use it. The workspace
        holds only what differs from the base, so its files can be any branch's.
        ``new_base`` builds a new base from the files as they are, for the connects
        after it; a connected project keeps its own base until it disconnects. ``base`` names a
        separate base, such as one for a pull request's code, and never moves
        ``default``. With ``build`` false nothing is built: there must be a base.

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
        ``stop(delete=True)`` then deletes it, as a CI job's last step should. It builds
        nothing, unless ``base`` names a separate base.

        Connecting also asks for the workspace's worker to start, without waiting:
        it is charged from when it is ready, and stops when idle like any other. This
        never happens in CI (``CI`` set) or with ``LEANWARP_EARLY_START=off``.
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
        project = lake_root(self.root)
        lake = project is not None
        if project is not None and libraries:
            # Before a build that would only find it out.
            refuse_unknown_libraries(project, libraries)
        # The project's folder itself, and in a Lake project its lakefile, from here on:
        # every journal write checks them, through the workspace's creation.
        folder = Pin.at(self.root, lake=project == self.root).via(self._asked)
        pin = (
            folder
            if project == self.root
            else Pin.at(project).via(self._asked)
            if project is not None
            else None
        )
        action = self._base_action(
            base,
            lake=lake,
            new_base=new_base,
            build=build and workspace_id is None,
            ephemeral=ephemeral,
        )
        if retry and action == "reuse" and lake:
            raise UsageError("this connect builds nothing, so there is no build to retry")
        # Every attempt of every request from here, reads included, is for this folder:
        # the lock's account lookup too.
        with self.cloud.attempts_checked(folder.check), self._locked(folder) as state:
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
                connected_base = _base(state)
                # A connected project keeps its base, one whose creation this connect
                # just recovered as well: nothing says where its base's name points now.
                if new_base or (base is not None and base != (connected_base or {}).get("name")):
                    raise SessionError(
                        "a connected project keeps its base; run `leanwarp stop` and `leanwarp "
                        "disconnect`, then connect to the other base"
                    )
                if libraries is not None and sorted(set(libraries)) != state.get("libraries", []):
                    raise SessionError(
                        "this project is connected with other libraries; run `leanwarp stop`, "
                        "`leanwarp disconnect` and `leanwarp connect` with the ones you need "
                        "(and `--new-base`, since they change the project's base)"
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
                return self._start_early(state, workspace)
            if workspace_id is None and max_spend_microusd is not None:
                # Before any build: the environment is billed whether or not a worker runs.
                _check_hold(self.cloud, max_spend_microusd, resource_profile, max_resource_profile)
            # A workspace named by its ID keeps the environment it was made in, whatever
            # its base's name holds since.
            attached = (
                self._workspace_environment(workspace_id, max_spend_microusd)
                if workspace_id is not None and action == "reuse"
                else None
            )
            if attached is not None:
                # The environment is chosen by its ID alone; a base given is only its
                # label here, as the service names it in its answer.
                base = base or attached["base"]["name"]
            selected = sorted(set(libraries or ()))
            try:
                environment = self.cloud.connect_environment(
                    self.root,
                    retry=retry,
                    timeout=timeout,
                    progress=progress,
                    libraries=selected,
                    mathlib=mathlib,
                    base=base or DEFAULT_BASE,
                    base_action=action,
                    # The project as it was when this began, at every read and request.
                    lake=pin or folder,
                    attached=attached,
                    lakefile_like=self._connected_lakefile(),
                )
            except LeanWarpCloudError as error:
                message = error.message
                if error.code == "base.missing":
                    named = f"the base `{base or DEFAULT_BASE}`"
                    message = message.replace("the base this connect names", named, 1)
                # Only a hint: a connect without --base still means the default base.
                last = self._last_base()
                if error.code in ("base.changed", "base.missing") and last not in (
                    None,
                    base or DEFAULT_BASE,
                ):
                    message += f". This folder last connected with `--base {last}`"
                if message == error.message:
                    raise
                raise reworded(error, message) from None
            self._in_folder()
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
            state["files"] = {}
            state["environment"] = journal
            for key in ("base", "inputs"):
                state.pop(key, None)
            # As the inputs connected were read, whatever the checkout became since.
            if environment["lake"]:
                state["base"] = _environment_base(environment)
                state["inputs"] = environment["inputs"]
                self._keep_lakefile(project, environment["inputs"])
                # Checked before a workspace depends on it.
                self._listing(state)
            # What the first sync would refuse, before a worker is started for it.
            sources = self._sources(state, confirm=False)
            missing = sorted(path for path, digest in sources.changes.items() if digest is None)
            note = {"note": _missing_note(state, missing)} if missing else {}
            if workspace_id is not None:
                attached = self._attach(state, journal, workspace_id, max_spend_microusd)
                return {**self._start_early(state, attached), **note}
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
            workspace = self._start_early(state, workspace)
            return {**workspace, "environment": _environment_report(environment), **note}

    def _base_action(
        self, base: str | None, *, lake: bool, new_base: bool, build: bool, ephemeral: bool
    ) -> BaseAction:
        """What a connect may do about the base it names, in a Lake project or not."""
        if base is not None and BASE_NAME.fullmatch(base) is None:
            raise UsageError("a base name is 1 to 64 letters, digits, dots, hyphens or underscores")
        if not lake:
            if base is not None or new_base:
                raise UsageError("only a Lake project has a base; plain Lean files have none")
            return "reuse"
        # An ephemeral workspace is a CI job's, often running a pull request's code: it
        # builds only a base of its own, never the one everyone else connects to.
        if ephemeral and base in (None, DEFAULT_BASE):
            if new_base:
                raise UsageError(
                    "an ephemeral connect does not move the default base; name a separate one "
                    "with --base NAME"
                )
            build = False
        if new_base and not build:
            raise UsageError("a new base is a build; this connect builds nothing")
        return "new" if new_base else "first" if build else "reuse"

    def _start_early(self, state: Mapping[str, Any], workspace: dict[str, Any]) -> dict[str, Any]:
        """Ask for the worker the first operation will use, without waiting for it.

        Returns the workspace as that leaves it. Only a hint: a refused or lost
        request changes nothing, and the first operation starts the worker itself
        and reports any problem.
        """
        workspace_id, started = self._workspace(state), None
        observed = workspace.get("updated_at")
        if early_start_enabled() and isinstance(observed, str):
            # No worker is started for a folder put at the project's path meanwhile.
            self._in_folder()
            try:
                started = self.cloud._request(
                    "POST",
                    f"workspaces/{workspace_id}/start",
                    body={"expected_updated_at": observed},
                    deadline=time.monotonic() + _EARLY_START_SECONDS,
                    retry=False,
                )
            except ProjectError:
                # The folder moved: that the caller must hear.
                raise
            except LeanWarpError:
                pass
        if isinstance(started, dict) and started.get("workspace_id") == workspace_id:
            return {**workspace, **started}
        return workspace

    def _workspace_environment(
        self, workspace_id: str, max_spend_microusd: int | None
    ) -> dict[str, Any] | None:
        """The environment workspace ``workspace_id`` was made in, if it has a base: read
        before anything else, as this account's, under the cap asked for."""
        workspace = self.cloud.workspace(workspace_id)
        if workspace.get("workspace_id") != workspace_id:
            raise SessionError("LeanWarp returned a different workspace; try again")
        _check_cap(workspace, max_spend_microusd)
        environment_id = workspace.get("environment_id")
        if not isinstance(environment_id, str):
            # Made before project environments: attaching refuses it.
            return None
        environment = self.cloud.environment(environment_id)
        if environment.get("environment_id") != environment_id:
            raise SessionError("LeanWarp returned a different environment; try again")
        base = environment.get("base")
        if not (
            isinstance(base, dict)
            and isinstance(base.get("name"), str)
            and isinstance(base.get("sha256"), str)
        ):
            # Plain Lean files: the toolchain's environment, which no other checkout moves.
            return None
        return environment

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
        revision, remote = self._manifest(state, workspace_id)
        files, changes = self._baseline(state, remote, tracked=())
        state.update(workspace_id=workspace_id, revision=revision, files=files)
        self._save(state)
        return {**workspace, "connected_existing": True, **changes}

    def _manifest(
        self, state: Mapping[str, Any], workspace_id: str
    ) -> tuple[int, dict[str, str | None]]:
        """The workspace's committed revision and each file's SHA-256: over a base, only
        its changes, with None for a file it deleted."""
        remote = self.cloud.workspace_files(workspace_id)
        files = remote.get("files")
        base = _base(state)
        if (
            remote.get("workspace_id") != workspace_id
            or type(remote.get("revision")) is not int
            or not 0 <= remote["revision"] <= 2**31 - 1
            or remote.get("base_sha256") != (base and base["sha256"])
            or not isinstance(files, dict)
            or not all(
                isinstance(path, str) and (_sha256(digest) or (digest is None and base))
                for path, digest in files.items()
            )
        ):
            raise SessionError("LeanWarp's file list was incomplete; try again")
        return remote["revision"], dict(files)

    def _baseline(
        self,
        state: Mapping[str, Any],
        remote: Mapping[str, str | None],
        *,
        tracked: Collection[str],
    ) -> tuple[dict[str, str | None], dict[str, list[str]]]:
        """The baseline adopting ``remote`` gives this project, and what the next sync does.

        Removing a file this project tracked, or one its base has, is an edit the next
        sync publishes. A file it never had says nothing about the workspace's copy,
        which may be beyond a partial checkout or a teammate's new work, so that copy
        stays.
        """
        sources = self._sources(state)
        known = {*sources.files, *sources.changes, *tracked}
        remote_only = {name for name in remote if name not in known}
        files = {name: digest for name, digest in remote.items() if name not in remote_only}
        upload, delete, restore = _update(state, sources, files)
        return files, {
            "upload": upload,
            "delete": delete,
            **({"restore": restore} if _base(state) is not None else {}),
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
        connected = bool(state.get("workspace_id"))
        base = _base(state) if connected else None
        report.update(
            _project_report(
                self.root,
                inputs,
                versions,
                # Read only: the doctor writes nothing.
                base=None if base is None else self._listing(state, save=False).digests,
                supplied=state.get("input_observations", {}) if connected else (),
                # As a sync scans: with the path dependencies the base was built with.
                directories=None if base is None else base["directories"],
            )
        )
        if not state.get("workspace_id"):
            return report
        owner = self.cloud.owner_id()
        if not isinstance(owner, str) or not owner or owner != state.get("owner_id", owner):
            raise SessionError("this project belongs to another account; restore its credentials")
        try:
            changed = self._changed_environment(state, inputs)
        except ProjectError as error:
            return {**report, "compatible": False, "message": str(error)}
        if changed is not None:
            return {
                **report,
                "compatible": False,
                "message": (
                    base_changed(changed, connected=True)
                    if changed and _base(state) is not None
                    else "the project's toolchain, lakefile, lockfile or path dependencies "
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

    def _source_update(
        self, state: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, str | None]]:
        """The update this project's sources need, or None, and the changes it leaves
        the workspace with, by hash."""
        _check_apply_recovery(self.directory)
        workspace = self._workspace(state)
        self._environment(state)
        # Files the configuration read are supplied by the environment as the
        # build read them, not by workspace sources. Validate their observations
        # above before omitting them. A listed directory fixes its entries, not the contents
        # of every source below it, so exclude only exact observed paths.
        sources = self._sources(state)
        upload, delete, restore = _update(state, sources, state["files"])
        if not (upload or delete or restore):
            return None, sources.changes
        update: dict[str, Any] = {
            "workspace_id": workspace,
            "expected_revision": state["revision"],
            "files": {path: sources.texts[path] for path in upload},
            "delete_paths": delete,
        }
        if restore:
            update["restore_paths"] = restore
        return update, sources.changes

    def submit(
        self,
        kind: str,
        payload: Mapping[str, Any],
        *,
        resource_profile: str | None = None,
        timeout_seconds: int | None = None,
        retention: Retention | None = None,
        _pinned: _Pin | None = None,
        _folder: Pin | None = None,
    ) -> dict[str, Any]:
        """Sync acknowledged source, then submit without hiding a second paid operation.

        ``_pinned`` submits only in that workspace, on that base, at that revision, with
        nothing to sync: otherwise nothing is sent and ``_Superseded`` is raised.
        ``_folder`` is the project folder to submit from: never another put at its path
        since."""
        if _folder is not None:
            # Before anything else reads the path, whatever is at it now.
            try:
                _folder.check()
            except ProjectError as error:
                raise _Unentered(str(error)) from None
        with _superseding(_pinned):
            _refuse_subfolder(self.root)
        if kind not in OPERATION_KINDS:
            raise UsageError(f"{kind!r} is not a LeanWarp operation")
        if retention is not None and retention not in RETENTIONS:
            raise UsageError('retention must be "standard" or "short"')
        _check_timeout(timeout_seconds)
        timeout_seconds = execution_timeout(kind, payload, timeout_seconds)
        named = payload.get("files") if kind == "check_files" else [payload.get("file")]
        for file in named if isinstance(named, list | tuple) else ():
            if isinstance(file, str) and (problem := module_path_problem(file)) is not None:
                raise ProjectError(problem)
        try:
            json.dumps(dict(payload), allow_nan=False)
        except ValueError as error:
            raise UsageError(
                "the payload holds NaN or infinity, which JSON cannot carry"
            ) from error
        with self._locked(_folder) as state:
            # Nothing pending is replayed for a pinned submission elsewhere.
            if _pinned is not None and _pin(state) != _pinned:
                raise _Superseded
            if _pinned is not None and state.get("pending") is not None:
                with _superseding(_pinned):
                    self._environment(state)
            # A request another command left is settled first; one that cannot be
            # sent again on this configuration stays in the journal to recover.
            with _superseding(_pinned):
                settled = self._settle(state)
                update, hashes = self._source_update(state)
            if _pinned is not None and (update is not None or _pin(state) != _pinned):
                raise _Superseded
            if (
                kind == "check_files"
                and isinstance(named, list | tuple)
                and all(isinstance(path, str) for path in named)
            ):
                self._refuse_unheld(state, named, hashes, update)
            # The options are read from the very lakefile the environment was judged by.
            with _superseding(_pinned):
                options = self._environment(state).lean_options.applied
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
                        "`leanwarp cancel` first",
                        code="operation_running",
                    )
            if update is None:
                return self._request(state, "submit", body, pinned=_pinned)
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
        _pinned: _Pin | None = None,
        _folder: Pin | None = None,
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
        # The folder it submits from, and the only one it notes the result in.
        folder = _folder or Pin.now(self.root)
        operation = self.submit(
            kind,
            payload,
            resource_profile=resource_profile,
            timeout_seconds=timeout_seconds,
            retention=retention,
            _pinned=_pinned,
            _folder=folder,
        )
        if wait_seconds == 0 or operation.get("state") in _TERMINAL_STATES:
            self._note_finished(operation, folder)
            return operation
        submitted: dict[str, Any] = {
            "operation_id": operation["operation_id"],
            "operation_revision": operation["revision"],
        }
        if operation.get("base_sha256") is not None:
            submitted["base"] = {"sha256": operation["base_sha256"]}
        # Poll this exact operation without the project lock, which another local
        # command may hold; the receipt check below binds the result to it.
        try:
            latest = self.cloud.wait(operation["operation_id"], timeout=wait_seconds)
        except OperationTimeout as error:
            latest = error.operation or operation
        except (LeanWarpTransportError, LeanWarpCloudError):
            latest = operation
        latest = self._checked_operation(submitted, latest)
        self._note_finished(latest, folder)
        return latest

    def _note_finished(self, operation: Mapping[str, Any], folder: Pin) -> None:
        """Remember a finished operation so the next submission need not read it.

        It names the operation, so it applies only while that operation is this
        project's latest; an operation never runs again once it has finished. Noted
        after the lock, so only in ``folder``, the one the command held, and never
        through a link: otherwise it is left out, as the cache only saves requests.
        """
        if operation.get("state") in _TERMINAL_STATES:
            self._cache("finished_operation", operation.get("operation_id"), folder)

    def _request(
        self,
        state: dict[str, Any],
        method: str,
        arguments: dict[str, Any],
        *,
        hashes: Mapping[str, str | None] | None = None,
        idempotency_key: str | None = None,
        pinned: _Pin | None = None,
    ) -> dict[str, Any]:
        pending = {
            "method": method,
            # Own the JSON snapshot before saving or sending it. Caller-owned
            # lists and dictionaries must not diverge from the durable intent.
            "arguments": json.loads(json.dumps(arguments, ensure_ascii=False, allow_nan=False)),
            "idempotency_key": idempotency_key or uuid4().hex,
            "hashes": None if hashes is None else dict(hashes),
        }
        state["pending"] = pending
        # Nothing is sent yet: a pinned batch that cannot record it stops there.
        with _superseding(pinned):
            self._save(state)
        return self._replay(state, pinned=pinned)

    def _replay(
        self, state: dict[str, Any], *, deliberate: bool = False, pinned: _Pin | None = None
    ) -> dict[str, Any]:
        """Send the journaled request. A resend of a pinned submission whose
        configuration changed raises ``_Superseded``; the journal keeps the request."""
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
        # Work never starts on inputs that changed since connecting, not even through a
        # resend within this command; `recover` resends deliberately.
        checked = method in {"submit", "run"} and not deliberate
        # Nothing is sent, not even once, for a folder put at the project's path.
        with _superseding(pinned if checked else None):
            self._in_folder()
        try:
            if method == "reconcile_upload":
                return self._reconcile_upload(state, pending)
            if method == "create_workspace":
                # Replay the exact creation body, including older journals that
                # omit defaults. Adding or stripping a cap changes its identity.
                # Never resent once another folder is at the project's path.
                with self.cloud.resends_checked(self._in_folder):
                    result = self.cloud._request(
                        "POST",
                        "workspaces",
                        body=pending["arguments"],
                        idempotency_key=pending["idempotency_key"],
                    )
            else:

                def check() -> None:
                    # Nor resent once another folder is at the project's path.
                    with _superseding(pinned if checked else None):
                        self._in_folder()
                        if checked:
                            self._environment(state)

                with self.cloud.resends_checked(check):
                    result = getattr(self.cloud, method)(
                        **pending["arguments"], idempotency_key=pending["idempotency_key"]
                    )
        except LeanWarpCloudError as error:
            # Definite rejection has no accepted effect. Auth/transient/ambiguous
            # errors keep the intent recoverable, including a rotated key later.
            if error.status in {400, 404, 409, 413, 422}:
                # A pinned batch that cannot record the refusal stops there, the
                # request still in the journal to settle.
                with _superseding(pinned):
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
            # Operations name their base; other receipts do not.
            or (method in ("submit", "run") and not _same_base(state, result))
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
        # Accepted: a pinned batch that cannot record it stops there, its request kept
        # in the journal as it was sent, to be recovered with the same key.
        with _superseding(pinned):
            if method in {"submit", "run"}:
                # Keep the exact request replayable until its apply binding is durable.
                # Replaying after either write is interrupted uses the same key.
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
                **{key: arguments[key] for key in ("workspace_id", "expected_revision")},
                # What the update leaves out of the workspace's own files: over a base,
                # a deletion is one of them and a restored file is not.
                "delete_paths": arguments.get("restore_paths", [])
                if _base(state) is not None
                else arguments["delete_paths"],
            },
            "idempotency_key": pending["idempotency_key"],
            "hashes": pending["hashes"],
        }
        self._save(state)
        try:
            self._replay(state)
        except ProjectError:
            # Its folder moved: nothing more is done for it, and the read stays saved.
            raise
        except LeanWarpError:
            pass

    def _reconcile_upload(
        self, state: dict[str, Any], pending: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Adopt a rejected request's upload if the service holds what it asked for,
        and beside it only files this project never had (as `_baseline` keeps them out):
        another checkout's change to one it has, or to its base's, would leave the
        baseline while the workspace still holds it."""
        workspace_id = pending["arguments"]["workspace_id"]
        revision, files = self._manifest(state, workspace_id)
        expected = pending["hashes"]
        others = files.keys() - expected.keys()
        if (
            files.items() >= expected.items()
            and not (files.keys() & set(pending["arguments"]["delete_paths"]))
            and not others & {*state["files"], *self._base_paths(state)}
            and not any(os.path.lexists(self.root / path) for path in others)
        ):
            state["revision"], state["files"] = revision, expected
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
        """The workspace and an operation: the latest, or the one named. A folder
        never connected is told so, and left as it was."""
        if not os.path.lexists(self.directory):
            self._workspace({})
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
            target, folder = self._target(state, operation_id), self._command.folder
        # Do not hold the project lock while polling; another process may cancel.
        try:
            latest = self._checked_named(
                state, operation_id, self.cloud.wait(target, timeout=timeout)
            )
        except LeanWarpCloudError as error:
            if error.status == 404 and error.code == "not_found":
                raise SessionError(_OPERATION_EXPIRED) from error
            raise
        self._note_finished(latest, folder)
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
                        "`leanwarp cancel` first",
                        code="operation_running",
                    )
            workspace = self.cloud.workspace(workspace_id)
            give_up = time.monotonic() + _STOPPING_WAIT_SECONDS
            while workspace.get("state") == "stopping" and (left := give_up - time.monotonic()) > 0:
                time.sleep(min(_STOPPING_POLL_SECONDS, left))
                workspace = self.cloud.workspace(workspace_id)
            if workspace.get("state") == "stopping":
                raise SessionError(
                    "the workspace is still stopping; wait until `leanwarp status` shows its "
                    "state as `stopped`, then disconnect"
                )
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

    def _last_base(self) -> str | None:
        """The base name this folder last connected with, if it holds one."""
        try:
            fd = os.open(self.last_base, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(65) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
        name = raw.decode("ascii", "replace")
        return name if BASE_NAME.fullmatch(name) else None

    def _mark_ephemeral(self, mark: dict[str, str]) -> None:
        self._write(self.ephemeral, json.dumps(mark).encode("utf-8"))

    def _ephemeral_matches(self, state: Mapping[str, Any]) -> bool:
        """Whether the mark names this project's connected workspace."""
        workspace = state.get("workspace_id")
        return isinstance(workspace, str) and self._ephemeral_mark() == {"workspace_id": workspace}

    def _forget(self, state: dict[str, Any]) -> None:
        """Disconnect: forget the workspace, and any request that named it."""
        if (base := _base(state)) is not None:
            # Only a hint for a later refusal: a disconnect never fails for it.
            with suppress(OSError):
                self._write(self.last_base, base["name"].encode("utf-8"))
        for key in ("workspace_id", "revision", "operation_id", "operation_revision", "base"):
            state.pop(key, None)
        state["files"] = {}
        state["pending"] = None
        self._save(state)
        # Removed only from the folder the command holds: never another put in its place.
        for path in (self.listing, self.ephemeral):
            self._in_folder()
            path.unlink(missing_ok=True)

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
            synced = self._synced(state, file) if isinstance(file, str) else None
            if result is None or not isinstance(file, str) or synced is None:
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
            current, digest = None, None
            if (
                file in self._sources(state).files
                and (raw := read_file(self.root, file)) is not None
            ):
                current, digest = raw.decode("utf-8"), hashlib.sha256(raw).hexdigest()
            # An earlier apply whose response was lost can have uploaded the edit;
            # settling recorded that upload, so only other changed files remain.
            if operation.get("revision") != state["revision"] and not (
                digest == promised and synced == promised
            ):
                raise SessionError(
                    "files were uploaded after this result was computed; run it again"
                )
            # Fail on a changed toolchain before the file is written, not after.
            self._environment(state)
            if digest == promised:
                pass  # Written by an earlier apply whose upload did not finish.
            elif digest == synced and current is not None:
                try:
                    edited = edited_source(str(kind), result, current)
                except EditError as error:
                    raise SessionError(str(error)) from None
                # Written only into the folder this command holds.
                self._in_folder()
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
            revision, remote = self._manifest(state, workspace)
            if revision != state["revision"]:
                raise SessionError(
                    f"the workspace is at revision {revision}, ahead of this project's "
                    f"revision {state['revision']}; run `leanwarp reconcile`, then "
                    "`leanwarp prune` again"
                )
            sources = self._sources(state)
            remote_only = sorted(
                remote.keys() - sources.files.keys() - sources.changes.keys() - set(state["files"])
            )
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
                    # The base has none of them, so over one they simply stop being changes.
                    **(
                        {"delete_paths": remote_only}
                        if _base(state) is None
                        else {"delete_paths": [], "restore_paths": remote_only}
                    ),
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
        # Every request attempt, retries included, is for the folder it locked.
        with self.cloud.attempts_checked(self._in_folder), self._locked() as state:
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
                except ProjectError:
                    # Another checkout took the project's path: nothing more is sent
                    # for this one.
                    raise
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
        self,
        *,
        strict: bool = True,
        timeout_seconds: int | None = None,
        file_timeout: int | None = None,
        cache: bool = True,
        every_file: bool = False,
        progress: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Check this project's Lean files, as one result.

        Over a base, they are the files of the modules its build built or tried (its
        libraries, as `lake build` builds them), and every file changed or added since:
        the others the workspace holds are not checked, and ``outside_build`` counts
        them. Otherwise, or with ``every_file``, they are every file the project
        uploads; its top-level ``.gitignore`` and ``.leanwarpignore`` leave others out.

        Files go in sorted order, up to 64 to a ``check_files`` operation, each run
        to completion before the next, since a workspace runs one operation at a
        time. ``file_timeout`` bounds each file's own Lean work, in seconds (the
        operations' default, 60, when None); ``timeout_seconds`` bounds each
        operation (a strict one's default is `STRICT_CHECK_SECONDS`). The counts
        (`passed`, `failed`, `timed_out`, `infrastructure_failures`,
        `not_checked`) count every file once: a file
        an operation did not report on, because it failed or was cancelled, is
        `not_checked`. A batch the workspace's spending cap or the account's
        credit stopped counts the rows it kept, and the batches stop there, with
        ``stopped`` saying why. ``status`` is ``ok``, ``failed`` (a file was refused) or
        ``incomplete``, and ``success`` and ``decided`` follow it as for one
        ``check_files`` operation. Both are null if an operation outlived its
        wait (see `block_seconds`); its files and the rest are then
        ``not_checked``, and ``running`` names it. A file whose path is no module
        LeanWarp can check is ``not_checked`` too, and ``cannot_check`` lists it.
        If the project's configuration changes between batches, the rest are
        ``not_checked`` and ``stopped`` says why.

        A file that is ``timeout`` among a batch's other files, or whose own
        ``failure.retryable`` is true, is checked again on its own, once, after the
        batches (not one a batch's time limit left ``not_checked``): its row is then
        that check's, with ``rechecked`` set, except that a ``timeout`` stands when
        the file had no verdict alone either. ``hint`` says
        how to give files that timed out longer.
        ``progress``, when given, is told the counts so far after each operation.

        A strict check reuses this folder's record (see `check_cache`) unless not
        ``cache``: a file that passed before, with itself and every project file it
        imports unchanged and the same check identity, is ``ok`` with ``cached``
        set, and is not sent again. Either way it records its own passes. ``cached``
        counts the reused ones, within ``passed``, and then ``note`` says what such a
        result is worth: the record is a local speed-up, which anyone who can write
        the folder can change.
        """
        _refuse_subfolder(self.root)
        # Before the sync below: a refused batch must not have published edits first.
        _check_timeout(timeout_seconds)
        _check_file_timeout(file_timeout, timeout_seconds)
        timeout_seconds = execution_timeout("check_files", {"strict": strict}, timeout_seconds)
        state = self._read()
        if not state.get("workspace_id"):
            if not read_sources(self.root).files:
                raise UsageError("this project has no .lean files to check")
            self._workspace(state)
        # The files of one revision: synced now, then read back as the workspace holds
        # them, so a file added meanwhile is neither left out nor checked elsewhere.
        # One lock: another command reconnecting meanwhile gets no batch of this report.
        # The record's directory stays open for the run, and no longer. Each batch reads
        # the project again only where a file's status changed since the first read.
        with ExitStack() as closing:
            closing.enter_context(self._one_scan())
            with self._locked() as state:
                self._settle(state)
                self._sync(state)
                workspace, revision = self._workspace(state), state["revision"]
                pinned = _pin(state)
                held = self._held(state)
                built = None if every_file else self._built_files(state)
                # Every batch is of this folder, never a checkout put at its path since.
                folder = self._command.folder
                # Its record too: made while the lock holds this folder, and confirmed so.
                record = closing.enter_context(CheckCache(self.directory))
                folder.check()
                files: list[str] = []
                cannot_check: list[str] = []
                outside: list[str] = []
                for path in held:
                    if built is not None and path not in built and not state["files"].get(path):
                        outside.append(path)
                    else:
                        (files if module_path_problem(path) is None else cannot_check).append(path)
                # A build that compiles no file of the project checks none, as `lake build`.
                if not (files or cannot_check or outside):
                    raise UsageError("this project has no .lean files to check")
                # A run without the cache still records its passes for the next.
                identity = self._check_identity(workspace) if strict else None
                keys = {} if identity is None else self._file_keys(state, identity, files)
                cached = record.answers(keys) if cache else {}
            pending = [path for path in files if path not in cached]
            order = {path: number for number, path in enumerate(files)}

            def finish() -> None:
                """The report's last touches, however it ends: its rows in the project's
                order, and how to give files that timed out longer."""
                report["results"].sort(key=lambda entry: order.get(entry["file"], len(order)))
                if not report["timed_out"]:
                    return
                spent = file_timeout or 60
                if spent >= MAX_FILE_TIMEOUT_SECONDS:
                    report["hint"] = (
                        f"{report['timed_out']} file(s) used all {spent} seconds of Lean's work, "
                        "the most a file can have, so no longer time is possible"
                    )
                    return
                draft = "" if strict else " --draft"
                report["hint"] = (
                    f"{report['timed_out']} file(s) used all {spent} seconds of Lean's work "
                    f"they had: check one with `leanwarp check-files FILE{draft} --file-timeout "
                    f"{MAX_FILE_TIMEOUT_SECONDS}`, or all again with `leanwarp check --all{draft} "
                    f"--file-timeout {MAX_FILE_TIMEOUT_SECONDS}`"
                )

            def told() -> None:
                """The counts so far, to whoever watches; it changes nothing here."""
                if progress is not None:
                    with suppress(Exception):
                        progress({name: report[name] for name in ("files", *_COUNTS)})

            total = len(files) + len(cannot_check)
            report: dict[str, Any] = {
                "success": None,
                "decided": None,
                "kind": "check_all",
                "status": None,
                "strict": strict,
                "files": total,
                **dict.fromkeys(_COUNTS, 0),
                "not_checked": len(cannot_check),
                **({"cannot_check": cannot_check} if cannot_check else {}),
                **({} if built is None else {"outside_build": len(outside)}),
                "base_sha256": (_base(state) or {}).get("sha256"),
                "cached": len(cached),
                **({"note": _CACHED_NOTE} if cached else {}),
                "operations": [],
                "results": list(cached.values()),
            }
            report["passed"] += len(cached)

            def run(files: list[str]) -> dict[str, Any]:
                """One ``check_files`` operation of ``files``, waited for; one that
                outlived its wait comes back unfinished."""
                operation = self.submit_and_wait(
                    "check_files",
                    {
                        "files": files,
                        "strict": strict,
                        **({} if file_timeout is None else {"timeout": file_timeout}),
                    },
                    wait_seconds=0,
                    timeout_seconds=timeout_seconds,
                    _pinned=pinned,
                    _folder=folder,
                )
                if OperationOutcome(operation).terminal:
                    return operation
                try:
                    # Polled by its id, not through the journal: another command may
                    # disconnect meanwhile, and the checks below bind it to the pin.
                    finished = self.cloud.wait(
                        operation["operation_id"], timeout=block_seconds(timeout_seconds)
                    )
                except LeanWarpCloudError as error:
                    if error.status == 404 and error.code == "not_found":
                        raise SessionError(_OPERATION_EXPIRED) from error
                    raise
                except OperationTimeout:
                    return operation
                self._note_finished(finished, folder)
                return finished

            def stopped(error: Exception) -> bool:
                """Whether ``error`` ends the batches rather than the report: nothing of
                the batch was checked, and ``stopped`` says why where it can."""
                if isinstance(error, _Superseded):
                    # A file changed since: no batch is paid for that this report would
                    # not count.
                    if error.args:
                        report["stopped"] = error.args[0]
                    return True
                if isinstance(error, LeanWarpCloudError):
                    # Another checkout synced the workspace since: the rest would check
                    # other files than these. Or its operation holds the workspace.
                    if error.code == "workspace_busy":
                        report["stopped"] = str(error)
                    return error.code in ("revision_conflict", "workspace_busy")
                # Another command holds the project, its operation is still running, or
                # another checkout took its path: nothing of this batch was sent.
                if isinstance(error, _Unentered) or (
                    isinstance(error, SessionError)
                    and error.code in ("project_busy", "operation_running")
                ):
                    report["stopped"] = str(error)
                    return True
                return False

            def counted(operation: dict[str, Any], files: list[str]) -> list[Any] | None:
                """The operation's entries, if they count for this report; recorded."""
                outcome = OperationOutcome(operation)
                report["operations"].append(summary(reported(operation)))
                result = outcome.result or {}
                entries = result.get("results")
                counts = [result.get(name) for name in _COUNTS]
                valid = [count for count in counts if type(count) is int and count >= 0]
                completed = outcome.operation.get("state") == "completed"
                if not (
                    # A batch the money ran out on keeps the rows it finished, the
                    # rest `not_checked`, as a completed one has them all.
                    (completed or financially_stopped(operation))
                    # Another command may reconnect meanwhile: a batch counts only if it
                    # ran where the report says.
                    and outcome.operation.get("workspace_id") == workspace
                    and outcome.operation.get("base_sha256") == report["base_sha256"]
                    # A file edited since: the others were checked without it.
                    and outcome.operation.get("revision") == revision
                    and isinstance(entries, list)
                    and len(valid) == len(_COUNTS)
                    and sum(valid) == len(files) == len(entries)
                    and all(
                        isinstance(entry, dict)
                        and isinstance(entry.get("file"), str)
                        and isinstance(entry.get("status"), str)
                        for entry in entries
                    )
                    and sorted(entry["file"] for entry in entries) == sorted(files)
                    and all(
                        result[name] == sum(entry.get("status") in statuses for entry in entries)
                        for name, statuses in BATCH_COUNTERS.items()
                    )
                    and result.get("status")
                    == (
                        "failed"
                        if result["failed"]
                        else "ok"
                        if result["passed"] == len(files)
                        else "incomplete"
                    )
                ):
                    return None
                # Only a batch whose worker named the identity the keys were made
                # with: one that ran on another build vouches for nothing here.
                if completed and keys and outcome.operation.get("check_identity") == identity:
                    record.record_passes(keys, entries, operation["operation_id"])
                return entries

            # The files that ran beside others in their batch.
            shared: set[str] = set()
            for start in range(0, len(pending), MAX_BATCH_FILES):
                chunk = pending[start : start + MAX_BATCH_FILES]
                try:
                    operation = run(chunk)
                except (_Superseded, LeanWarpCloudError, SessionError, _Unentered) as error:
                    if not stopped(error):
                        raise
                    report["not_checked"] += len(pending) - start
                    break
                if not OperationOutcome(operation).terminal:
                    report.update(running=operation["operation_id"])
                    report["not_checked"] += len(pending) - start
                    report["operations"].append(summary(reported(operation)))
                    finish()
                    return report
                entries = counted(operation, chunk)
                if entries is None:
                    # A failed or cancelled operation, or one whose counts do not
                    # cover its files, checked nothing it can vouch for.
                    report["not_checked"] += len(chunk)
                else:
                    if len(chunk) > 1:
                        shared.update(entry["file"] for entry in entries)
                    report["results"].extend(entries)
                    for name, statuses in BATCH_COUNTERS.items():
                        report[name] += sum(entry["status"] in statuses for entry in entries)
                told()
                if financially_stopped(operation):
                    # The spending cap or the credit that stopped it would refuse the
                    # rest too, and their second looks.
                    report["stopped"] = _stopped_by(operation)
                    report["not_checked"] += len(pending) - start - len(chunk)
                    break
            else:
                # Checked again alone, once: a file that ran out of its own time beside
                # the batch's other files, which may only have been slowed by them (a
                # `timeout` only if it times out there too), and any whose own failure
                # says running it again can succeed, such as a worker's memory limit. A
                # file the batch's time limit cut off or never reached is `not_checked`
                # (`time_limit`): the batch's failure, not the file's, so it stays.
                again = [
                    index
                    for index, entry in enumerate(report["results"])
                    if (entry.get("status") == "timeout" and entry["file"] in shared)
                    or (entry.get("status") != "not_checked" and _retryable(entry.get("failure")))
                ]
                for index in again:
                    before = report["results"][index]
                    try:
                        operation = run([before["file"]])
                    except (_Superseded, LeanWarpError):
                        # The batches' rows stand: only this second look failed.
                        break
                    if not OperationOutcome(operation).terminal:
                        report.update(running=operation["operation_id"])
                        report["operations"].append(summary(reported(operation)))
                        finish()
                        return report
                    entries = counted(operation, [before["file"]])
                    if financially_stopped(operation):
                        report["stopped"] = _stopped_by(operation)
                    # A timeout stands unless the file had a verdict alone; any other row
                    # is the second try's, which says whether to try once more.
                    if entries is not None and (
                        before["status"] != "timeout" or entries[0]["status"] not in _NO_VERDICT
                    ):
                        (after,) = entries
                        report["results"][index] = {**after, "rechecked": True}
                        for name, statuses in BATCH_COUNTERS.items():
                            report[name] += (after["status"] in statuses) - (
                                before["status"] in statuses
                            )
                    told()
                    if "stopped" in report:
                        break
            finish()
            status = (
                "ok"
                if report["passed"] == total
                else "failed"
                if report["failed"]
                else "incomplete"
            )
            judgement = judge_batch(
                {"status": status, **{name: report[name] for name in _COUNTS}}, entries=total
            )
            report.update(status=status, success=judgement.success, decided=judgement.decided)
            return report

    def _refuse_unheld(
        self,
        state: dict[str, Any],
        named: Collection[str],
        changes: Mapping[str, str | None],
        update: Mapping[str, Any] | None,
    ) -> None:
        """Refuse, naming each, the files of ``named`` the workspace will not hold once
        ``changes`` are synced: not the service's `source_file_not_found`, which names
        none. A file only the workspace has, such as a teammate's, is held too."""
        held = set(self._held({**state, "files": changes}))
        missing = [path for path in dict.fromkeys(named) if path not in held]
        if missing:
            _, listed = self._manifest(state, self._workspace(state))
            there = {path for path, digest in listed.items() if digest is not None}
            # A deleted or restored change is not held after the sync, unless the base
            # holds it, which ``held`` says.
            gone = {
                *(update or {}).get("delete_paths", ()),
                *(update or {}).get("restore_paths", ()),
            }
            missing = [path for path in missing if path not in there - gone]
        if missing:
            raise ProjectError(
                f"not a file of this project: {', '.join(missing)}. Name each by "
                "its path from the project's folder; a file .gitignore or .leanwarpignore "
                "leaves out is not uploaded"
            )

    def _built_files(self, state: Mapping[str, Any]) -> frozenset[str] | None:
        """The base's files its build's modules are, as its environment names them;
        None without a base, or from a build that did not name them."""
        base = _base(state)
        if base is None:
            return None
        try:
            environment = self.cloud.environment(str(state["environment"][0]))
        except LeanWarpCloudError as error:
            # A key limited to its workspace may not read the environment: it checks
            # every file.
            if error.status == 403 and error.code == "leanwarp_key_scope_denied":
                return None
            raise
        project, named = environment.get("project"), environment.get("base")
        encoded = project.get("module_files") if isinstance(project, Mapping) else None
        if not (
            isinstance(encoded, str)
            and isinstance(named, Mapping)
            and named.get("sha256") == base["sha256"]
        ):
            return None
        paths = sorted(self._listing(state).files)
        try:
            bits = base64.b64decode(encoded, validate=True)
        except ValueError:
            return None
        if len(bits) != (len(paths) + 7) // 8:
            return None
        return frozenset(
            path for index, path in enumerate(paths) if bits[index // 8] & 0x80 >> index % 8
        )

    def _file_keys(
        self, state: dict[str, Any], identity: str, files: Collection[str]
    ) -> dict[str, str]:
        """Each of ``files`` the check cache can key at the journal's revision: read
        from the service's whole file list there, not this folder's, which leaves out
        files only the workspace holds."""
        try:
            inputs = self._environment(state)
            revision, listed = self._manifest(state, self._workspace(state))
            tree = dict(self._listing(state).digests) if _base(state) is not None else {}
        except (LeanWarpCloudError, LeanWarpTransportError, ProjectError, SessionError):
            return {}
        if revision != state["revision"]:
            return {}
        for path, digest in listed.items():
            if digest is None:
                tree.pop(path, None)
            else:
                tree[path] = digest
        options = {
            "strict": True,
            "lean_options": inputs.lean_options.applied,
            "environment_inputs": inputs.digest,
        }
        return file_keys(identity, options, files, tree, lambda path: read_file(self.root, path))

    def _check_identity(self, workspace: str) -> str | None:
        """The service's name for what a strict check here depends on besides the
        project's files, or None without one."""
        try:
            identity = self.cloud.workspace(workspace).get("check_identity")
        except (LeanWarpCloudError, LeanWarpTransportError):
            # Not reusing results is only slower.
            return None
        return identity if isinstance(identity, str) and identity else None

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
            revision, remote = self._manifest(state, workspace)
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


# Its requests can hold whole source files, and its backups whole files: never commit it.
_GITIGNORE = "# LeanWarp's local state for this project; never commit it.\n*\n"


def _ignore_in_git(directory: Path) -> None:
    """Give .leanwarp a .gitignore of its own, once: git then leaves the folder out.

    Written whole beside it, then linked into place only if none is there: a write
    that fails leaves nothing, and a user's own is kept."""
    if (directory / ".gitignore").exists():
        return
    try:
        fd, temporary = tempfile.mkstemp(prefix=".gitignore-", dir=directory)
    except OSError:
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(_GITIGNORE)
        os.chmod(temporary, 0o644)
        try:
            os.link(temporary, directory / ".gitignore")
        except OSError as error:
            # Only a filesystem without hard links, such as FAT or exFAT (EPERM, or
            # ENOSYS through FUSE), is given it another way: created, never over one.
            if error.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS}:
                return
            _create_whole(directory / ".gitignore")
    except OSError:
        # It cannot be written: git shows the folder, nothing else.
        pass
    finally:
        with suppress(OSError):
            os.unlink(temporary)


def _create_whole(path: Path) -> None:
    """Create ``path`` with the ignore rules, only if absent, removing it if the write
    does not finish, interrupted included."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(_GITIGNORE)
    except BaseException:
        with suppress(OSError):
            os.unlink(path)
        raise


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
                "inputs",
                "base",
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
    """Preview what would upload, from the local journal without signing in."""
    directory = Path(root) / ".leanwarp"
    state = _read_journal(directory / "session.json")
    base, supplied = _base(state), {}
    listing = None
    if state.get("workspace_id"):
        supplied = state.get("input_observations", {})
        if base is not None:
            listing = _read_listing(directory / "base.json", base["sha256"])
    plan = plan_upload(
        root,
        base=None if listing is None else listing.digests,
        environment_files=supplied,
        # As a sync scans: with the path dependencies the base was built with, as a
        # Lake project whatever its lakefile is doing.
        directories=None if base is None else base["directories"],
        lake=None if base is None else True,
    )
    if base is not None and listing is None and state.get("workspace_id"):
        # Without the base's listing, every file looks like a change.
        plan = replace(plan, notes=(*plan.notes, _LISTING_UNKNOWN))
    problem = subfolder_problem(root)
    return plan if problem is None else replace(plan, problems=(problem, *plan.problems))


_LISTING_UNKNOWN = (
    "the saved copy of the base's file list is missing or damaged, so every file is "
    "listed; the next sync fetches the list again and uploads only the changes"
)


class _Unentered(ProjectError):
    """A command that found another folder at the project's path when it took the
    lock: nothing of it was read, written or sent."""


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


def _project_report(
    root: Path,
    inputs: ProjectInputs,
    versions: Mapping[str, Any],
    *,
    base: Mapping[str, str] | None = None,
    supplied: Collection[str] = (),
    directories: Collection[str] | None = None,
) -> dict[str, Any]:
    """Whether the project runs: ``compatible`` says so."""
    upload = plan_upload(root, base=base, environment_files=supplied, directories=directories)
    problems = list(upload.problems)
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
    return report


def _environment_base(environment: Mapping[str, Any]) -> dict[str, Any]:
    """The base a ready environment was built from, and the directories of its path
    dependencies inside the project: the inputs it was built from sent their files."""
    base = environment.get("base")
    if (
        not isinstance(base, Mapping)
        or not isinstance(base.get("name"), str)
        or not _sha256(base.get("sha256"))
    ):
        raise SessionError("LeanWarp's environment names no base for this project; try again")
    inside = sorted(inside_project(environment["path_trees"]))
    return {"name": base["name"], "sha256": base["sha256"], "directories": inside}


def _directories(value: object) -> bool:
    return isinstance(value, list) and all(
        isinstance(name, str) and 0 < len(name) <= MAX_PATH_LENGTH for name in value
    )


def _environment_report(environment: Mapping[str, Any]) -> dict[str, Any]:
    report = {
        key: environment.get(key)
        for key in (
            "environment_id",
            "state",
            "lean_toolchain",
            "dependencies",
            "base",
            "project",
            "error",
        )
    }
    # Which files its modules are is for `check --all`, not for reading.
    if isinstance(project := report["project"], Mapping):
        report["project"] = {key: value for key, value in project.items() if key != "module_files"}
    return report


# A batch's counts, which partition its files.
_COUNTS = tuple(BATCH_COUNTERS)
_NO_VERDICT = BATCH_COUNTERS["not_checked"] | BATCH_COUNTERS["infrastructure_failures"]


def _stopped_by(operation: Mapping[str, Any]) -> str:
    """Why the batches stopped, in the service's words where it gave them."""
    message = operation.get("error_message")
    code = operation["error_code"]
    return f"{code}: {message}" if isinstance(message, str) and message else code


def _retryable(failure: object) -> bool:
    """Whether an entry's ``failure`` says running it again can succeed."""
    return isinstance(failure, dict) and failure.get("retryable") is True


# What a cached pass is worth, said in every report that holds one.
_CACHED_NOTE = (
    "Files marked cached were not checked again: .leanwarp/check-cache.json, a local "
    "speed-up that anyone who can write this folder can change, reports their pass. To "
    "gate CI on the whole project, run `leanwarp check --all --no-cache`; to certify a "
    "proof of a fixed statement, run `leanwarp verify` (with --block in CI)."
)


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


@contextmanager
def _superseding(pinned: _Pin | None) -> Iterator[None]:
    """For a pinned submission: a configuration or source that changed, or cannot be
    read, since the batches began stops them, and no later batch checks it."""
    try:
        yield
    except (SessionError, ProjectError) as error:
        if pinned is None:
            raise
        raise _Superseded(str(error)) from None
    except OSError as error:
        if pinned is None:
            raise
        raise _Superseded(f"the project could not be read: {error}") from None


def _check_timeout(timeout_seconds: int | None) -> None:
    if timeout_seconds is not None and (
        type(timeout_seconds) is not int or not 1 <= timeout_seconds <= MAX_OPERATION_LIMIT_SECONDS
    ):
        raise UsageError(
            "the execution timeout must be a whole number of seconds from 1 to "
            f"{MAX_OPERATION_LIMIT_SECONDS}"
        )


def _check_file_timeout(file_timeout: int | None, timeout_seconds: int | None) -> None:
    if file_timeout is None:
        return
    if type(file_timeout) is not int or not 1 <= file_timeout <= MAX_FILE_TIMEOUT_SECONDS:
        raise UsageError(
            "the file timeout must be a whole number of seconds from 1 to "
            f"{MAX_FILE_TIMEOUT_SECONDS}"
        )
    if timeout_seconds is None:
        return
    # The service's own admission rule: an operation's work is its limit less
    # reaching the worker, and each file's time must leave up to 30 s of that, or
    # half of it, for preparation.
    work = timeout_seconds - min(1.0, timeout_seconds / 10)
    budget = work - min(30.0, work / 2)
    if file_timeout > budget:
        lower = (
            f"lower it to at most {math.floor(budget)}, or "
            if budget >= 1
            else "no file timeout fits it, so "
        )
        raise UsageError(
            f"a file timeout of {file_timeout} s does not fit a {timeout_seconds} s "
            f"execution timeout: {lower}raise the execution timeout"
        )


def execution_timeout(
    kind: str, payload: Mapping[str, Any], timeout_seconds: int | None
) -> int | None:
    """The limit an operation asks for: the caller's, else `STRICT_CHECK_SECONDS` for a
    strict check, else None, which leaves the service's default for its kind."""
    if timeout_seconds is None and kind in _CHECK_KINDS and payload.get("strict", True) is True:
        return STRICT_CHECK_SECONDS
    return timeout_seconds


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


def _check_hold(cloud: LeanWarpCloud, cap: int, profile: str | None, ceiling: str | None) -> None:
    """Refuse a cap the worker's hold does not fit in: no operation could start under it."""
    if ceiling and not profile:
        # The service picks the worker under a ceiling by its own resource rules; its
        # refusal names the hold then.
        return
    try:
        catalog = cloud.resources()
    except LeanWarpError:
        # The service still enforces the cap; this only says so sooner.
        return
    name = profile or catalog.get("default_resource_profile", "standard")
    rows = catalog.get("resources")
    holds = [
        row.get("hold_microusd")
        for row in (rows if isinstance(rows, list) else ())
        if isinstance(row, dict) and row.get("name") == name
    ]
    if len(holds) != 1 or type(holds[0]) is not int or cap >= holds[0]:
        return
    cents = -(-holds[0] // 10_000)
    raise UsageError(
        f"a spending cap of {_dollars(cap)} is below the worker's hold of "
        f"{_dollars(holds[0])}: each worker start reserves its hold from the cap, so "
        f"nothing could run. Pass a cap of at least {_dollars(cents * 10_000)}, or none"
    )


def _missing_note(state: Mapping[str, Any], missing: list[str]) -> str:
    """Files the base has and this folder does not: deleted here, or another project's."""
    name = (_base(state) or {}).get("name", DEFAULT_BASE)
    shown = ", ".join(missing[:3]) + (f" and {len(missing) - 3} more" if len(missing) > 3 else "")
    return (
        f"the base `{name}` has {len(missing)} file(s) this folder does not ({shown}): "
        "they count as deleted here. A base is shared by every folder of this account "
        "with the same package name and Lake configuration. If this is another project, "
        "give it a base of its own: `leanwarp stop`, `leanwarp disconnect`, then "
        "`leanwarp connect --base NAME`"
    )


def _dollars(microusd: int) -> str:
    whole, fraction = divmod(microusd, 1_000_000)
    return f"${whole}.{fraction:06d}".rstrip("0").rstrip(".")


def _base(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """The base the connection's workspace holds changes to; plain files have none."""
    return state.get("base")


# The workspace, base digest and revision an operation runs at.
_Pin = tuple[str | None, str | None, int]


def _pin(state: Mapping[str, Any]) -> _Pin | None:
    """None once disconnected: no submission is pinned there."""
    if "revision" not in state:
        return None
    return (state.get("workspace_id"), (_base(state) or {}).get("sha256"), state["revision"])


class _Superseded(Exception):
    """The project's workspace, base or files changed since a submission was pinned."""


def _same_base(state: Mapping[str, Any], result: Mapping[str, Any]) -> bool:
    """Whether an operation names the connection's base: exactly, not by omission."""
    base = _base(state)
    return base is None or result.get("base_sha256") == base["sha256"]


def _sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _read_listing(path: Path, sha256: str) -> Listing | None:
    """The base listing cached here, or None unless it is exactly the one named."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = stream.read(MAX_LISTING_BYTES + 1)
    try:
        return Listing.read(json.loads(raw), sha256)
    except (ValueError, RecursionError, SessionError):
        # A damaged copy is no copy: the listing is fetched again.
        return None


def _update(
    state: Mapping[str, Any], sources: Sources, held: Mapping[str, str | None]
) -> tuple[list[str], list[str], list[str]]:
    """The paths a sync uploads, deletes and restores to bring a workspace holding the
    changes ``held`` to the project's own. Over a base, a file that equals the base's
    again, or that neither has, is restored: it is no change any more."""
    wanted = sources.changes
    differs = [path for path, digest in wanted.items() if path not in held or held[path] != digest]
    upload = sorted(path for path in differs if wanted[path] is not None)
    gone = sorted(held.keys() - wanted.keys())
    if _base(state) is None:
        return upload, gone, []
    return upload, sorted(path for path in differs if wanted[path] is None), gone


def _mathlib(state: Mapping[str, Any]) -> bool:
    """Whether the connection's plain files run with Mathlib, its default."""
    return state.get("mathlib", True) is not False


def _validate_journal(state: dict[str, Any]) -> None:
    def text(value: object) -> bool:
        return isinstance(value, str) and 0 < len(value) <= 256

    def revision(value: object) -> bool:
        return type(value) is int and 0 <= value <= 2**31 - 1

    def path(value: object) -> bool:
        return isinstance(value, str) and 0 < len(value) <= MAX_PATH_LENGTH

    def hashes(value: object) -> bool:
        # Null is a base's file deleted: without a base there is none.
        return isinstance(value, dict) and all(
            path(k) and (_sha256(v) or (v is None and "base" in state)) for k, v in value.items()
        )

    valid = text(state.get("owner_id")) and hashes(state.get("files"))
    if "base" in state:
        base = state["base"]
        valid = (
            valid
            and isinstance(base, dict)
            and set(base) == {"name", "sha256", "directories"}
            and text(base["name"])
            and _sha256(base["sha256"])
            and _directories(base["directories"])
        )
    if "inputs" in state:
        valid = (
            valid
            and isinstance(state["inputs"], dict)
            and all(isinstance(k, str) and _sha256(v) for k, v in state["inputs"].items())
        )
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
            restored = args.get("restore_paths", [])
            submission = {"kind", "payload", "resource_profile", "timeout_seconds", "retention"}
            if method in {"sync_files", "run"}:
                valid = (
                    valid
                    and update.issubset(args)
                    and isinstance(args["files"], dict)
                    and all(path(k) and isinstance(v, str) for k, v in args["files"].items())
                    and isinstance(args["delete_paths"], list)
                    and all(map(path, args["delete_paths"]))
                    and isinstance(restored, list)
                    and all(map(path, restored))
                    and (not restored or "base" in state)
                    and hashes(pending["hashes"])
                )
            if method == "reconcile_upload":
                valid = (
                    valid
                    and set(args) == {"workspace_id", "expected_revision", "delete_paths"}
                    and isinstance(args["delete_paths"], list)
                    and all(map(path, args["delete_paths"]))
                    and hashes(pending["hashes"])
                )
            elif method == "sync_files":
                valid = valid and set(args) - {"restore_paths"} == {
                    "workspace_id",
                    "expected_revision",
                    *update,
                }
            else:
                valid = (
                    valid
                    and set(args).issubset(
                        {"workspace_id", "expected_revision", *submission}
                        | ({*update, "restore_paths"} if method == "run" else set())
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
