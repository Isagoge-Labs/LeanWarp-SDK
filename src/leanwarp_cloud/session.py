"""A project journal shared by Python, CLI and MCP. No credentials are stored here."""

from __future__ import annotations

import base64
import difflib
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
import zlib
from collections import deque
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, cast
from uuid import UUID, uuid4

from .amounts import validate_spending_cap
from .budget import money_stop, room_note, stop_now, summarized, usd
from .check_cache import CheckCache, build_reads, cache_note, file_keys
from .check_run import cut_off, requeued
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
    _NoMatch,
    _note_stop_wait,
    base_changed,
    build_example,
    recheck_field,
)
from .compact import summary
from .config import early_start_enabled
from .edits import EDITING_KINDS, edited_sha256, edited_source
from .environment import (
    ProjectInputs,
    changed_observations,
    found_nothing,
    lake_root,
    lakefile_part,
    project_inputs,
    refuse_core_lake,
    refuse_unknown_libraries,
    subfolder_problem,
    uncommitted_reads,
)
from .errors import (
    UNREAD_CODES,
    ConnectTimeout,
    EditError,
    EnvironmentBuildError,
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
from .lean_text import names_in_code
from .outcome import (
    BATCH_COUNTERS,
    MAX_FILE_TIMEOUT_SECONDS,
    OperationOutcome,
    SplitBatch,
    batch_status,
    financially_stopped,
    judge_batch,
    named,
    progress_words,
    reported,
    retryable_failure,
    row_warnings_as_errors,
    startup_in_queue,
    trusted_libraries,
    warnings_as_errors,
)
from .outcome import progress as execution_progress
from .project import (
    ProjectLeanOptions,
    listed_toolchains,
    missing_v_note,
    newest_toolchain,
    project_lean_options,
    unread_options_note,
)
from .resources import build_hold, published_worker_resources, starting_minute_microusd
from .sources import (
    BASE_NAME,
    DEFAULT_BASE,
    MAX_LISTING_BYTES,
    MAX_PATH_LENGTH,
    ChangeLimits,
    Listing,
    Sources,
    UploadPlan,
    data_file_note,
    inside_project,
    module_path_problem,
    plan_upload,
    project_data_note,
    read_file,
    read_sources,
)

if TYPE_CHECKING:
    from .analysis import Analysis

_MAX_JOURNAL_BYTES = 8 * 1024 * 1024
# An operation's own record of the files a warning fails, beside the journal
# (`ProjectSession._submitted`): only for an id that is a plain file name. The newest
# are kept, as many as a workspace keeps operations by default; past that, the oldest
# tenth goes at once. Only about one submission in `_WARNED_SCANNED_ONE_IN` counts them.
_WARNED_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
_WARNED_KEPT = 10_000
_WARNED_SCANNED_ONE_IN = 256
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
# The longest the service holds a submission for its result. It is sent under the
# project's lock, so well within the lock's wait: long enough for a short operation's
# result, and a longer one is then polled for without the lock.
_HELD_SUBMIT_SECONDS = 3.0
_LOCK_POLL_SECONDS = 0.05
# What the lock file holds while a connect holds the lock, and what a command refused
# meanwhile is told.
_BUILDING_MARK = b"connect\n"
_BUILDING_MESSAGE = (
    "LeanWarp is preparing this project, uploading its files or building its "
    "environment, which can take a while; let it finish. `leanwarp environments` shows "
    "a build's progress"
)
_BUSY_MESSAGE = "another LeanWarp command is using this project; let it finish"
_NO_OPERATION = "this project has not submitted an operation"
# Why `cancel` sends nothing while a request to start work is unsettled.
_UNSETTLED_REQUEST = (
    "this project's last request to start work may not have reached LeanWarp, so nothing "
    "was cancelled. `leanwarp recover` settles it (if LeanWarp never got the request, this "
    "sends it), then `leanwarp cancel` stops the work"
)
_STOP_WHILE_BUILDING = (
    "LeanWarp is still building this project's environment, so there is no worker to stop. "
    "The build keeps running, and the same `leanwarp connect` rejoins it; "
    "`leanwarp cancel` ends it for every folder of this account that waits on it"
)
# What `cancel` says of this project's base build, which ends after its cleanup.
_BUILD_CANCEL_REQUESTED = (
    "LeanWarp accepted the cancel, and the build is ending: it may show `building` until "
    "its cleanup is done, then `cancelled`. A `connect` waiting for it stops then"
)
_BUILD_ALREADY_FAILED = (
    "nothing was cancelled: the build had already failed{}, and is finishing its cleanup. "
    "`environment.error` says why; it then shows `failed`"
)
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
#: What a draft `check` asks for when its caller names no limit: a first draft on a new
#: worker builds the file's imports, which the service's default of 120 s often cut off.
DRAFT_CHECK_SECONDS = 600
_CHECK_KINDS = frozenset({"check", "check_files", "verify_batch"})
# The service's own limit for each, when a request names none.
_SERVICE_CHECK_SECONDS = {"check": 120, "check_files": 600, "verify_batch": 600}
# Starting a worker and queueing come before the execution timeout starts.
_BLOCK_GRACE_SECONDS = 300
# How often `check --all` tells whoever watches how long a batch has been running.
_RUNNING_NOTE_SECONDS = 300.0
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


# Files the base read from git that are named in a notice before "and N more".
_NAMED_PINNED = 3
# Set while a command adds its notices, so that the commands it runs add none.
_NOTICING: ContextVar[bool] = ContextVar("_NOTICING", default=False)


# What every `pinned_note` says, and no other note.
_PINNED = " the base read, and checks read"


def is_pinned_note(note: str) -> bool:
    """Whether ``note`` is a `pinned_note`."""
    return _PINNED in note


def pinned_note(paths: Sequence[str]) -> str | None:
    """A notice naming files the base read as committed whose working copy is no longer
    that version: checks read it until a new base reads the files again. None for none."""
    if not paths:
        return None
    named = ", ".join(paths[:_NAMED_PINNED])
    if len(paths) > _NAMED_PINNED:
        named += f" and {len(paths) - _NAMED_PINNED} more"
    one = len(paths) == 1
    return (
        f"{named} {'differs' if one else 'differ'} from the committed "
        f"{'version' if one else 'versions'}{_PINNED} "
        f"{'that version' if one else 'those versions'}. To check with your "
        f"{'edit' if one else 'edits'}, commit {'it' if one else 'them'} and run "
        "`leanwarp connect --new-base`"
    )


def pinned_notices(root: Path, state: Mapping[str, Any]) -> list[str]:
    """The notices for a project connected as its journal ``state`` says whose base read
    files from git that changed since (`pinned_note`); none if git cannot say."""
    if not state.get("workspace_id"):
        return []
    try:
        note = pinned_note(uncommitted_reads(root, state.get("input_observations", {})))
    except (OSError, LeanWarpError):
        # Which file changed cannot be read; the command itself says why, if it matters.
        return []
    return [] if note is None else [note]


_Result = TypeVar("_Result")


def _noticed(method: Callable[..., _Result]) -> Callable[..., _Result]:  # noqa: UP047 - PEP 695 needs Python 3.12; the SDK supports 3.10
    """A session command that tells the session's warning callback what the project's
    files leave checks reading, as of when it ends (`pinned_notices`), and lists it in
    its result's ``notices`` (a dictionary's, or an `Analysis`'s). Commands it runs add
    none of their own: an analysis's pages say it once."""

    @wraps(method)
    def command(self: ProjectSession, *args: Any, **kwargs: Any) -> _Result:
        if _NOTICING.get():
            return method(self, *args, **kwargs)
        token = _NOTICING.set(True)
        self._command.journal = None
        try:
            result = method(self, *args, **kwargs)
        finally:
            _NOTICING.reset(token)
        # The journal its last lock left, never read again: a command that took none
        # has none.
        state = self._command.journal
        notices = [] if state is None else pinned_notices(self.root, state)
        for notice in notices:
            self._warn(notice)
        from .analysis import Analysis

        if notices and isinstance(result, Analysis):
            return cast(_Result, replace(result, notices=[*result.notices, *notices]))
        if not notices or not isinstance(result, dict):
            return result
        # A split batch stays one (`SplitBatch`): only its own results are its proof.
        noticed = type(result)(result)
        noticed["notices"] = [*(result.get("notices") or ()), *notices]
        return cast(_Result, noticed)

    return command


class ProjectSession:
    """One local project and one durable hosted workspace.

    Mutations journal their exact payload before sending. An unresolved request is
    resent once, with its idempotency key, by the next command that would write, and
    by recover(); it is never replaced by a new request. A process lock serializes
    CLI/MCP clients on this project; server revisions protect separate devices.
    Closing the HTTP client does not stop paid compute.
    """

    def __init__(
        self,
        cloud: LeanWarpCloud,
        root: str | Path = ".",
        *,
        warn: Callable[[str], None] | None = None,
    ) -> None:
        self.cloud = cloud
        # Told what the project's files will fail on, before any paid work, unless a
        # connect's progress says it.
        self._warning = warn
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
        # Only a lasting, build-enabled connect authorizes automatic builds. Bind
        # that choice to its workspace, outside the backwards-compatible journal.
        self.automatic = self.directory / "automatic.json"
        # The base build this folder's connect waits on, while it runs: `cancel` reads it
        # without the lock that connect holds, and cancels that build and no other.
        self.build = self.directory / "build.json"
        # The project folder each command holding a lock began with, in that command's
        # own thread: its journal is written there alone, never in a folder put at its
        # path since, whatever another command of this session holds.
        self._command = threading.local()
        # The last environment's source directories, by its ID (`_source_roots`).
        self._roots: tuple[str, tuple[str, ...]] | None = None

    @contextmanager
    def _locked(
        self, folder: Pin | None = None, *, building: bool = False
    ) -> Iterator[dict[str, Any]]:
        """The journal, under the project's lock: read from and written to ``folder`` (by
        default, the one at the project's path now) alone. ``building`` marks the lock
        as a connect's, which may build for a long time: a command refused meanwhile
        says so."""
        if os.name != "posix":
            raise SessionError("project sessions require macOS, Linux or WSL")

        try:
            # Its lakefile too, if it has one now: no file is written, nor journal
            # kept, once Lake would read another.
            held, installed = folder or Pin.now(self.root), False
            # Nothing is made in a folder put in its place.
            held.check()
        except ProjectError as error:
            raise _Unentered(str(error)) from None
        before = getattr(self._command, "folder", None)
        previous_lock = getattr(self._command, "lock", None)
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
            self._take_lock(fd, _LOCK_WAIT_SECONDS)
            # Only a hint for a command refused meanwhile. The file holds the mark or
            # nothing: a connect that held the lock last may have left it.
            with suppress(OSError):
                if building:
                    os.pwrite(fd, _BUILDING_MARK, 0)
                elif os.fstat(fd).st_size:
                    os.ftruncate(fd, 0)
            try:
                held.check()
                self._command.folder, installed = held, True
                self._command.lock = fd
                state = self._read()
                self._bind_account(state)
            except ProjectError as error:
                # Its folder replaced before the journal was handed over (by the lock,
                # an account request or the cache write): nothing of it was entered.
                raise _Unentered(str(error)) from None
            try:
                yield state
            finally:
                # As the command left it, for its notices (`_noticed`).
                self._command.journal = state
        finally:
            if installed:
                self._command.folder = before
                self._command.lock = previous_lock
            os.close(fd)

    @staticmethod
    def _take_lock(fd: int, seconds: float) -> None:
        import fcntl

        give_up = time.monotonic() + seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= give_up:
                    raise SessionError(
                        _BUILDING_MESSAGE if _held_by_build(fd) else _BUSY_MESSAGE,
                        code="project_busy",
                        retryable=True,
                    ) from error
                time.sleep(min(_LOCK_POLL_SECONDS, max(0, give_up - time.monotonic())))

    @contextmanager
    def _waiting(
        self, state: dict[str, Any], hold: _Hold, inputs: ProjectInputs | None = None
    ) -> Iterator[None]:
        """Let status, wait and cancel run. Only resume on the same journal."""
        import fcntl

        fd = self._command.lock
        fcntl.flock(fd, fcntl.LOCK_UN)
        yield
        self._take_lock(fd, min(_LOCK_WAIT_SECONDS, hold.left()))
        self._in_folder()
        if self._read() != state:
            raise SessionError(
                "the connection changed while waiting; check `leanwarp status` and try again",
                code="project_busy",
                retryable=True,
            )
        if inputs is None:
            self._environment(state)
        elif self._inputs(state).digest != inputs.digest:
            raise SessionError("the project changed while waiting. Run this command again")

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
            capture=getattr(self._command, "capture", None),
            change_limits=self._change_limits(),
        )
        sources.refuse_problems()
        sources.refuse_oversize()
        if scans is not None and confirm:
            scans.clear()
            scans[key] = sources
        return sources

    @contextmanager
    def _one_scan(self, *, strict: bool) -> Iterator[None]:
        """This thread's reads of the project, while it holds, reuse the last one."""
        self._command.scans = {}
        self._command.capture = {} if strict else None
        try:
            yield
        finally:
            self._command.capture = None
            self._command.scans = None
            self._command.listing = None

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
        # A batch rereads the mutable overlay. The base listing is immutable
        # by digest for the whole check, even if another command reconnects.
        cached: tuple[str, Listing] | None = getattr(self._command, "listing", None)
        if cached is not None and cached[0] == sha256:
            return cached[1]
        saved = _read_listing(self.listing, sha256)
        if saved is None:
            environment = str(state["environment"][0])
            saved = Listing.read(self.cloud.environment_base(environment), sha256)
            if save and self.directory.is_dir():
                with suppress(OSError):
                    self._write(self.listing, saved.document)
        if getattr(self._command, "scans", None) is not None:
            self._command.listing = sha256, saved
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
        """A value saved by `_cache`, or None (see `_read_cache`)."""
        return _read_cache(self.cache, name)

    def _cache(self, name: str, value: Any, folder: Pin | None = None) -> None:
        """Save a value for `_cached`. After the lock, ``folder`` is the one the command
        held: saved only there, never through a link, or else left out."""
        kept = ("account", "finished_operation", "change_limits", "warned_worker")
        cache = {key: self._cached(key) for key in kept if key != name}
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

    def _change_limits(self) -> ChangeLimits:
        """What the workspace may hold over its base, as the service last named it."""
        return ChangeLimits.served(self._cached("change_limits"))

    def _keep_change_limits(self, workspace: Mapping[str, Any], folder: Pin | None) -> None:
        """Save the limits a workspace's read names, for the commands after it: a new
        SDK is not needed to sync more once the service allows it."""
        if (named := workspace.get("change_limits")) is not None:
            served = asdict(ChangeLimits.served(named))
            if served != self._cached("change_limits"):
                self._cache("change_limits", served, folder)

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
        self._refuse_subfolder_resend(pending)
        if pending.get("method") in {"submit", "run"} and state.get("workspace_id"):
            # Work never starts on inputs that changed since connecting; `recover`
            # resends it deliberately.
            self._environment(state)
        return pending, self._replay(state)

    def _refuse_subfolder_resend(self, pending: Mapping[str, Any] | None) -> None:
        """Refuse a legacy subfolder session with a saved write, before any request."""
        if pending is not None and pending.get("method") != "reconcile_upload":
            # A lost request may never have reached the server. Only explicit
            # recovery may resend a write from a legacy subfolder session.
            _refuse_subfolder(self.root)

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

    def _environment(self, state: dict[str, Any], *, refresh: _Hold | None = None) -> ProjectInputs:
        """Only a fresh sync or submission may switch to another environment. The
        inputs read are returned, of their files only the lakefile: a dependency's
        sources would stay in memory beside the next read's."""
        inputs = self._inputs(state)
        changed = self._changed_environment(state, inputs)
        if changed is None:
            kept = inputs.request.get("lakefile", {}).get("sha256")
            blobs = {digest: blob for digest, blob in inputs.blobs.items() if digest == kept}
            return replace(inputs, blobs=blobs, names=None)
        if changed and _base(state) is not None:
            found = found_nothing(state.get("input_observations", {}))
            ephemeral = self._ephemeral_matches(state)
            message = base_changed(
                changed,
                found,
                connected=True,
                pending=bool(state.get("pending")),
                ephemeral=ephemeral,
            )
            if (
                refresh is not None
                and not ephemeral
                and not inputs.plain
                and inputs.digest != state["environment"][1]
            ):
                with self.cloud.attempts_checked(self._command.folder.check):
                    try:
                        self._refresh(state, inputs, message, refresh)
                    except ConnectTimeout:
                        raise ConnectTimeout(
                            "Timed out preparing the changed project. No operation was submitted. "
                            "Any build already started continues. Run `leanwarp sync` until "
                            "it finishes, then retry, or repeat this command to rejoin it."
                        ) from None
                return self._environment(state)
            raise SessionError(message, code="base.changed")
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

    def _checked_operation(
        self, state: Mapping[str, Any], result: dict[str, Any]
    ) -> dict[str, Any]:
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
        return self._noted(result)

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
        return self._noted(result)

    def _noted(self, operation: dict[str, Any]) -> dict[str, Any]:
        """The latest operation with the Lean options its lakefile sets that it ran
        without, in ``lean_options_ignored``: a ``check_files`` row's on that row. When it
        ran with none because the lakefile could not be read, ``lean_options_note`` says
        so and how to write them (`unread_options_note`). A file whose library sets
        `warningAsError` and that Lean accepted with a warning fails (`warnings_as_errors`)."""
        submitted = self._submitted(str(operation.get("operation_id")))
        _note_stop_wait(operation, submitted.get("stop_wait_ms"))
        warned = submitted.get("warning_as_error")
        if isinstance(warned, dict) and isinstance(warned.get("files"), list):
            operation = _operation_warnings_as_errors(
                operation, warned["files"], draft=warned.get("draft")
            )
        ignored = submitted.get("lean_options_ignored")
        if not isinstance(ignored, dict) or not ignored:
            return operation
        if any(_UNREAD in names for names in ignored.values()):
            operation = {**operation, "lean_options_note": unread_options_note(self.root)}
        if operation.get("kind") != "check_files":
            return {**operation, "lean_options_ignored": next(iter(ignored.values()))}
        result = OperationOutcome(operation).result or {}
        if not isinstance(rows := result.get("results"), list):
            return operation
        rows = [
            _with_ignored(row, ignored.get(row.get("file"))) if isinstance(row, dict) else row
            for row in rows
        ]
        return {
            **operation,
            "result": {**operation["result"], "result": {**result, "results": rows}},
        }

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
        credit separately from the workspace's spending limit. ``progress`` reports build changes.

        A Lake project's own files are built with it once, as its base: the first
        connect builds the base named ``default``. When its inputs differ, an unnamed
        lasting connect also tries the automatic base for this project's inputs. The workspace
        holds only what differs from the base, so its files can be any branch's.
        ``new_base`` builds a new base from the files as they are, for the connects
        after it. With changed inputs it also replaces the connected workspace.
        ``base`` names a separate base, such as one for a pull request's code, and never moves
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

        A spending limit bounds the new workspace's total spending, what its
        worker holds included: only the account owner changes it, in the dashboard. Pass
        one only for a limit the user gave; `set_budget` sets a task limit an agent may
        change. On an existing connection an omitted one keeps the current limit; a
        supplied one must match a limit the owner set. The result's ``budget`` says what
        new work can spend, and ``spending_note`` warns when that is less than the
        worker's next hold.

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
        with ExitStack() as held:
            # Every attempt of every request from here, reads included, is for this
            # folder: the lock's account lookup too. `_started` lets go of both.
            held.enter_context(self.cloud.attempts_checked(folder.check))
            state = held.enter_context(self._locked(folder, building=True))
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
            connected_base = _base(state)
            if (
                state.get("workspace_id")
                and new_base
                and connected_base
                and not ephemeral
                and not self._ephemeral_matches(state)
                and base in (None, connected_base["name"])
                and self._changed_environment(state, self._inputs(state))
            ):
                # Explicit permission to replace the named base, retaining the
                # connected libraries and what is left of any workspace limit.
                workspace = self._replace_workspace(state, max_spend_microusd, automatic=False)
                max_spend_microusd = workspace["max_spend_microusd"]
                resource_profile = resource_profile or workspace.get("resource_profile")
                max_resource_profile = max_resource_profile or workspace.get("max_resource_profile")
                base = connected_base["name"]
                if libraries is None:
                    libraries = state.get("libraries")
                self._unbind(state)
            if state.get("workspace_id"):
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
                workspace = self._read_connected(self._workspace(state))
                self._check_cap(workspace, max_spend_microusd)
                if not build or workspace_id is not None:
                    self._in_folder()
                    self.automatic.unlink(missing_ok=True)
                return self._started(state, workspace, held)
            limit_note = None
            if workspace_id is None and max_spend_microusd is not None:
                # Before any build: the environment is billed whether or not a worker runs.
                limit_note = _check_hold(
                    self.cloud, max_spend_microusd, resource_profile, max_resource_profile
                )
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
            said: list[str] = []

            def report(observed: Mapping[str, Any]) -> None:
                said.extend(observed.get("notes") or ())
                if progress is not None:
                    progress(observed)

            try:
                environment = self._select_environment(
                    retry=retry,
                    timeout=timeout,
                    progress=report,
                    libraries=selected,
                    mathlib=mathlib,
                    base=base or DEFAULT_BASE,
                    base_action=action,
                    _try_automatic=lake
                    and base is None
                    and not new_base
                    and not ephemeral
                    and workspace_id is None,
                    # The project as it was when this began, at every read and request.
                    lake=pin or folder,
                    attached=attached,
                    new_workspace=workspace_id is None,
                )
            except LeanWarpCloudError as error:
                message = error.message
                if error.code == "base.missing":
                    named = f"the base `{base or DEFAULT_BASE}`"
                    message = message.replace("the base this connect names", named, 1)
                # An earlier explicit selection is only a hint.
                last = self._last_base()
                if error.code in ("base.changed", "base.missing") and last not in (
                    None,
                    base or DEFAULT_BASE,
                ):
                    message += f". This folder last connected with `--base {last}`"
                if error.code == "unsupported_toolchain" and (
                    hint := _toolchain_hint(project or self.root)
                ):
                    message += f" {hint}"
                if message == error.message:
                    raise
                raise reworded(error, message) from None
            # Nothing is connected or being created, so any earlier mark is stale.
            self.ephemeral.unlink(missing_ok=True)
            self.automatic.unlink(missing_ok=True)
            sources = self._install(state, environment, mathlib, selected, project)
            missing = sorted(path for path, digest in sources.changes.items() if digest is None)
            data = project_data_note(sources)
            if data not in said:
                self._warn(data)
            notes = [
                *([_missing_note(state, missing)] if missing else ()),
                *([data] if data else ()),
            ]
            note = {"note": ". ".join(notes)} if notes else {}
            if workspace_id is not None:
                attached = self._attach(
                    state, state["environment"], workspace_id, max_spend_microusd
                )
                return self._started(state, attached, held, **note)
            workspace = self._create_workspace(
                state,
                max_spend_microusd,
                resource_profile,
                max_resource_profile,
                ephemeral=ephemeral,
                automatic_base=(base or DEFAULT_BASE)
                if environment["lake"] and action != "reuse"
                else None,
            )
            return self._started(
                state,
                workspace,
                held,
                environment=_environment_report(environment),
                limit_note=limit_note,
                **note,
            )

    def _select_environment(
        self, *, progress: Callable[[Mapping[str, Any]], None], **options: Any
    ) -> dict[str, Any]:
        """Record the exact build for cancel, including after a local timeout."""

        def report(observed: Mapping[str, Any]) -> None:
            if observed.get("state") == "building":
                self._record_build(observed)
            progress(observed)

        try:
            environment = self.cloud.connect_environment(
                self.root, progress=report, lakefile_like=self._connected_lakefile(), **options
            )
        except EnvironmentBuildError:
            self._in_folder()
            self.build.unlink(missing_ok=True)
            raise
        self._in_folder()
        self.build.unlink(missing_ok=True)
        return environment

    def _install(
        self,
        state: dict[str, Any],
        environment: Mapping[str, Any],
        mathlib: bool,
        selected: list[str],
        project: Path | None,
    ) -> Sources:
        state["environment"] = [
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
        return self._sources(state, confirm=False)

    def _create_workspace(
        self,
        state: dict[str, Any],
        max_spend_microusd: int | None,
        resource_profile: str | None,
        max_resource_profile: str | None,
        *,
        ephemeral: bool = False,
        automatic_base: str | None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "environment_id": state["environment"][0],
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
        elif automatic_base is not None:
            # Permission follows only this creation, even if its response is lost.
            with suppress(OSError):
                self._write(
                    self.automatic, json.dumps({"create": key, "base": automatic_base}).encode()
                )
        return self._request(state, "create_workspace", arguments, idempotency_key=key)

    def _replace_workspace(
        self, state: dict[str, Any], cap: int | None, *, automatic: bool
    ) -> dict[str, Any]:
        """Close only the observed idle generation. An explicit replacement
        gets its own limit. The old workspace keeps its existing allowance."""
        workspace_id = self._workspace(state)
        old = self._read_connected(workspace_id)
        if (
            old.get("workspace_id") != workspace_id
            or old.get("revision") != state["revision"]
            or type(old.get("generation")) is not int
            or "max_spend_microusd" not in old
        ):
            raise SessionError("the workspace changed; run `leanwarp reconcile` first")
        if old.get("max_spend_microusd") is not None:
            if automatic:
                raise SessionError(
                    "the workspace now has a spending limit; run `leanwarp connect --new-base`"
                )
            remaining = self._budget(workspace_id)["workspace"]["available_microusd"]
            if remaining is None:
                raise SessionError("the workspace limit changed; check `leanwarp budget`")
            cap = min(int(remaining), cap) if cap is not None else int(remaining)
        stopped = self.cloud.stop(workspace_id, generation=old["generation"], require_idle=True)
        if (
            stopped.get("workspace_id") != workspace_id
            or stopped.get("generation") != old["generation"]
            or stopped.get("state") not in ("stopped", "stopping")
        ):
            raise SessionError("LeanWarp did not confirm the stop; run `leanwarp status`")
        return {**old, "max_spend_microusd": cap}

    def _automatic_base(self, workspace: str) -> str | None:
        """The original base if this folder may build and replace the workspace."""
        mark = _read_mark(self.automatic)
        if (
            isinstance(mark, dict)
            and mark.get("workspace_id") == workspace
            and isinstance(mark.get("base"), str)
            and BASE_NAME.fullmatch(mark["base"]) is not None
        ):
            return str(mark["base"])
        return None

    def _refresh(
        self, state: dict[str, Any], inputs: ProjectInputs, message: str, hold: _Hold
    ) -> None:
        """Try the project's named base, then a separate one for these inputs.
        Never repoint another checkout's base or reset a workspace limit."""
        hold.start()
        workspace = self._workspace(state)
        original = self._automatic_base(workspace)
        name = original or state["base"]["name"]
        libraries = state.get("libraries", [])

        last_phase = None

        def progress(observed: Mapping[str, Any]) -> None:
            nonlocal last_phase
            if observed.get("state") == "building":
                if last_phase is None:
                    self._warn("Project dependencies changed. A rebuild has started.")
                phase = observed.get("phase") or "queued"
                if phase != last_phase:
                    self._warn(
                        f"preparing the changed project ({phase}). See `leanwarp environments`."
                    )
                    last_phase = phase

        def select(
            base: str, action: BaseAction, candidate: Mapping[str, Any] | None = None
        ) -> dict[str, Any]:
            if hold.left() <= 0:
                raise ConnectTimeout()
            with suppress(OSError):
                os.pwrite(self._command.lock, _BUILDING_MARK, 0)
            return self._select_environment(
                progress=progress,
                timeout=hold.left(),
                libraries=libraries,
                base=base,
                base_action=action,
                lake=self._command.folder,
                new_workspace=True,
                attached=candidate,
            )

        try:
            budget = self._budget(workspace)
        except (KeyError, TypeError, ValueError, LeanWarpError) as error:
            if isinstance(error, LeanWarpCloudError) and _absent(error):
                raise _gone(workspace) from error
            raise SessionError(
                "Could not verify the spending limits. " + message, code="base.changed"
            ) from error
        if budget["workspace"].get("limit_microusd", 0) is not None:
            raise SessionError(
                "The spending limit belongs to this workspace and cannot transfer to a new "
                "one automatically. " + message,
                code="base.changed",
            )
        try:
            environment = select(name, "reuse")
        except LeanWarpCloudError as error:
            if error.code not in ("base.changed", "base.missing"):
                raise
            # A different branch or an older selection can still match. The
            # service confirms all inputs, including recorded reads, by ID.
            for candidate in reversed(self.cloud.environments()["environments"]):
                if (
                    candidate.get("state") != "ready"
                    or candidate.get("lean_toolchain") != inputs.request["lean_toolchain"]
                    or (candidate.get("base") or {}).get("project") != inputs.project_name
                    or candidate.get("environment_id") == state["environment"][0]
                ):
                    continue
                try:
                    environment = select(name, "reuse", candidate)
                    break
                except _NoMatch:
                    continue
                except LeanWarpCloudError as mismatch:
                    if mismatch.code != "base.changed":
                        raise
            else:
                if original is None:
                    raise SessionError(message, code="base.changed") from None
                automatic = inputs.automatic_base
                # A running build can hold the last available credit. Join it
                # before checking the funds needed to start another.
                try:
                    environment = select(automatic, "reuse")
                except LeanWarpCloudError as missing:
                    if missing.code not in ("base.missing", "base.changed"):
                        raise
                    required = build_hold(self.cloud.resources())
                    if int(budget["available_microusd"]) < required:
                        reason = (
                            "The shared spending limit has too little room"
                            if budget["limited_by"] == "account"
                            else "There is too little prepaid credit"
                        )
                        raise SessionError(
                            f"Project dependencies changed. {reason} to start a rebuild. "
                            "Check `leanwarp budget` before retrying.",
                            code="base.changed",
                        ) from None
                    if missing.code == "base.changed":
                        raise SessionError(message, code="base.changed") from None
                    environment = select(automatic, "first")
        self._await_previous(state, hold, inputs)
        while True:
            try:
                old = self._replace_workspace(state, None, automatic=True)
                break
            except LeanWarpCloudError as busy:
                self._wait_busy(state, hold, busy, inputs)
        self._unbind(state)
        self._install(state, environment, True, libraries, self.root)
        self._create_workspace(
            state,
            None,
            old.get("resource_profile"),
            old.get("max_resource_profile"),
            automatic_base=original,
        )
        self._warn(
            f"Prepared a new environment for the changed project. Replaced workspace "
            f"{workspace} with {self._workspace(state)}."
        )
        self._warn(left_out_note(environment))
        # Only once the new workspace is bound: a failed creation leaves the old one
        # stopped. Only one this folder created with builds enabled, as its automatic
        # mark says; one it attached to stays. Its environment is deleted once unused
        # for 7 days.
        if original is None:
            self._warn(f"Kept the previous workspace {workspace}.")
            return
        replaced = old["workspace_id"]
        try:
            # Only as it was stopped: another checkout may have used it since.
            self.cloud.delete(replaced, generation=old["generation"], revision=old["revision"])
        except LeanWarpError as error:
            if error.code == "workspace_changed":
                self._warn(f"Kept the replaced workspace {replaced}: another checkout used it.")
                return
            self._warn(
                f"Could not delete the replaced workspace {replaced} ({error.code}); "
                f"run `leanwarp delete --confirm {replaced}`."
            )
        else:
            self._warn(
                f"Deleted the previous workspace {replaced}, including its files and results."
            )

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

    def _started(
        self,
        state: Mapping[str, Any],
        workspace: dict[str, Any],
        held: ExitStack,
        *,
        limit_note: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """A connect's result: ``workspace`` as its worker's early start leaves it, with
        ``extra``, `budget` in words, `spending_note` when less is left than another hold
        or the new limit has little room beside it (``limit_note``), and
        `workspaces_note` when the account can hold few more workspaces. The budget is
        read after the start, which it never delays, once ``held`` has let the project
        go, and each note is left out when one quick read cannot tell."""
        started = self._start_early(state, workspace)
        folder = self._command.folder
        # The notes are optional: no other command waits for them.
        held.close()
        workspace_id = workspace.get("workspace_id")
        budget = self._quiet_budget(workspace_id)
        notes = [limit_note, None if budget is None else room_note(budget)]
        note = ". ".join(each for each in notes if each) or None
        capacity = self._quiet_capacity(workspace_id, folder)
        left = self._quiet_workspaces_left(workspace_id)
        return {
            **started,
            **extra,
            **({} if budget is None else {"budget": budget["summary"]}),
            **({} if note is None else {"spending_note": note}),
            **({} if capacity is None else {"capacity_note": capacity}),
            **({} if left is None else {"workspaces_note": left}),
        }

    def _quiet_workspaces_left(self, workspace_id: object) -> str | None:
        """A note when the account can hold fewer than five more workspaces; None
        otherwise, or when one attempt within `_QUICK_READ_SECONDS` cannot read it."""
        if not isinstance(workspace_id, str) or not workspace_id:
            return None
        try:
            usage = self.cloud.workspace_usage(
                workspace_id, deadline=time.monotonic() + _QUICK_READ_SECONDS, retry=False
            ).get("account_workspaces")
        except (LeanWarpError, OSError, AttributeError):
            return None
        if not isinstance(usage, Mapping):
            return None
        used, limit = usage.get("used"), usage.get("limit")
        if type(used) is not int or type(limit) is not int or not 0 <= limit - used < 5:
            return None
        return (
            f"this account can hold {limit - used} more workspace(s); `leanwarp workspaces` "
            "lists them and `leanwarp delete --confirm ID` deletes one no longer needed"
        )

    def _warn(self, note: str | None) -> None:
        """Tell the caller of a warning; whatever its callback raises, the work goes on."""
        if note is not None and self._warning is not None:
            with suppress(Exception):
                self._warning(note)

    def spending_note(self) -> str | None:
        """A warning when what work can still commit, under any limit or in credit, is
        less than the connected worker's hold; None otherwise, or when it cannot be
        read. A running worker keeps that hold reserved and stops when a limit cannot
        cover it."""
        try:
            # Read only, as `doctor` reads it: a note never holds up the command it precedes.
            workspace_id = self._read().get("workspace_id")
        except (LeanWarpError, OSError):
            return None
        budget = self._quiet_budget(workspace_id)
        return None if budget is None else room_note(budget)

    def _spending_note_due(self, settled: threading.Event) -> bool:
        """Remember the CLI warning once per worker, even across CLI processes."""
        try:
            folder = Pin.now(self.root)
            workspace = self._workspace(self._read())
            read = self.cloud.workspace(
                workspace, deadline=time.monotonic() + _QUICK_READ_SECONDS, retry=False
            )
            generation = read.get("generation")
            if type(generation) is not int:
                return True
            # Before admission the command's worker may not have started yet.
            if read.get("state") in {"stopping", "stopped"}:
                generation += 1
            worker = [workspace, generation]
            if settled.is_set() or self._cached("warned_worker") == worker:
                return False
            self._cache("warned_worker", worker, folder)
        except (LeanWarpError, OSError):
            # A failed read should not suppress a warning.
            return True
        return True

    def capacity_note(self) -> str | None:
        """A warning when the project's libraries leave the connected workspace's
        worker less room than usual for several checks at once, so they may take
        longer or be retried; None otherwise, or when one quick read cannot tell."""
        try:
            workspace_id = self._read().get("workspace_id")
        except (LeanWarpError, OSError):
            return None
        return self._quiet_capacity(workspace_id)

    def _quiet_capacity(self, workspace_id: object, folder: Pin | None = None) -> str | None:
        """The workspace's `capacity_note`, or None when it has none or one attempt
        within `_QUICK_READ_SECONDS` cannot read it: a note never fails or holds up the
        command it accompanies. The read's limits are kept, in ``folder`` if given."""
        if not isinstance(workspace_id, str) or not workspace_id:
            return None
        try:
            read = self.cloud.workspace(
                workspace_id,
                capacity_note=True,
                deadline=time.monotonic() + _QUICK_READ_SECONDS,
                retry=False,
            )
            self._keep_change_limits(read, folder)
            note = read.get("capacity_note")
        except (LeanWarpError, OSError, AttributeError):
            return None
        return note if isinstance(note, str) and note else None

    def budget(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        """What new work can commit now: under the account's shared limit, a workspace's
        limit and prepaid credit, with who can change each limit, the least of them, and
        the worker's hold and what work can spend before it stops when known (see
        `budget.summarized`). A snapshot; it reserves nothing.

        ``workspace_id`` names any workspace of the account; otherwise this folder's
        connected one is included, if any. It reads the project's journal only, so it
        works outside a project and while a build is pending.
        """
        if workspace_id is None:
            connected = self._read().get("workspace_id")
            workspace_id = connected if isinstance(connected, str) and connected else None
        return self._budget(workspace_id)

    def set_budget(
        self, limit_microusd: int | None, *, workspace_id: str | None = None
    ) -> dict[str, Any]:
        """Set, change or clear (None) a task limit on a workspace: this folder's
        connected one, or the one ``workspace_id`` names. The limit is the workspace's
        total, counting what it has charged already and what its worker holds. Only a
        general key that can write and execute edits it, and only a limit an agent set:
        one the account owner set (`--max-spend` or the dashboard) is refused with
        ``limit_protected``, and so is the account's shared limit, which only the owner
        changes in the dashboard."""
        try:
            validate_spending_cap(limit_microusd)
        except ValueError as error:
            raise UsageError(str(error)) from error
        if workspace_id is None:
            connected = self._read().get("workspace_id")
            if not isinstance(connected, str) or not connected:
                raise SessionError(
                    "this folder is not connected to a workspace; run `leanwarp connect`, or "
                    "name one with --workspace ID"
                )
            workspace_id = connected
        current = self._budget(workspace_id)
        if current["workspace"]["limit_microusd"] == limit_microusd:
            return current
        try:
            answer = self.cloud.set_workspace_budget(
                workspace_id,
                expected_limit_microusd=current["workspace"]["limit_microusd"],
                limit_microusd=limit_microusd,
            )
        except LeanWarpCloudError as error:
            # A resend whose first attempt took effect is refused as stale: that limit
            # is already the one asked for, as a new read shows.
            if not (error.code == "limit_conflict" and error.resent):
                raise
            answer = self.cloud.budget(workspace_id)
        if (answer.get("workspace") or {}).get("workspace_id") != workspace_id:
            raise SessionError("LeanWarp returned a different workspace; try again")
        result = summarized(answer)
        if result["workspace"]["limit_microusd"] != limit_microusd:
            raise SessionError(
                "the workspace's limit changed meanwhile; run `leanwarp budget` and try again"
            )
        return result

    def _budget(self, workspace_id: str | None, *, quick: bool = False) -> dict[str, Any]:
        """The budget, with ``workspace_id``'s limit when one is named, summarized;
        ``quick``: one attempt within `_QUICK_READ_SECONDS`, for a result that waits."""
        answer = (
            self.cloud.budget(
                workspace_id, deadline=time.monotonic() + _QUICK_READ_SECONDS, retry=False
            )
            if quick
            else self.cloud.budget(workspace_id)
        )
        workspace = answer.get("workspace")
        if workspace_id is not None and (
            not isinstance(workspace, dict) or workspace.get("workspace_id") != workspace_id
        ):
            raise SessionError("LeanWarp returned a different workspace; try again")
        return summarized(answer)

    def priced(
        self, stop: dict[str, Any] | None, workspace_id: object = None
    ) -> dict[str, Any] | None:
        """A money ``stop`` (`budget.money_stop`) with what its limit has available now
        and what starting the workspace's worker needs, from one budget read of
        ``workspace_id`` or the connected workspace; as it is when that cannot be read
        at once."""
        if stop is None:
            return None
        if not isinstance(workspace_id, str) or not workspace_id:
            try:
                workspace_id = self._read().get("workspace_id")
            except (LeanWarpError, OSError):
                workspace_id = None
        try:
            budget = self._budget(
                workspace_id if isinstance(workspace_id, str) and workspace_id else None,
                quick=True,
            )
            return stop_now(stop, budget)
        except (LeanWarpError, OSError, KeyError, TypeError, ValueError):
            return stop

    def _quiet_budget(self, workspace_id: object) -> dict[str, Any] | None:
        """`budget` for a note, or None when one quick read cannot tell: a note never
        fails or holds up the command it accompanies."""
        if not isinstance(workspace_id, str) or not workspace_id:
            return None
        try:
            return self._budget(workspace_id, quick=True)
        except (LeanWarpError, OSError, KeyError, TypeError, ValueError):
            return None

    def _check_cap(self, workspace: Mapping[str, Any], max_spend_microusd: int | None) -> None:
        """Refuse a `--max-spend` on a workspace that exists unless the account owner's
        protected limit there already is that amount: a key never sets or changes one.
        The budget is read only when the workspace's record matches, and its one answer
        decides both the amount and who set it."""
        if max_spend_microusd is None:
            return
        different = SessionError(
            "this project's workspace has a different spending limit; ask the account "
            "owner to change it in the dashboard, or omit the limit to keep it"
        )
        if workspace.get("max_spend_microusd") != max_spend_microusd:
            raise different
        limit = self._budget(str(workspace["workspace_id"]))["workspace"]
        if limit["limit_microusd"] != max_spend_microusd:
            raise different
        if limit.get("editable_by") != "owner":
            raise SessionError(
                "this workspace's limit was set by an agent (`leanwarp budget set`), so "
                "--max-spend cannot protect it; omit --max-spend to keep it, or ask the "
                "account owner to set it in the dashboard"
            )

    def _workspace_environment(
        self, workspace_id: str, max_spend_microusd: int | None
    ) -> dict[str, Any] | None:
        """The environment workspace ``workspace_id`` was made in, if it has a base: read
        before anything else, as this account's, under the cap asked for."""
        workspace = self.cloud.workspace(workspace_id)
        if workspace.get("workspace_id") != workspace_id:
            raise SessionError("LeanWarp returned a different workspace; try again")
        self._check_cap(workspace, max_spend_microusd)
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
        self._check_cap(workspace, max_spend_microusd)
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
        return self._parse_manifest(state, workspace_id, self.cloud.workspace_files(workspace_id))

    @staticmethod
    def _parse_manifest(
        state: Mapping[str, Any], workspace_id: str, remote: Mapping[str, Any]
    ) -> tuple[int, dict[str, str | None]]:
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
        """The account's workspaces, marking the one this project is connected to.

        Each names as ``project`` the Lake package its environment's base was built
        from, where it has one.
        """
        connected = self._read().get("workspace_id")
        listed = self.cloud.workspaces().get("workspaces")
        if not isinstance(listed, list) or not all(isinstance(item, dict) for item in listed):
            raise SessionError("LeanWarp's workspace list was incomplete; try again")
        projects = self._environment_projects()
        workspaces = []
        for item in listed:
            project = projects.get(item.get("environment_id"))
            named = {} if project is None else {"project": project}
            workspaces.append(
                {**item, **named, "this_project": item.get("workspace_id") == connected}
            )
        return {"workspaces": workspaces}

    def _environment_projects(self) -> dict[str, str]:
        """The Lake package each environment's base was built from, by environment ID;
        none with a workspace-only key, which cannot list environments."""
        try:
            listed = self.cloud.environments()["environments"]
        except LeanWarpCloudError as error:
            if error.status == 403 and error.code == "leanwarp_key_scope_denied":
                return {}
            raise
        return {
            environment["environment_id"]: base["project"]
            for environment in listed
            if isinstance(environment, Mapping)
            and isinstance(environment.get("environment_id"), str)
            and isinstance(base := environment.get("base"), Mapping)
            and isinstance(base.get("project"), str)
        }

    def history_page(
        self, *, workspace_id: str | None = None, cursor: str | None = None
    ) -> dict[str, Any]:
        """One page of a workspace's operations with their results, newest first.

        Defaults to this project's workspace. Pass ``next_cursor`` for the next,
        older page; it is None after the last one.
        """
        if workspace_id is None:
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
        # Each as `wait` reads it: one a warning failed (`warnings_as_errors`) here too.
        noted = [self._noted(operation) for operation in operations]
        return {"workspace_id": workspace_id, "operations": noted, "next_cursor": following}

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
        state = self._read()
        versions = self.cloud.versions()
        resources = self.cloud.resources()
        report: dict[str, Any] = {
            **published_worker_resources(resources),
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
            workspace = self.cloud.workspace(state["workspace_id"])
        except LeanWarpCloudError as error:
            if not _absent(error):
                raise
            return {
                **report,
                "connected": False,
                "workspace_gone": True,
                "compatible": False,
                "message": str(_gone(state["workspace_id"])),
            }
        try:
            changed = self._changed_environment(state, inputs)
        except ProjectError as error:
            return {**report, "compatible": False, "message": str(error)}
        if changed is not None:
            if (
                changed
                and base is not None
                and not inputs.plain
                and inputs.digest != state["environment"][1]
                and not self._ephemeral_matches(state)
                and workspace.get("max_spend_microusd") is None
                and self._automatic_base(state["workspace_id"]) is not None
            ):
                if not report["compatible"]:
                    return report
                report["message"] = (
                    "Project dependencies changed. The next `leanwarp sync` or proof command "
                    "will reuse a matching base or prepare a separate one and replace this "
                    "workspace."
                )
                return report
            return {
                **report,
                "compatible": False,
                "message": (
                    base_changed(
                        changed,
                        found_nothing(state.get("input_observations", {})),
                        connected=True,
                        ephemeral=self._ephemeral_matches(state),
                    )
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

    @_noticed
    def sync(self) -> dict[str, Any]:
        _refuse_subfolder(self.root)
        with self._locked() as state:
            self._settle(state)
            try:
                return self._sync(state, refresh=True)[0]
            finally:
                # One sent nothing, or another connection carried it.
                self.cloud._drop_early()

    def _sync(
        self, state: dict[str, Any], *, wait: int = MAX_EXECUTION_SECONDS, refresh: bool = False
    ) -> tuple[dict[str, Any], ProjectInputs]:
        """The sync's receipt, and the validated inputs it read."""
        hold = _Hold(wait, inline=False)
        update, hashes, inputs = self._source_update(state, refresh=hold if refresh else None)
        if update is None:
            receipt = {"workspace_id": self._workspace(state), "revision": state["revision"]}
            return receipt, inputs
        self._await_previous(state, hold)
        return self._request(state, "sync_files", update, hashes=hashes, hold=hold), inputs

    def _source_update(
        self, state: dict[str, Any], *, requests: bool = True, refresh: _Hold | None = None
    ) -> tuple[dict[str, Any] | None, dict[str, str | None], ProjectInputs]:
        """The update this project's sources need, or None, the changes it leaves the
        workspace with, by hash, and the validated inputs. ``requests`` where a request
        follows on this thread, which then need not wait to connect."""
        _check_apply_recovery(self.directory)
        if requests:
            self.cloud._open_early()
        self._workspace(state)
        inputs = self._environment(state, refresh=refresh)
        # Files the configuration read are supplied by the environment as the
        # build read them, not by workspace sources. Validate their observations
        # above before omitting them. A listed directory fixes its entries, not the contents
        # of every source below it, so exclude only exact observed paths.
        sources = self._sources(state)
        upload, delete, restore = _update(state, sources, state["files"])
        if not (upload or delete or restore):
            return None, sources.changes, inputs
        self._warn(data_file_note(sources.data_readers.intersection(upload)))
        update: dict[str, Any] = {
            "workspace_id": self._workspace(state),
            "expected_revision": state["revision"],
            "files": {path: sources.texts[path] for path in upload},
            "delete_paths": delete,
        }
        if restore:
            update["restore_paths"] = restore
        return update, sources.changes, inputs

    @_noticed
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
        _batch: Sequence[str] = (),
        _analysis: Path | None = None,
        _hold: _Hold | None = None,
    ) -> dict[str, Any]:
        """Sync acknowledged source, then submit without hiding a second paid operation.

        ``_pinned`` submits only in that workspace, on that base, at that revision, with
        nothing to sync: otherwise nothing is sent and ``_Superseded`` is raised.
        ``_folder`` is the project folder to submit from: never another put at its path
        since.

        ``_batch`` are the files this batch is split from, refused as one.

        ``_analysis`` is the folder of the analysis an ``analyze`` is for: the operation
        is kept there as it is accepted, even by another command's resend.

        ``_hold`` asks the service to hold the submission until its operation ends, up
        to its wait (`_sent`), so a short one is answered by its result.

        A file is checked with the Lean options of the library that holds it, unless the
        payload names ``lean_options``. A ``check_files`` whose files build with different
        ones takes an operation for each, so it is refused here: `submit_and_wait` splits
        it."""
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
        asked, timeout_seconds = timeout_seconds, execution_timeout(kind, payload, timeout_seconds)
        files = payload.get("files") if kind == "check_files" else [payload.get("file")]
        against = payload.get("against") if kind == "verify_target" else None
        if against is not None:
            files = [payload.get("file"), against]
        named = _batch or files
        unnamed = [
            file
            for file in (named if isinstance(named, list | tuple) else ())
            if isinstance(file, str) and module_path_problem(file) is not None
        ]
        if unnamed:
            # Read only for a file no module path from the project's folder names.
            directories = self._source_roots(self._read())
            for file in unnamed:
                if (problem := module_path_problem(file, directories)) is not None:
                    raise ProjectError(problem)
        try:
            json.dumps(dict(payload), allow_nan=False)
        except ValueError as error:
            raise UsageError(
                "the payload holds NaN or infinity, which JSON cannot carry"
            ) from error
        with self._locked(_folder) as state:
            _hold = _hold or _Hold(timeout_seconds or MAX_EXECUTION_SECONDS, inline=False)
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
                update, hashes, _ = self._source_update(
                    state, refresh=_hold if _pinned is None else None
                )
            if _pinned is not None and (update is not None or _pin(state) != _pinned):
                raise _Superseded
            if isinstance(named, list | tuple) and all(isinstance(path, str) for path in named):
                self._refuse_unheld(state, named, hashes, update)
            # The options are read from the very lakefile the environment was judged by.
            with _superseding(_pinned):
                lakefile = self._environment(state).lean_options
            if kind == "analyze":
                # Its modules are in any of the libraries, never in an executable.
                lakefile = lakefile.of_libraries()
            groups = _option_groups(lakefile, files, payload)
            if len(groups) > 1 and against is not None:
                raise UsageError(
                    f"the lakefile gives {payload.get('file')} and its challenge {against} "
                    "different Lean options, under which one statement can mean two things: "
                    "move the challenge into the library of the file it is for"
                )
            if len(groups) > 1:
                raise UsageError(
                    "these files belong to libraries with different Lean options, and an "
                    "operation checks with one set: submit each group on its own, or use "
                    "submit_and_wait"
                )
            options = lakefile.of(groups[0][0] if groups else None).applied
            # What the result says each file, or a proof in none, was checked without,
            # and the files whose warnings fail them.
            ignored: dict[str, list[str]] = {}
            warned: list[str] = []
            for path in files if isinstance(files, list | tuple) else [None]:
                own = lakefile.of(path)
                own.check_names()
                given = payload.get("lean_options", own.applied)
                # One that is not an object is the service's to refuse.
                sent = given.keys() if isinstance(given, Mapping) else ()
                judged = kind in ("check", "check_files") and _treats_warnings_as_errors(
                    self.root, own, path
                )
                if judged:
                    warned.append(str(path))
                if names := _checked_without(own, judged, sent):
                    ignored[str(path or "")] = names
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
            if update is None and settled is not None and _same_submission(settled[0], body, asked):
                return settled[1]
            # A recovered submission above may itself be the one holding the workspace.
            self._await_previous(state, _hold)
            fails = {"files": warned, "draft": payload.get("strict") is False} if warned else None
            if update is None:
                return self._request(
                    state,
                    "submit",
                    body,
                    pinned=_pinned,
                    ignored=ignored,
                    warned=fails,
                    analysis=_analysis,
                    hold=_hold,
                )
            # Changed sources travel with the operation: one request, not two.
            return self._request(
                state,
                "run",
                {**update, **body},
                hashes=hashes,
                ignored=ignored,
                warned=fails,
                analysis=_analysis,
                hold=_hold,
            )

    @_noticed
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
        _batch: Sequence[str] = (),
        _to_end: bool = False,
        _exclude_stop: bool = False,
    ) -> dict[str, Any]:
        """Submit, then poll briefly for the result in the same call.

        The service holds the submission until its operation ends, up to the wait, so
        a short operation's result is its answer; one still running is then polled for
        what is left of the wait, including time waiting for a busy workspace.
        After acknowledgement, an expired wait or failed poll returns the
        still-running operation. The caller continues with wait().
        Polling never cancels server work.

        A ``check_files`` whose files belong to libraries with different Lean options
        runs as one operation for each set of options, in turn, and comes back as one
        result (see `_split_batch`): ``_to_end`` waits for each to finish.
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
        asked: dict[str, Any] = {
            "resource_profile": resource_profile,
            "timeout_seconds": timeout_seconds,
            "retention": retention,
            "_folder": folder,
        }
        if kind == "check_files":
            lakefile = project_lean_options(self.root)
            groups = _option_groups(lakefile, payload.get("files"), payload)
            if len(groups) > 1:
                return self._split_batch(
                    groups,
                    payload,
                    None if _to_end else wait_seconds,
                    {**asked, "_exclude_stop": _exclude_stop},
                )
        # Blocking commands keep their execution-sized admission wait. Hold the
        # submission like an inline call, then leave polling to the blocking caller.
        # check --all asks for zero here and manages its own progress and deadline.
        if _to_end:
            limit = execution_timeout(kind, payload, timeout_seconds)
            hold = _Hold(limit or MAX_EXECUTION_SECONDS, inline=wait_seconds > 0)
        else:
            hold = _Hold(wait_seconds)
        operation = self.submit(
            kind,
            payload,
            _pinned=_pinned,
            _batch=_batch,
            _hold=hold,
            **asked,
        )
        left = 0.0 if _to_end else hold.left()
        if _exclude_stop and hold.started_at is not None and not _to_end:
            # Only the CLI default gives the result back the time spent waiting
            # for a prior stop. An explicit wait remains one budget.
            left += (operation.get("timing") or {}).get("stop_wait_ms", 0) / 1000
        if left <= 0 or operation.get("state") in _TERMINAL_STATES:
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
            latest = self.cloud.wait(operation["operation_id"], timeout=left)
        except OperationTimeout as error:
            latest = error.operation or operation
        except (LeanWarpTransportError, LeanWarpCloudError):
            latest = operation
        latest = self._checked_operation(submitted, latest)
        self._note_finished(latest, folder)
        return latest

    def _split_batch(
        self,
        groups: list[list[str]],
        payload: Mapping[str, Any],
        wait_seconds: float | None,
        asked: Mapping[str, Any],
    ) -> dict[str, Any]:
        """One ``check_files`` operation for each of ``groups``, in turn and at one
        revision, as the result one operation of all their files would have: every row in
        the order asked for, with ``operations`` naming each operation.

        Within ``wait_seconds``, or without a limit when None. One still running then is
        the result's ``operation_id``, for `wait` to collect. ``not_sent`` lists the files
        of the groups after it, or after one that a changed file, a refusal, a spending
        limit or the credit stopped, or that was cancelled, and ``stopped`` says why.
        """
        files = payload["files"]
        if not len(set(files)) == len(files) <= MAX_BATCH_FILES:
            # As the service refuses one operation of them.
            raise UsageError(f"check_files takes up to {MAX_BATCH_FILES} different files")
        started = time.monotonic()
        limit = execution_timeout("check_files", payload, asked["timeout_seconds"])
        shown: dict[str, Any] = {"kind": "check_files", "state": "completed", "operations": []}
        rows: dict[object, dict[str, Any]] = {}
        pinned: _Pin | None = None
        waiting = deque(groups)
        while waiting and "stopped" not in shown:
            left = (
                _HELD_SUBMIT_SECONDS
                if wait_seconds is None
                else wait_seconds - (time.monotonic() - started)
            )
            try:
                operation = self.submit_and_wait(
                    "check_files",
                    {**payload, "files": waiting[0]},
                    wait_seconds=max(0.0, left),
                    _to_end=wait_seconds is None,
                    _pinned=pinned,
                    _batch=files,
                    **asked,
                )
            except (_Superseded, LeanWarpError) as error:
                if pinned is None:
                    raise
                why = str(error) or "a project file changed since this check began"
                shown["stopped"] = f"{why}; check the files in `not_sent` again"
                break
            waiting.popleft()
            if asked.get("_exclude_stop"):
                started += (operation.get("timing") or {}).get("stop_wait_ms", 0) / 1000
            if wait_seconds is None and not OperationOutcome(operation).terminal:
                # One that cannot be read to its end is reported as still running.
                with suppress(LeanWarpError):
                    operation = self.wait(
                        timeout=block_seconds(limit), operation_id=operation["operation_id"]
                    )
            ended = summary(reported(operation))
            shown["operations"].append(ended)
            pinned = (
                operation["workspace_id"],
                operation.get("base_sha256"),
                operation["revision"],
            )
            shown.update(zip(("workspace_id", "base_sha256", "revision"), pinned, strict=True))
            entries = (OperationOutcome(operation).result or {}).get("results")
            rows |= {row.get("file"): row for row in entries or () if isinstance(row, dict)}
            if not OperationOutcome(operation).terminal:
                shown.update(
                    operation_id=operation["operation_id"],
                    state=operation.get("state"),
                    stopped="an operation is still running: `leanwarp wait` collects it"
                    + ("; then check the files in `not_sent`" if waiting else ""),
                )
            elif financially_stopped(operation):
                shown.update(money_stop=ended["money_stop"], stopped=ended["stopped"])
            elif _cancelled(operation):
                # Whoever cancelled it meant to stop paying: no more parts are sent.
                shown["stopped"] = (
                    f"operation {operation['operation_id']} was cancelled, so "
                    + ("no more were sent; " if waiting else "")
                    + "check the files it left `not_checked`"
                    + (" and those in `not_sent`" if waiting else "")
                    + " again"
                )
        if waiting:
            shown["not_sent"] = [file for group in waiting for file in group]
        unchecked = {"status": "not_checked", "diagnostics": []}
        results = [rows.get(file, {"file": file, **unchecked}) for file in files]
        counts = {
            name: sum(row.get("status") in statuses for row in results)
            for name, statuses in BATCH_COUNTERS.items()
        }
        result = {
            "status": batch_status(counts, entries=len(files)),
            "strict": payload.get("strict", True),
            **counts,
            "results": results,
        }
        return SplitBatch(**shown, result={"result": result})

    @_noticed
    def analyze(
        self,
        analyzer: str,
        modules: Sequence[str],
        *,
        imports: Sequence[str] = (),
        timeout: int | None = None,
        retry_failed: bool = False,
        output: str | Path | None = None,
        wait_seconds: float | None = None,
        on_progress: Callable[[dict[str, int]], None] | None = None,
    ) -> Analysis:
        """Run a Lean program over built modules, one at a time, and keep its data here.

        ``analyzer`` is a ``.lean`` file of the project that defines one public
        ``analyze : Name → MetaM (Array a)`` (``a`` with a ``ToJson``), or ``"exports"``,
        LeanWarp's own. ``modules`` names modules, each exactly or as ``Prefix.*``, of the
        project or of its packages; ``imports`` others it can look at. ``timeout`` is the
        seconds each module has (60 by default, at most 300).

        Each page is written below ``.leanwarp/analyses`` (or in ``output``) before the
        next is asked for. The same call continues an analysis that ended early, however
        it did, and asks only for what is not here; ``retry_failed`` first runs the
        modules that failed again. After a change of a source it reads, it starts again
        in the same folder, what it had kept in a folder below. ``wait_seconds`` bounds
        this call, not the work.
        """
        from .analysis import run

        return run(
            self,
            analyzer,
            modules,
            imports=imports,
            timeout=timeout,
            retry_failed=retry_failed,
            output=output,
            wait_seconds=wait_seconds,
            on_progress=on_progress,
        )

    def _settle_now(self) -> None:
        """Send again a request another command left, before acting on a newer one."""
        with self._locked() as state:
            self._settle(state)

    def _sent_analysis(self, operation_id: str) -> tuple[dict[str, Any], bool] | None:
        """An analysis sent from here, and whether the project's sources are still those
        it runs on. None once LeanWarp no
        longer has it, or this project has another workspace or base."""
        with self._locked() as state:
            try:
                operation = self._checked_named(
                    state, operation_id, self.cloud.operation(operation_id)
                )
            except SessionError:
                return None
            except LeanWarpCloudError as error:
                if error.status == 404 and error.code == "not_found":
                    return None
                raise
            update, _, _ = self._source_update(state, requests=False)
            return operation, update is None and operation["revision"] == state["revision"]

    def _read_analysis(self, operation_id: str) -> None:
        """An analysis's answer, its records kept here, needs no room in the account's
        history."""
        with suppress(LeanWarpCloudError, LeanWarpTransportError):
            self.cloud.delete_operation(operation_id)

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
        ignored: Mapping[str, list[str]] | None = None,
        warned: Mapping[str, Any] | None = None,
        analysis: Path | None = None,
        hold: _Hold | None = None,
    ) -> dict[str, Any]:
        """Journal the request, then send it. ``ignored`` are the Lean options a
        submission's files are checked without, for its result to name; ``warned`` the
        files a warning fails, and whether the check is a draft (`warnings_as_errors`);
        ``analysis`` the folder of the analysis it is for; ``hold`` how long the
        service may hold it (`_sent`), never journaled."""
        pending = {
            "method": method,
            # Own the JSON snapshot before saving or sending it. Caller-owned
            # lists and dictionaries must not diverge from the durable intent.
            "arguments": json.loads(json.dumps(arguments, ensure_ascii=False, allow_nan=False)),
            "idempotency_key": idempotency_key or uuid4().hex,
            "hashes": None if hashes is None else dict(hashes),
            **({"lean_options_ignored": ignored} if ignored else {}),
            **({"warning_as_error": warned} if warned else {}),
            **({"analysis": str(analysis)} if analysis is not None else {}),
        }
        while True:
            state["pending"] = pending
            # Nothing is sent yet: a pinned batch that cannot record it stops there.
            with _superseding(pinned):
                self._save(state)
            try:
                return self._replay(state, pinned=pinned, first=True, hold=hold)
            except LeanWarpCloudError as busy:
                # Only after definite refusal and reconciliation of any committed
                # upload. An interrupted wait leaves no work to send later.
                if hold is None or state["pending"] is not None:
                    raise
                with _superseding(pinned):
                    self._wait_busy(state, hold, busy)
                # The same body and key replay even a partially committed run.

    def _wait_busy(
        self,
        state: dict[str, Any],
        hold: _Hold,
        busy: LeanWarpCloudError,
        inputs: ProjectInputs | None = None,
    ) -> None:
        if (busy.status, busy.code) != (409, "workspace_busy"):
            raise busy
        if (left := hold.left()) > 0:
            with self._waiting(state, hold, inputs):
                time.sleep(min(1.0, left))
        if hold.left() <= 0:
            raise reworded(busy, _BUSY_TIMEOUT) from None

    def _replay(
        self,
        state: dict[str, Any],
        *,
        deliberate: bool = False,
        pinned: _Pin | None = None,
        first: bool = False,
        hold: _Hold | None = None,
    ) -> dict[str, Any]:
        """Send the journaled request, never sent before if ``first``, and then held
        as ``hold`` asks (`_sent`). A resend of a pinned submission whose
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
                    result = self._sent(method, pending, hold, check)
        except LeanWarpTransportError as error:
            if method in {"run", "submit"} and error.retryable:
                pending_error = reworded(
                    error,
                    "Could not reach LeanWarp. The operation may already have run. "
                    "Once reconnected, use `leanwarp recover` or `leanwarp wait` "
                    "before submitting again.",
                )
                pending_error.pending_submission = True
                raise pending_error from error
            raise
        except LeanWarpCloudError as error:
            # Definite rejection has no accepted effect. Auth/transient/ambiguous
            # errors keep the intent recoverable, including a rotated key later.
            rejected = error.status in {400, 404, 409, 413, 422}
            unread = error.code in UNREAD_CODES
            if unread:
                # Only an earlier attempt can have taken effect. Reading the files back
                # settles an update; work it may have started stays to be resent.
                rejected = (first and not error.resent) or method == "sync_files"
            if rejected:
                # A pinned batch that cannot record the refusal stops there, the
                # request still in the journal to settle.
                with _superseding(pinned):
                    if method == "run" or (unread and method == "sync_files"):
                        self._settle_rejected_update(state, pending)
                    else:
                        state["pending"] = None
                        self._save(state)
            if method != "create_workspace" and _absent(error):
                raise _gone(state["workspace_id"]) from error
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
            mark = _read_mark(self.automatic)
            if isinstance(mark, dict) and mark.get("create") == pending["idempotency_key"]:
                bound = {"workspace_id": result["workspace_id"], "base": mark.get("base")}
                with suppress(OSError):
                    self._write(self.automatic, json.dumps(bound).encode())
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
            record = {
                "operation_id": result["operation_id"],
                "sources": sources,
                "lean_options_ignored": pending.get("lean_options_ignored"),
                "warning_as_error": pending.get("warning_as_error"),
            }
            # A later poll only knows the server's timings. Keep our wait with
            # the latest submission, bound to the same operation ID.
            timing = result.get("timing")
            if isinstance(timing, dict) and "stop_wait_ms" in timing:
                record["stop_wait_ms"] = timing["stop_wait_ms"]
        # Accepted: a pinned batch that cannot record it stops there, its request kept
        # in the journal as it was sent, to be recovered with the same key.
        with _superseding(pinned):
            if method in {"submit", "run"}:
                # Keep the exact request replayable until its apply binding is durable.
                # Replaying after either write is interrupted uses the same key.
                warned, operation_id = record["warning_as_error"], record["operation_id"]
                if warned and _WARNED_ID.fullmatch(operation_id):
                    # Its own, for its result read once another is submitted.
                    raw = json.dumps(warned, ensure_ascii=False).encode("utf-8")
                    self._write(self._warned(operation_id), raw)
                    self._prune_warned(operation_id)
                self._write(self.submitted, json.dumps(record, ensure_ascii=False).encode("utf-8"))
                if isinstance(pending.get("analysis"), str):
                    from .analysis import sent

                    named = pending.get("lean_options_ignored") or {}
                    ignored = [*named.get("", ())]
                    # Until its folder keeps it, the request stays in the journal to resend.
                    sent(Path(pending["analysis"]), result["operation_id"], payload, ignored)
            state["pending"] = None
            self._save(state)
        return self._noted(result) if method in {"submit", "run"} else result

    def _sent(
        self,
        method: str,
        pending: Mapping[str, Any],
        hold: _Hold | None,
        check: Callable[[], None],
    ) -> dict[str, Any]:
        """Send a journaled request as its own method answers it. A submission with
        ``hold`` goes through ``run``, which holds one with or without changed sources,
        the service holding it until its operation ends or for the hold's wait (at most
        `_HELD_SUBMIT_SECONDS`), counted from now, its send, which it notes. Only a
        request's query names the hold: never its journal, its key's body or a resend,
        which ``check`` comes before."""
        send: Callable[..., dict[str, Any]] = getattr(self.cloud, method)
        arguments = {**pending["arguments"], "idempotency_key": pending["idempotency_key"]}
        if hold is None:
            return send(**arguments)
        # Limit the server hold, leaving the normal transport timeout for the
        # response and any same-key resend after a dropped response.
        hold.start()
        if not hold.inline or hold.left() <= 0:
            return send(**arguments)
        # Blocking commands can have a much longer execution budget. Only an
        # inline wait can extend the retry window for a stopping worker.
        arguments["_stop_deadline"] = time.monotonic() + min(hold.left(), MAX_INLINE_WAIT_SECONDS)

        def held() -> dict[str, Any]:
            # Sent once: a failure is resent without the hold (`_held_submission`).
            receipt = self.cloud.run(
                **arguments,
                wait_seconds=min(max(0, hold.left()), _HELD_SUBMIT_SECONDS),
                _retry=False,
            )
            return receipt if method == "run" else self._ran_operation(pending, receipt)

        return self.cloud._held_submission(held, lambda: send(**arguments), check)

    def _await_previous(
        self, state: dict[str, Any], hold: _Hold, inputs: ProjectInputs | None = None
    ) -> None:
        own = state.get("operation_id")
        if not own or self._cached("finished_operation") == own:
            return
        started = time.monotonic()
        previous = self._previous_operation(state)
        if previous is None or previous.get("state") in _TERMINAL_STATES:
            return
        if hold.started_at is None:
            hold.started_at = started
        if (left := hold.left()) > 0:
            with self._waiting(state, hold, inputs):
                try:
                    self._checked_operation(state, self.cloud.wait(own, timeout=left))
                except OperationTimeout:
                    raise SessionError(
                        _BUSY_TIMEOUT, code="operation_running", retryable=True
                    ) from None
                except LeanWarpCloudError as error:
                    if (error.status, error.code) != (404, "not_found"):
                        raise  # Only finished operations expire.
        if hold.left() <= 0:
            raise SessionError(_BUSY_TIMEOUT, code="operation_running", retryable=True)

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

    def _settle_rejected_update(self, state: dict[str, Any], pending: Mapping[str, Any]) -> None:
        """Learn from the service whether a rejected request's update was committed.

        A combined request's update commits before its submission, and an earlier
        attempt may have been accepted, so a rejection can follow a committed update or
        none at all. The manifest says which, and the project adopts only what the
        service already holds: a rejection never writes. That read replaces the rejected
        intent in one save, so if it fails, recovery retries the read and nothing else.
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

    def _submitted(self, operation_id: str) -> dict[str, Any]:
        """What this project recorded of the operation as it submitted it: all of it for
        the latest; for an earlier one of this connection, the files a warning fails
        (`warning_as_error`) if any; or nothing."""
        record = self._record(self.submitted)
        if record.get("operation_id") == operation_id:
            return record
        if not _WARNED_ID.fullmatch(operation_id):
            return {}
        warned = self._record(self._warned(operation_id))
        return {"warning_as_error": warned} if warned else {}

    def _warned(self, operation_id: str) -> Path:
        return self.directory / f"warned-{operation_id}.json"

    def _prune_warned(self, operation_id: str) -> None:
        """Keep about the newest `_WARNED_KEPT` operation records. An entry that cannot be
        read or removed is passed over."""
        if zlib.crc32(operation_id.encode()) % _WARNED_SCANNED_ONE_IN:
            return
        self._in_folder()
        records: list[os.DirEntry[str]] = []
        with suppress(OSError):
            records = [
                entry
                for entry in os.scandir(self.directory)
                if entry.name.startswith("warned-") and entry.name.endswith(".json")
            ]
        if len(records) <= _WARNED_KEPT:
            return

        def written(entry: os.DirEntry[str]) -> int:
            try:
                return entry.stat(follow_symlinks=False).st_mtime_ns
            except OSError:
                return -1

        records.sort(key=written)
        for entry in records[: len(records) - _WARNED_KEPT * 9 // 10]:
            with suppress(OSError):
                os.unlink(entry.path)

    def _record(self, path: Path) -> dict[str, Any]:
        """A JSON object this project recorded at ``path``, or nothing."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:  # Absent, or a link: no record.
            return {}
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return {}
            raw = stream.read(_MAX_JOURNAL_BYTES + 1)
        try:
            record = json.loads(raw)
        except ValueError:
            return {}
        return record if isinstance(record, dict) else {}

    def _submitted_sources(self, operation_id: str) -> list[str]:
        """The files this project asked the operation about, or none if unknown."""
        sources = self._submitted(operation_id).get("sources")
        if not isinstance(sources, list):
            return []
        return [source for source in sources if isinstance(source, str)]

    def recover(self) -> dict[str, Any]:
        """Replay the exact saved request even if local files have since changed."""
        with self._locked() as state:
            if state.get("pending") is None:
                return self._status(state)
            return self._replay(state, deliberate=True)

    def _read_connected(self, workspace_id: str) -> dict[str, Any]:
        """The connected workspace as LeanWarp has it; ``workspace_gone`` once deleted."""
        try:
            return self.cloud.workspace(workspace_id)
        except LeanWarpCloudError as error:
            if _absent(error):
                raise _gone(workspace_id) from error
            raise

    def _status(self, state: dict[str, Any], operation_id: str | None = None) -> dict[str, Any]:
        workspace = self._workspace(state)
        read = self._read_connected(workspace)
        self._keep_change_limits(read, self._command.folder)
        result = {
            "workspace": read,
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
        if (pending := state.get("pending")) is not None:
            result["pending_request"] = pending["arguments"].get("kind", pending["method"])
            result["hint"] = "Run `leanwarp recover` to resolve the pending request."
        if operation_id is not None:
            try:
                result["operation"] = self._checked_named(
                    state, operation_id, self.cloud.operation(operation_id)
                )
            except LeanWarpCloudError as error:
                if error.status != 404 or error.code != "not_found":
                    raise
                result["operation_expired"] = True
        elif pending is None and state.get("operation_id"):
            operation = self._previous_operation(state)
            if operation is None:
                result["operation_expired"] = True
            else:
                result["operation"] = operation
        return result

    @_noticed
    def status(self, *, operation_id: str | None = None) -> dict[str, Any]:
        """The workspace and the latest operation, or the one named. A request
        awaiting recovery replaces the latest operation. A folder
        never connected is told so, and left as it was; one whose workspace LeanWarp no
        longer has raises `SessionError` ``workspace_gone``, naming `disconnect`. An
        operation a spending limit or the credit stopped has its `money_stop`, priced as
        `wait` prices it."""
        if not os.path.lexists(self.directory):
            self._workspace({})
        with self._locked() as state:
            shown = self._status(state, operation_id)
        operation = shown.get("operation")
        if isinstance(operation, dict) and financially_stopped(operation):
            stop = money_stop(operation["error_code"], operation.get("error_scope"))
            shown["operation"] = {
                **operation,
                "money_stop": self.priced(stop, operation.get("workspace_id")),
            }
        return shown

    def _target(self, state: dict[str, Any], operation_id: str | None) -> str:
        """The operation a command acts on: the one named, or this project's latest."""
        if operation_id is not None:
            self._workspace(state)
            return operation_id
        self._settle(state)
        latest = state.get("operation_id")
        if not isinstance(latest, str):
            raise SessionError(_NO_OPERATION)
        return latest

    @_noticed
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

        Unless one is named, this project's base build that still runs is cancelled
        instead, also while `connect` waits for it: the one this folder's connect
        recorded, read first, so a finished build, or another project's, is never
        cancelled. The result is then ``status`` `cancel_requested`, or `already_failed`
        for a build that failed and is finishing its cleanup, a ``message``, and the
        build, as ``environment``. With no such build and no operation of its own, or
        while `connect` has not yet recorded its build, nothing is cancelled, and the
        error names the builds the account runs.
        """
        if operation_id is None and (build := self._running_build()) is not None:
            environment = self.cloud.cancel_environment(
                build["environment_id"], build["attempt_id"]
            )
            # LeanWarp refuses to cancel a build that has ended, but accepts, and leaves
            # as it is, one that failed and is still cleaning up: that one has an error.
            error = environment.get("error")
            if error:
                code = error.get("code") if isinstance(error, dict) else None
                return {
                    "status": "already_failed",
                    "message": _BUILD_ALREADY_FAILED.format(
                        f" with `{code}`" if isinstance(code, str) else ""
                    ),
                    "environment": environment,
                }
            return {
                "status": "cancel_requested",
                "message": _BUILD_CANCEL_REQUESTED,
                "environment": environment,
            }
        try:
            with self._locked() as state:
                pending = state.get("pending") or {}
                if operation_id is None and pending.get("method") in {"submit", "run"}:
                    # Resending it could start the very work this is meant to stop: only
                    # `recover` resends it. A legacy subfolder is refused first, as ever.
                    self._refuse_subfolder_resend(pending)
                    raise SessionError(_UNSETTLED_REQUEST)
                target = self._target(state, operation_id)
                try:
                    if operation_id is not None:
                        self._checked_named(state, operation_id, self.cloud.operation(target))
                    return self._checked_named(state, operation_id, self.cloud.cancel(target))
                except LeanWarpCloudError as error:
                    if error.status == 404 and error.code == "not_found":
                        raise SessionError(_OPERATION_EXPIRED) from error
                    raise
        except SessionError as error:
            if operation_id is None and str(error) in (_BUILDING_MESSAGE, _NO_OPERATION):
                self._refuse_unknown_build(error)
            raise

    def _record_build(self, environment: Mapping[str, Any]) -> None:
        """Note the build this folder's connect waits on, for `cancel`."""
        build = {key: environment.get(key) for key in ("environment_id", "attempt_id")}
        if build != self._recorded_build() and all(isinstance(v, str) for v in build.values()):
            self._write(self.build, json.dumps(build).encode("utf-8"))

    def _recorded_build(self) -> dict[str, str] | None:
        """The build this folder's connect last noted, if it holds one this SDK wrote."""
        build = _read_mark(self.build)
        if (
            isinstance(build, dict)
            and set(build) == {"environment_id", "attempt_id"}
            and all(isinstance(value, str) and value for value in build.values())
        ):
            return build
        return None

    def _running_build(self) -> dict[str, str] | None:
        """The build this folder's connect noted, if LeanWarp says that very attempt still
        builds: a cancel names the attempt, so it never ends a later one either."""
        build = self._recorded_build()
        if build is None:
            return None
        try:
            read = self.cloud.environment(build["environment_id"])
        except LeanWarpCloudError as error:
            if _absent(error):
                return None
            raise
        if read.get("state") == "building" and read.get("attempt_id") == build["attempt_id"]:
            return build
        return None

    def _refuse_unknown_build(self, error: SessionError) -> None:
        """Refuse to guess which build to cancel when this folder noted none that runs:
        name those the account runs, if any, which only the dashboard cancels."""
        running = [
            environment
            for environment in self.cloud.environments()["environments"]
            if isinstance(environment, dict) and environment.get("state") == "building"
        ]
        if not running:
            return

        def named_build(environment: Mapping[str, Any]) -> str:
            base = (environment.get("base") or {}).get("name")
            return (
                f"{environment.get('environment_id')} ({f'base {base}' if base else 'no base'}, "
                f"started {environment.get('created_at')})"
            )

        named = "; ".join(named_build(environment) for environment in running)
        raise SessionError(
            f"{error}. This folder's connect has noted no build that still runs, so none is "
            f"cancelled; builds that run for this account: {named}. Cancel the one you mean "
            "in the dashboard, or wait until `leanwarp connect` here shows its build's ID "
            "and run `leanwarp cancel` again",
            code=error.code,
            retryable=error.retryable,
        ) from error

    def disconnect(self) -> dict[str, Any]:
        """Forget a stopped connection so this project can connect to another environment.

        A connection whose workspace LeanWarp answers it no longer has is forgotten as
        well, with ``workspace_gone``, and any request saved for it with it: nothing is
        resent or asked to stop. Any other failure to read the workspace keeps the
        connection.
        """
        with self._locked() as state:
            # As the resend below would: nothing is sent from a legacy subfolder.
            self._refuse_subfolder_resend(state.get("pending"))
            connected = state.get("workspace_id")
            # Before any resend: one to a workspace LeanWarp no longer has can only fail,
            # or be refused here first, as for a changed toolchain.
            if (
                isinstance(connected, str)
                and connected
                and self._read_or_forget(state, connected) is None
            ):
                return _disconnected_gone(connected)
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
            # Read again: the resend may have just named it, as a lost creation's does.
            workspace = self._read_or_forget(state, workspace_id)
            if workspace is None:
                return _disconnected_gone(workspace_id)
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

    def _read_or_forget(self, state: dict[str, Any], workspace_id: str) -> dict[str, Any] | None:
        """The connected workspace; None once LeanWarp answers it has no such workspace,
        and this project has forgotten it: nothing runs or bills there any more."""
        try:
            return self.cloud.workspace(workspace_id)
        except LeanWarpCloudError as error:
            if not _absent(error):
                raise
        self._forget(state)
        return None

    def _ephemeral_mark(self) -> dict[str, str] | None:
        """The ephemeral mark, or None if absent or not one this SDK wrote."""
        mark = _read_mark(self.ephemeral)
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
        self._unbind(state)
        self._save(state)
        # Removed only from the folder the command holds: never another put in its place.
        for path in (self.listing, self.ephemeral, self.automatic):
            self._in_folder()
            path.unlink(missing_ok=True)

    @staticmethod
    def _unbind(state: dict[str, Any]) -> None:
        for key in ("workspace_id", "revision", "operation_id", "operation_revision", "base"):
            state.pop(key, None)
        state["files"] = {}
        state["pending"] = None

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
                    f"The latest operation is {kind} ({operation['operation_id']}). "
                    "Apply uses only the latest result. Rerun the editing tool "
                    "(suggest, sorry2lemma, have2lemma, simplify_proofs or repair_proofs), "
                    "then run `leanwarp apply`."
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
                uploaded, _ = self._sync(state)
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
        never run anything, so there is nothing to stop. Nor is there before the
        workspace exists, while the build this folder's connect noted still runs: that
        build is shared with every folder of the account that waits on it, so it is left
        running, and only `cancel` ends it.
        """
        if delete:
            if generation is not None:
                raise SessionError("a generation-scoped stop cannot delete the workspace")
            return self._tear_down()
        with self._locked() as state:
            if not state.get("workspace_id"):
                if state.get("pending") is not None:
                    return {"status": "no_worker", "recovery_required": True}
                if self._running_build() is not None:
                    return {"status": "no_worker", "note": _STOP_WHILE_BUILDING}
            workspace_id = self._workspace(state)
            try:
                result = self.cloud.stop(workspace_id, generation=generation)
            except LeanWarpCloudError as error:
                if _absent(error):
                    raise _gone(workspace_id) from error
                raise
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

    @_noticed
    def check_all(
        self,
        *,
        strict: bool = True,
        timeout_seconds: int | None = None,
        file_timeout: int | None = None,
        cache: bool = True,
        every_file: bool = False,
        progress: Callable[[Mapping[str, Any]], None] | None = None,
        recheck_libraries: bool = False,
    ) -> dict[str, Any]:
        """Check this project's Lean files, as one result.

        Over a base, they are the files of the modules its build built or tried (its
        libraries, as `lake build` builds them), and every file changed or added since:
        the others the workspace holds are not checked, and ``outside_build`` counts
        them. Otherwise, or with ``every_file``, they are every file the project
        uploads; its top-level ``.gitignore`` and ``.leanwarpignore`` leave others out.

        Files go in sorted order, up to 64 to a ``check_files`` operation, each run
        to completion before the next, since a workspace runs one operation at a
        time. Files of libraries with different Lean options go in different operations,
        and a row's ``lean_options_ignored`` names the lakefile's options its file was
        checked without. ``file_timeout`` bounds each file's own Lean work, in seconds (the
        operations' default, 60, when None); ``timeout_seconds`` bounds each
        operation (a strict one's default is `STRICT_CHECK_SECONDS`). The counts
        (`passed`, `failed`, `unchecked_packages`, `timed_out`,
        `infrastructure_failures`, `not_checked`) count every file once, and every
        file has a row: one no batch reported on, because the run stopped before sending
        it or its operation failed, was cancelled or still runs, is `not_checked` with
        ``failure.kind`` `not_reported`. A batch the workspace's spending limit or the account's
        credit stopped counts the rows it kept, and the batches stop there, with
        ``stopped`` saying why; so does a cancelled batch, and then no second look is sent
        either. An interruption (Ctrl-C) while a batch is sent or waited for ends the
        report there, the batch as still running, and ``stopped`` says how to cancel it:
        it is raised as `CheckAllInterrupted`, a ``KeyboardInterrupt`` with ``report``.
        ``status`` is ``ok``, ``failed`` (a file was refused),
        ``incomplete`` or ``unchecked_packages`` (every file checked, some over
        packages that could not be re-checked). A pass over libraries the environment
        built trusted them, and ``trusted_libraries`` names them in one line
        (`outcome.trusted_libraries`). ``success`` and ``decided`` follow the batch status.
        Both are null if an operation outlived its
        wait (see `block_seconds`), or could no longer be read; its files and the
        rest are then ``not_checked``, ``running`` names it, its entry in
        ``operations`` has its state as last read (``unknown`` when no read
        succeeded) and ``waited_seconds``, and ``stopped`` says so and what to
        run. A file whose path is no module
        LeanWarp can check has a local ``not_checked`` row with the path problem.
        ``cannot_check`` lists those same files. Each of ``operations`` has the service's
        ``timing``, and the report's own adds up its main parts (see `_batches_timing`).
        If a project file or its configuration changes between batches, the rest
        are ``not_checked`` and ``stopped`` says why, and which files still wait to
        be checked again alone.

        Files a batch's time limit cut off go again, in batches of their own (see
        `check_run.requeued`), until a batch decides them or one is cut off alone;
        each counts once, by the last batch that decided it. A replacement row
        keeps the operation ID, status and reason of each earlier attempt in
        ``previous_attempts``. Before a retry, ``progress`` receives the counts with
        ``retrying`` naming the files and reason. A file that is
        ``timeout`` among a batch's other files, or whose own
        ``failure.retryable`` is true, is checked again on its own, once, after the
        batches: its row is then
        that check's, with ``rechecked`` set, except that a ``timeout`` stands when
        the file had no verdict alone either. ``hint`` says
        how to give files that timed out longer.
        ``progress``, when given, is told the counts so far after each operation,
        including ``skipped`` (the files in ``cannot_check``), with ``startup_in_queue``
        when it waited for connect to start its worker,
        and every few minutes while one runs, with ``running``: its
        ``operation_id``, ``state`` as last read, ``waited_seconds`` and, where the
        service gives them, ``restarts`` and ``elapsed_ms`` (see `outcome.progress`).

        A strict check can reuse this folder's record (see `check_cache`) for
        plain files and eligible bases (see `build_reads`). With ``cache`` enabled,
        an eligible file that passed before, with itself, its imports and their
        observed inputs unchanged under the same check identity, is ``ok`` with ``cached``
        set, and is not sent again. Either way it records eligible passes. ``cached``
        counts the reused ones, within ``passed``, and then ``note`` says what such a
        result is worth: the record is a local speed-up, which anyone who can write
        the folder can change. ``cache_outdated`` counts the files checked again whose
        passes were recorded only under another check identity, ``cache_older_sdk`` those
        whose only passes an SDK before 0.2.20 recorded, without an identity, and ``note``
        then says so. Over a base whose build failed some modules, a pass is reused only in
        the exact project tree it passed in, and ``note`` says how many failed.

        ``recheck_libraries`` (strict only) re-checks what each file uses of the
        libraries the environment's build compiled instead of trusting them (see
        `LeanWarpCloud.check`); a recorded pass that trusted them is not reused then.
        """
        _refuse_subfolder(self.root)
        if recheck_libraries and not strict:
            raise UsageError("recheck_libraries re-checks for a strict check's verdict")
        # Running it again keeps asking for the re-check: without it, a pass trusts them.
        rerun = "`leanwarp check --all" + (" --recheck-libraries`" if recheck_libraries else "`")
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
            closing.enter_context(self._one_scan(strict=strict))
            with self._locked() as state:
                self._settle(state)
                sync, inputs = self._sync(
                    state, wait=timeout_seconds or MAX_EXECUTION_SECONDS, refresh=True
                )
                lakefile = inputs.lean_options
                workspace, revision = self._workspace(state), state["revision"]
                pinned = _pin(state)
                held = self._held(state)
                identity, snapshot = (
                    self._check_snapshot(state, workspace) if strict else (None, {})
                )
                project = snapshot.get("project")
                if project is None:
                    project = (
                        self._project_build(state, optional=every_file)
                        if strict or not every_file
                        else {}
                    )
                built = self._built_files(state, project)
                selected = None if every_file else built
                # Every batch is of this folder, never a checkout put at its path since.
                folder = self._command.folder
                # Its record too: made while the lock holds this folder, and confirmed so.
                record = closing.enter_context(CheckCache(self.directory))
                folder.check()
                files: list[str] = []
                skipped: list[dict[str, Any]] = []
                outside: list[str] = []
                # The build's source directories, read only for a file no module path
                # from the project's folder names.
                directories: tuple[str, ...] | None = None
                for path in held:
                    if (
                        selected is not None
                        and path not in selected
                        and not state["files"].get(path)
                    ):
                        outside.append(path)
                        continue
                    if (problem := module_path_problem(path)) is not None:
                        if directories is None:
                            directories = self._source_roots(state)
                        problem = module_path_problem(path, directories)
                    if problem is not None:
                        skipped.append(
                            {
                                "file": path,
                                "status": "not_checked",
                                "failure": {
                                    "kind": "module_path",
                                    "retryable": False,
                                    "message": problem,
                                },
                                "diagnostics": [],
                            }
                        )
                    else:
                        lakefile.of(path).check_names()
                        files.append(path)
                cannot_check = [row["file"] for row in skipped]
                # A build that compiles no file of the project checks none, as `lake build`.
                if not (files or cannot_check or outside):
                    raise UsageError("this project has no .lean files to check")
                named_lakefile = inputs.request.get("lakefile")
                disabled = (
                    cache_note(inputs.blobs[named_lakefile["sha256"]])
                    if strict and named_lakefile
                    else None
                )
                keys = (
                    {}
                    if identity is None or disabled
                    else self._file_keys(
                        state, inputs, identity, files, snapshot, project, built, record
                    )
                )
                self._command.capture = None
                cached, outdated, older_sdk = (
                    record.answers(keys, identity, recheck=recheck_libraries)
                    if cache
                    else ({}, 0, 0)
                )
                # The files whose warnings fail them: a pass reused is judged again too.
                warned = {
                    path
                    for path in files
                    if _treats_warnings_as_errors(self.root, lakefile.of(path), path)
                }
                cached = {
                    path: row_warnings_as_errors(row, draft=False) if path in warned else row
                    for path, row in cached.items()
                }
            pending = [path for path in files if path not in cached]

            def finish() -> None:
                """The report's last touches, however it ends: its rows in the project's
                order, the options each was checked without, and how to give files that
                timed out longer. A batch is sent only while the lakefile read above is
                the project's, so its options are those of every row, reused or not."""
                if timing := _batches_timing([sync, *report["operations"]]):
                    report["timing"] = timing
                report["results"] = [
                    _with_ignored(
                        entry,
                        _checked_without(lakefile.of(entry["file"]), entry["file"] in warned),
                    )
                    for entry in sorted(report["results"], key=lambda entry: entry["file"])
                ]
                if trusted := trusted_libraries(report):
                    report["trusted_libraries"] = trusted
                if _UNREAD in lakefile.ignored:
                    report["lean_options_note"] = unread_options_note(self.root)
                if not report["timed_out"]:
                    return
                spent = file_timeout or 60
                if spent >= MAX_FILE_TIMEOUT_SECONDS:
                    report["hint"] = (
                        f"{report['timed_out']} file(s) used all {spent} seconds of Lean's work, "
                        "the most a file can have, so no longer time is possible"
                    )
                    return
                draft = (" --recheck-libraries" if recheck_libraries else "") + (
                    "" if strict else " --draft"
                )
                report["hint"] = (
                    f"{report['timed_out']} file(s) used all {spent} seconds of Lean's work "
                    f"they had: check one with `leanwarp check-files FILE{draft} --file-timeout "
                    f"{MAX_FILE_TIMEOUT_SECONDS}`, or all again with `leanwarp check --all{draft} "
                    f"--file-timeout {MAX_FILE_TIMEOUT_SECONDS}`"
                )

            def told(
                running: Mapping[str, Any] | None = None,
                *,
                finished: Mapping[str, Any] | None = None,
                retrying: Mapping[str, Any] | None = None,
            ) -> None:
                """The counts so far, and the batch still running if any, to whoever
                watches; it changes nothing here."""
                if progress is not None:
                    with suppress(Exception):
                        counts = {name: report[name] for name in ("files", *_COUNTS)}
                        counts["skipped"] = len(cannot_check)
                        if running is not None:
                            counts["running"] = running
                        if finished is not None and startup_in_queue(finished):
                            counts["startup_in_queue"] = True
                        if retrying is not None:
                            counts["retrying"] = retrying
                        progress(counts)

            total = len(files) + len(cannot_check)
            partial = _partial_base_note(project) if keys else None
            reused = sum(row["status"] == "ok" for row in cached.values())
            notes = [
                *([disabled] if disabled else []),
                *([_outdated_note(outdated)] if outdated else []),
                *([_older_sdk_note(older_sdk)] if older_sdk else []),
                *([partial] if partial else []),
                *([_CACHED_NOTE] if reused else []),
            ]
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
                **({} if selected is None else {"outside_build": len(outside)}),
                "base_sha256": (_base(state) or {}).get("sha256"),
                "cached": reused,
                **({"cache_outdated": outdated} if outdated else {}),
                **({"cache_older_sdk": older_sdk} if older_sdk else {}),
                **({"note": " ".join(notes)} if notes else {}),
                "operations": [],
                "results": [*cached.values(), *skipped],
            }
            for name, statuses in BATCH_COUNTERS.items():
                report[name] += sum(row["status"] in statuses for row in cached.values())

            def waited(operation: Mapping[str, Any]) -> dict[str, Any] | None:
                """The batch ``operation`` once it ends; None if LeanWarp no longer has
                it. One that outlives its wait, or can no longer be read, comes back as
                last read, and ``stopped`` says so and what to run. Every few minutes
                meanwhile, whoever watches is told how long it has run as read."""
                operation_id = str(operation["operation_id"])
                started = time.monotonic()
                deadline = started + block_seconds(timeout_seconds)
                # Never the state it was submitted in: what a read says, or unknown.
                latest = {**operation, "state": "unknown"}
                while (remaining := deadline - time.monotonic()) > 0:
                    try:
                        # Polled by its id, not through the journal: another command may
                        # disconnect meanwhile, and the checks below bind it to the pin.
                        finished = self.cloud.wait(
                            operation_id, timeout=min(_RUNNING_NOTE_SECONDS, remaining)
                        )
                    except LeanWarpCloudError as error:
                        if error.status == 404 and error.code == "not_found":
                            return None
                        # The batch may still run: named, for `wait` to collect, and the
                        # report kept, as the last read before the refusal saw it.
                        latest = error.operation or latest
                        seconds = round(time.monotonic() - started)
                        seen = latest.get("state")
                        report["stopped"] = (
                            f"could not read batch {operation_id} after {seconds:,} s of "
                            f"waiting: {error}"
                            + (
                                f"; last read, it was {seen}"
                                f"{progress_words(execution_progress(latest))}"
                                if seen != "unknown"
                                else ""
                            )
                            + ". It may still finish: `leanwarp wait` collects it; then "
                            f"run {rerun} again"
                        )
                        return {**latest, "waited_seconds": seconds}
                    except OperationTimeout as error:
                        latest = error.operation or latest
                        if time.monotonic() < deadline:
                            told(
                                {
                                    "operation_id": operation_id,
                                    "state": latest.get("state"),
                                    "waited_seconds": round(time.monotonic() - started),
                                    **execution_progress(latest),
                                }
                            )
                        continue
                    self._note_finished(finished, folder)
                    return finished
                seconds = round(time.monotonic() - started)
                seen = latest.get("state")
                report["stopped"] = (
                    f"batch {operation_id} "
                    + (f"was still {seen}" if seen != "unknown" else "could not be read")
                    + f" after {seconds:,} s of waiting"
                    + f"{progress_words(execution_progress(latest))}. "
                    "It may still finish: `leanwarp wait` collects it; then run "
                    f"{rerun} again"
                )
                return {**latest, "waited_seconds": seconds}

            # Set once an interruption ended the run: its report is then raised with it.
            interrupted = False

            def run(files: list[str], previous: Mapping[str, Any] | None = None) -> dict[str, Any]:
                """One ``check_files`` operation of ``files``, waited for; one that
                outlived its wait comes back unfinished."""
                nonlocal interrupted
                if previous is not None:
                    told(retrying={"files": files.copy(), "reason": _retry_reason(previous)})
                try:
                    operation = self.submit_and_wait(
                        "check_files",
                        {
                            "files": files,
                            "strict": strict,
                            **recheck_field(recheck_libraries),
                            **({} if file_timeout is None else {"timeout": file_timeout}),
                        },
                        wait_seconds=0,
                        _to_end=True,
                        timeout_seconds=timeout_seconds,
                        _pinned=pinned,
                        _folder=folder,
                    )
                except KeyboardInterrupt:
                    interrupted = True
                    raise _Interrupted(_INTERRUPTED_SENDING) from None
                if OperationOutcome(operation).terminal:
                    return operation
                started = time.monotonic()
                try:
                    finished = waited(operation)
                except KeyboardInterrupt:
                    # It still runs, and is paid for: the report ends on it, named.
                    interrupted = True
                    report["stopped"] = _interrupted_waiting(operation["operation_id"])
                    seconds = round(time.monotonic() - started)
                    return {**operation, "state": "unknown", "waited_seconds": seconds}
                if finished is None:
                    raise SessionError(_OPERATION_EXPIRED)
                timing = operation.get("timing")
                if isinstance(timing, dict):
                    _note_stop_wait(finished, timing.get("stop_wait_ms"))
                return finished

            def superseded(error: Exception, waiting: list[int]) -> str | None:
                """Why the batches stop if ``error`` says the project changed since the
                report began, with what it leaves: ``waiting`` are the rows not yet
                checked again alone."""
                if isinstance(error, _Superseded) and error.args:
                    return str(error.args[0])
                if not (
                    isinstance(error, _Superseded)
                    or (isinstance(error, LeanWarpCloudError) and error.code == "revision_conflict")
                ):
                    return None
                left = []
                # Not those no run can check (`cannot_check`).
                if unchecked := report["not_checked"] - len(cannot_check):
                    left.append(f"{unchecked} file(s) were not checked")
                if waiting:
                    names = named([report["results"][index]["file"] for index in waiting])
                    left.append(
                        f"{names} still {'waits' if len(waiting) == 1 else 'wait'} to be "
                        "checked again alone"
                    )
                return (
                    "a project file changed since this check began, so it checked no more "
                    f"batches{': ' if left else ''}{', and '.join(left)}. Run `leanwarp check "
                    "--all` again without editing this folder meanwhile"
                )

            def retry_alone(entry: Mapping[str, Any], shared: bool) -> bool:
                """Check again alone, once, after the batches, a file that
                ran out of its own time beside the batch's other files, which may only
                have been slowed by them (a `timeout` only if it times out there too),
                and any whose own failure says running it again can succeed, such as a
                worker's memory limit. A file a batch's time limit cut off or never
                reached (`time_limit`) went again in the batches: the batch's failure,
                not the file's."""
                return (entry["status"] == "timeout" and shared) or (
                    entry["status"] != "not_checked" and retryable_failure(entry.get("failure"))
                )

            def stopped(error: Exception) -> bool:
                """Whether ``error`` ends the batches rather than the report: nothing of
                the batch was checked, and ``stopped`` says why where it can."""
                # A file changed since: no batch is paid for that this report would not
                # count. Or another checkout synced the workspace since: the rest would
                # check other files than these.
                if (why := superseded(error, again)) is not None:
                    report["stopped"] = why
                    return True
                if isinstance(error, LeanWarpCloudError):
                    # Its operation holds the workspace.
                    if error.code == "workspace_busy":
                        report["stopped"] = str(error)
                    return error.code == "workspace_busy"
                # Another command holds the project, its operation is still running, or
                # another checkout took its path: nothing of this batch was sent. Or an
                # interruption came while it was sent.
                if isinstance(error, _Unentered | _Interrupted) or (
                    isinstance(error, SessionError)
                    and error.code in ("project_busy", "operation_running")
                ):
                    report["stopped"] = str(error)
                    return True
                return False

            def counted(operation: dict[str, Any], files: list[str]) -> list[Any] | None:
                """The operation's entries, if they count for this report; recorded."""
                operation = _operation_warnings_as_errors(operation, warned, draft=not strict)
                outcome = OperationOutcome(operation)
                timing = operation.get("timing")
                report["operations"].append(
                    {**summary(reported(operation)), **({"timing": timing} if timing else {})}
                )
                result = outcome.result or {}
                entries = result.get("results")
                counts = [result.get(name) for name in _COUNTS]
                valid = [count for count in counts if type(count) is int and count >= 0]
                completed = outcome.operation.get("state") == "completed"
                if not (
                    # A batch the money ran out on, or one cancelled, keeps the rows
                    # it finished, the rest `not_checked`, as a completed one has them all.
                    (completed or financially_stopped(operation) or _cancelled(operation))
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
                        and not (entry["status"] == "ok" and "unchecked_packages" in entry)
                        for entry in entries
                    )
                    and sorted(entry["file"] for entry in entries) == sorted(files)
                    and all(
                        result[name] == sum(entry.get("status") in statuses for entry in entries)
                        for name, statuses in BATCH_COUNTERS.items()
                    )
                    and result.get("status") == batch_status(result, entries=len(files))
                ):
                    return None
                # Only a batch whose worker named the identity the keys were made
                # with: one that ran on another build vouches for nothing here.
                if completed and keys and outcome.operation.get("check_identity") == identity:
                    record.record_passes(keys, entries, operation["operation_id"], identity)
                return entries

            # Indices remain stable until finish() sorts the rows.
            again: list[int] = []
            # How many of them had their second look before a limit stopped the run.
            looked = 0
            # Whether the spending cap or the credit stopped the batches.
            unpaid = False
            # The batch whose cancellation stopped them, if one was cancelled.
            cancelled: str | None = None
            # The batches to send, in order, each with whether it holds files a batch's
            # time limit cut off: the project's, then those files again.
            queue: deque[tuple[list[str], bool]] = deque(
                (group[start : start + MAX_BATCH_FILES], False)
                for group in lakefile.groups(pending)
                for start in range(0, len(group), MAX_BATCH_FILES)
            )
            # The rows of files cut off and sent again, until a batch decides them.
            cut_rows: dict[str, dict[str, Any]] = {}

            def still_running(operation: Mapping[str, Any]) -> dict[str, Any]:
                """The report of a run that ends on a batch still running: named, for
                `wait` to collect, as last read."""
                report["running"] = operation["operation_id"]
                report["operations"].append(
                    {
                        **summary(reported(dict(operation))),
                        "waited_seconds": operation.get("waited_seconds"),
                    }
                )
                finish()
                if interrupted:
                    raise CheckAllInterrupted(report)
                return report

            def unsent(
                files: list[str], why: str = _UNSENT, retryable: bool = True, running: bool = False
            ) -> None:
                """``files`` were not checked: a cut-off one keeps its row, unless its batch
                is ``running``, and any other gets a `not_reported` row saying ``why``."""
                report["not_checked"] += len(files)
                for path in files:
                    row = _not_reported_row(path, why, retryable)
                    if path in cut_rows:
                        cut = cut_rows.pop(path)
                        # Its earlier cut-off says nothing of the batch it is still in.
                        row = _after_retry(cut, row) if running else cut
                    report["results"].append(row)

            def unsent_queue(retryable: bool = True) -> None:
                while queue:
                    unsent(queue.popleft()[0], retryable=retryable)

            while queue:
                chunk, repeated = queue.popleft()
                try:
                    operation = run(chunk, cut_rows[chunk[0]] if repeated else None)
                except (
                    _Superseded,
                    LeanWarpCloudError,
                    SessionError,
                    _Unentered,
                    _Interrupted,
                ) as error:
                    unsent(chunk)
                    unsent_queue()
                    if not stopped(error):
                        raise
                    break
                if not OperationOutcome(operation).terminal:
                    # Sent again, it would run twice.
                    unsent(chunk, _running(operation), retryable=False, running=True)
                    unsent_queue()
                    return still_running(operation)
                entries = counted(operation, chunk)
                if entries is None and _deadline_stopped(operation):
                    # LeanWarp's own deadline stopped it before any file finished, so
                    # it kept no rows: its time limit cut every file off.
                    entries = [_cut_off_row(path) for path in chunk]
                if entries is None:
                    # A failed or cancelled operation, or one whose counts do not
                    # cover its files, checked nothing it can vouch for.
                    unsent(
                        chunk,
                        f"Its batch {operation['operation_id']} "
                        f"({operation.get('state', 'unknown')}) gave no result this run can "
                        "count for it; its entry in `operations` says how it ended.",
                        operation.get("retryable") is True,
                    )
                else:
                    # The files its time limit cut off go again, in batches of their
                    # own, unless the spending cap or the credit stopped it, or it was
                    # cancelled.
                    cut = (
                        set()
                        if financially_stopped(operation) or _cancelled(operation)
                        else {entry["file"] for entry in entries if cut_off(entry)}
                    )
                    decided = any(entry["status"] in _DECIDED for entry in entries)
                    again_batches = requeued(
                        chunk, [path for path in chunk if path in cut], decided, repeated
                    )
                    queue.extend((batch, True) for batch in again_batches)
                    going = {path for batch in again_batches for path in batch}
                    for entry in entries:
                        path = entry["file"]
                        if previous := cut_rows.pop(path, None):
                            entry = _after_retry(previous, entry)
                        if path in going:
                            cut_rows[path] = {**entry, "operation_id": operation["operation_id"]}
                            continue
                        if retry_alone(entry, len(chunk) > 1):
                            again.append(len(report["results"]))
                            entry = {**entry, "operation_id": operation["operation_id"]}
                        report["results"].append(entry)
                        for name, statuses in BATCH_COUNTERS.items():
                            report[name] += entry["status"] in statuses
                told(finished=operation)
                if financially_stopped(operation):
                    # The spending cap or the credit that stopped it would refuse the
                    # rest too, and their second looks.
                    unpaid = _money_stopped(report, operation)
                    report["money_stop"] = self.priced(
                        report["money_stop"], operation.get("workspace_id")
                    )
                    # Never sent again as they are: only once `money_stop`'s limit allows.
                    unsent_queue(retryable=False)
                    break
                if _cancelled(operation):
                    # Whoever cancelled it meant to stop paying for this run: nothing
                    # more is sent, nor any second look.
                    cancelled = operation["operation_id"]
                    unsent_queue(retryable=False)
                    break
            else:
                for done, index in enumerate(again):
                    looked = done
                    before = report["results"][index]
                    try:
                        operation = run([before["file"]], before)
                    except (_Superseded, _Interrupted, LeanWarpError) as error:
                        # The batches' rows stand: only this second look failed.
                        if isinstance(error, _Interrupted):
                            report["stopped"] = str(error)
                        elif (why := superseded(error, again[done:])) is not None:
                            report["stopped"] = why
                        break
                    if not OperationOutcome(operation).terminal:
                        # Its row is the one still running, which `wait` collects.
                        running = _not_reported_row(before["file"], _running(operation), False)
                        report["results"][index] = _after_retry(before, running)
                        for name, statuses in BATCH_COUNTERS.items():
                            report[name] += (name == "not_checked") - (before["status"] in statuses)
                        return still_running(operation)
                    entries = counted(operation, [before["file"]])
                    if financially_stopped(operation):
                        unpaid = _money_stopped(report, operation)
                        report["money_stop"] = self.priced(
                            report["money_stop"], operation.get("workspace_id")
                        )
                    # A timeout stands unless the file had a verdict alone; any other row
                    # is the second try's, which says whether to try once more.
                    if entries is not None and (
                        before["status"] != "timeout" or entries[0]["status"] not in _NO_VERDICT
                    ):
                        (after,) = entries
                        report["results"][index] = _after_retry(
                            before, {**after, "rechecked": True}
                        )
                        for name, statuses in BATCH_COUNTERS.items():
                            report[name] += (after["status"] in statuses) - (
                                before["status"] in statuses
                            )
                    told(finished=operation)
                    if _cancelled(operation):
                        cancelled = operation["operation_id"]
                    if "stopped" in report or cancelled:
                        break
            # The second looks a limit left undone, counted before finish() sorts the rows.
            second = sum("rechecked" not in report["results"][index] for index in again[looked:])
            finish()
            status = batch_status(report, entries=total)
            judgement = judge_batch(
                {"status": status, **{name: report[name] for name in _COUNTS}}, entries=total
            )
            report.update(status=status, success=judgement.success, decided=judgement.decided)
            if unpaid or cancelled:
                # Left: the files no batch reached, and those whose second look alone the
                # stop left undone; not those no run can check (`cannot_check`).
                left = report["not_checked"] - len(cannot_check) + second
                report["stopped"] = (
                    report["stopped"].rstrip(".")
                    if unpaid
                    else f"batch {cancelled} was cancelled, so this run sent no more"
                ) + (
                    f". Finished: {total - len(cannot_check) - left} file(s), each with its "
                    f"row in `results`. Left: {left}"
                    + (f", {second} of them to check again alone" if second else "")
                    + (
                        f"; run {rerun} again once the limit or the credit that "
                        "stopped it allows (`money_stop` says which, and who changes it)"
                        if unpaid
                        else f"; run {rerun} again to check them"
                    )
                    + (
                        f". `cannot_check` lists {len(cannot_check)} more that no run checks"
                        if cannot_check
                        else ""
                    )
                )
            if interrupted:
                raise CheckAllInterrupted(report)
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

            def described(path: str) -> str:
                """``path``, saying so when this folder has no such file either, with
                the held file whose path is closest, if one is close."""
                if (self.root / path).exists():
                    return path
                close = difflib.get_close_matches(path, sorted(held), n=1, cutoff=0.9)
                guess = f"; did you mean {close[0]}?" if close else ""
                return f"{path} (not in this folder either{guess})"

            raise ProjectError(
                f"not a file of this project: {', '.join(map(described, missing))}. Name "
                "each by its path from the project's folder; a file .gitignore or "
                ".leanwarpignore leaves out is not uploaded"
            )

    def _project_build(self, state: Mapping[str, Any], *, optional: bool) -> Mapping[str, Any]:
        """The build report for this base, or an empty mapping when unknown."""
        base = _base(state)
        if base is None:
            return {}
        try:
            environment = self.cloud.environment(str(state["environment"][0]))
        except (LeanWarpCloudError, LeanWarpTransportError) as error:
            # With every file selected, this read is only a cache optimisation.
            # A workspace-only key also checks every file, without cache hits.
            if optional or (
                isinstance(error, LeanWarpCloudError)
                and error.status == 403
                and error.code == "leanwarp_key_scope_denied"
            ):
                return {}
            raise
        project, named = environment.get("project"), environment.get("base")
        if not isinstance(named, Mapping) or named.get("sha256") != base["sha256"]:
            return {}
        self._learn_roots(str(state["environment"][0]), environment)
        return project if isinstance(project, Mapping) else {}

    def _built_files(
        self, state: Mapping[str, Any], project: Mapping[str, Any], field: str = "module_files"
    ) -> frozenset[str] | None:
        """The base's module files, built or tried, or None if its build did not name
        them; or with ``field`` ``built_files``, those built and kept."""
        encoded = project.get(field)
        if not isinstance(encoded, str):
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
        self,
        state: dict[str, Any],
        inputs: ProjectInputs,
        identity: str,
        files: Collection[str],
        snapshot: Mapping[str, Any],
        project: Mapping[str, Any],
        built: frozenset[str] | None,
        record: CheckCache,
    ) -> dict[str, str]:
        """Each of ``files`` the check cache can key at the journal's revision: read
        from the service's whole file list there, not this folder's, which leaves out
        files only the workspace holds. The header facts read meanwhile are saved in
        ``record``'s folder for the next run."""
        reads = {} if _base(state) is None else build_reads(project, snapshot.get("source_reads"))
        if reads is None:
            return {}
        # module_files also names attempts that failed. Only a complete
        # build can vouch for every module in that selection; otherwise only those it
        # names as built and kept, if it does.
        if project.get("built") != project.get("modules"):
            built = self._built_files(state, project, "built_files")
        try:
            workspace = self._workspace(state)
            if snapshot:
                revision, listed = self._parse_manifest(state, workspace, snapshot)
            else:
                revision, listed = self._manifest(state, workspace)
            base = self._listing(state).digests if _base(state) is not None else {}
            if not reads.keys() <= base.keys():
                return {}
            tree = dict(base)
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
            "environment_inputs": inputs.digest,
        }
        lakefile = inputs.lean_options
        captured: dict[str, bytes] = self._command.capture
        # Each file as this command's read of the folder found it, which says where a
        # header fact saved for a digest stands for reading the file.
        scans: dict[Any, Sources] = getattr(self._command, "scans", None) or {}
        local = {
            path: file[0] for sources in scans.values() for path, file in sources.files.items()
        }
        facts = record.facts()
        keys = file_keys(
            identity,
            options,
            files,
            tree,
            lambda path: captured[path] if path in captured else read_file(self.root, path),
            lean_options=lambda path: lakefile.of(path).applied,
            reads=None if inputs.plain and _base(state) is None else reads,
            base=base,
            built=built,
            facts=facts,
            local=local,
        )
        record.keep_facts(facts, tree.values())
        return keys

    def _source_roots(self, state: Mapping[str, Any]) -> tuple[str, ...]:
        """Where the base's libraries name modules from beside the project's folder
        (Lake's `srcDir`), as a read of its workspace or environment names them
        (`_learn_roots`), or else the workspace's read, which every key may make: read
        once for each environment."""
        workspace = state.get("workspace_id")
        if _base(state) is None or not isinstance(workspace, str):
            return ()
        environment = str(state["environment"][0])
        if self._roots is None or self._roots[0] != environment:
            try:
                self._learn_roots(environment, self.cloud.workspace(workspace))
            except (LeanWarpCloudError, LeanWarpTransportError):
                return ()
        return self._roots[1] if self._roots and self._roots[0] == environment else ()

    def _learn_roots(self, environment: str, view: Mapping[str, Any]) -> None:
        """Keep the source directories a read of ``environment`` names, if it does: an
        older API names none, which says nothing of them."""
        named = view.get("source_dirs")
        if view.get("environment_id") == environment and isinstance(named, list | tuple):
            self._roots = (environment, tuple(item for item in named if isinstance(item, str)))

    def _check_snapshot(
        self, state: Mapping[str, Any], workspace: str
    ) -> tuple[str | None, Mapping[str, Any]]:
        """The check identity and, on a new API over a base, its build and
        file changes at the same revision. Otherwise read those separately."""
        base = _base(state)
        try:
            view = (
                self.cloud.workspace(workspace)
                if base is None
                else self.cloud.workspace(workspace, check_inputs=True)
            )
        except (LeanWarpCloudError, LeanWarpTransportError):
            return None, {}
        if base is not None:
            self._learn_roots(str(state["environment"][0]), view)
        identity = view.get("check_identity")
        if not isinstance(identity, str) or not identity:
            return None, {}
        inputs = view.get("check_inputs")
        if base is None or inputs is None:
            return identity, {}
        if (
            not isinstance(inputs, Mapping)
            or not isinstance(inputs.get("project"), Mapping)
            or view.get("workspace_id") != workspace
            or view.get("environment_id") != state["environment"][0]
            or inputs.get("base_sha256") != base["sha256"]
        ):
            return None, {}
        return identity, {**inputs, "workspace_id": workspace, "revision": view.get("revision")}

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


def _read_mark(path: Path) -> Any:
    """The JSON a small file in .leanwarp holds, never through a link; None if there is
    none to read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(_MAX_CACHE_BYTES + 1) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _held_by_build(fd: int) -> bool:
    """Whether the lock file open as ``fd`` says a connect holds the lock."""
    try:
        return os.pread(fd, len(_BUILDING_MARK) + 1, 0) == _BUILDING_MARK
    except OSError:
        return False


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


def _read_cache(path: Path, name: str) -> Any:
    """A value `ProjectSession._cache` saved, or None. The cache only saves requests: a
    missing, foreign or damaged one is ignored, and older SDKs never read it."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(_MAX_CACHE_BYTES + 1) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
    try:
        cache = json.loads(raw) if len(raw) <= _MAX_CACHE_BYTES else None
    except ValueError:
        return None
    return cache.get(name) if isinstance(cache, dict) else None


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
        change_limits=ChangeLimits.served(_read_cache(directory / "cache.json", "change_limits")),
    )
    if base is not None and listing is None and state.get("workspace_id"):
        # Without the base's listing, every file looks like a change.
        plan = replace(plan, notes=(*plan.notes, _LISTING_UNKNOWN))
    if notices := pinned_notices(Path(root), state):
        plan = replace(plan, notices=tuple(notices))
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
        return {"compatible": False, "message": str(error)}
    return _project_report(Path(root), inputs, versions)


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
    if not inputs.plain:
        report["build_example"] = build_example(upload.project_files, upload.project_bytes)
    if not supported:
        report["message"] = (
            f"{toolchain} has no ready Mathlib; connect with --no-mathlib for core Lean "
            "alone, or pin a Lean version with Mathlib (see `leanwarp versions`)"
            if toolchain in listed_toolchains(versions)
            else f"LeanWarp does not serve {toolchain}; `leanwarp versions` lists the Lean "
            "versions it serves" + (f". {hint}" if (hint := missing_v_note(toolchain)) else "")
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


def left_out_note(environment: object) -> str | None:
    """How many of the project's modules an environment's base left out, and why; None
    when it holds them all or does not say. The reader count spans the entire build."""
    project = environment.get("project") if isinstance(environment, Mapping) else None
    if not isinstance(project, Mapping):
        return None
    # An older runtime does not count `excluded`.
    modules, built, excluded, readers = (
        project.get(key, 0) for key in ("modules", "built", "excluded", "readers")
    )
    names = project.get("failed")
    if not all(type(count) is int for count in (modules, built, excluded, readers)):
        return None
    if not isinstance(names, list) or modules <= built:
        return None
    # LeanWarp names at most the first 20 that failed.
    failed = modules - built - excluded
    reasons = []
    if excluded:
        reasons.append(
            f"{excluded} compiled with dependencies the base could not track. "
            "Each workspace rebuilds them as needed."
        )
        if readers:
            reasons.append(
                f"Across the whole build, {readers} read other project files. "
                "This count includes readers the base kept."
            )
    if failed > 0:
        shown = [str(name) for name in names[:10]]
        more = f" and {failed - len(shown)} more" if failed > len(shown) else ""
        listed = f" ({', '.join(shown)}{more})" if shown else ""
        reasons.append(
            f"{failed} failed to build{listed}: run `leanwarp check-files` on them to see "
            "the errors"
        )
    return f"the base holds {built} of the project's {modules} modules. {' '.join(reasons)}"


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
        report["project"] = {
            key: value
            for key, value in project.items()
            if key not in ("module_files", "built_files")
        }
    return report


# A batch's counts, which partition its files.
_COUNTS = tuple(BATCH_COUNTERS)
_NO_VERDICT = BATCH_COUNTERS["not_checked"] | BATCH_COUNTERS["infrastructure_failures"]
# A batch decided the files it gave a verdict, passing or not: a file's own timeout
# is no verdict.
_DECIDED = (
    BATCH_COUNTERS["passed"] | BATCH_COUNTERS["failed"] | BATCH_COUNTERS["unchecked_packages"]
)


def _retry_reason(entry: Mapping[str, Any]) -> str:
    failure = entry.get("failure")
    kind = failure.get("kind") if isinstance(failure, Mapping) else None
    return kind if isinstance(kind, str) else str(entry["status"])


def _after_retry(before: Mapping[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Keep the cause of each retry on the report alone, never the cached pass."""
    attempt = {
        "operation_id": before["operation_id"],
        "status": before["status"],
        "reason": _retry_reason(before),
    }
    return {**after, "previous_attempts": [*before.get("previous_attempts", ()), attempt]}


def _treats_warnings_as_errors(root: Path, options: ProjectLeanOptions, path: object) -> bool:
    """Whether a check of the file at ``path``, built with ``options``, fails for a
    warning, as `lake build` fails it: they set `warningAsError`, and its own source
    does not name it, so cannot change it. One that cannot be read here is not judged so."""
    if not options.warning_as_error or not isinstance(path, str):
        return False
    source = read_file(root, path)
    # Only code names it: a comment or a string that mentions it sets nothing.
    return source is not None and not names_in_code(
        _WARNING_AS_ERROR, source.decode("utf-8", "replace"), doubt=False
    )


_WARNING_AS_ERROR = re.compile(r"warningAsError")


def _operation_warnings_as_errors(
    operation: dict[str, Any], files: Collection[str], *, draft: object
) -> dict[str, Any]:
    """``operation`` with its result judged by `warnings_as_errors` for ``files``."""
    result = OperationOutcome(operation).result
    if result is None:
        return operation
    judged = warnings_as_errors(operation.get("kind"), result, files, draft=draft is True)
    if judged is result:
        return operation
    return {**operation, "result": {**operation["result"], "result": judged}}


def _checked_without(
    options: ProjectLeanOptions, judged: bool, sent: Collection[str] | None = None
) -> list[str]:
    """The lakefile's options a file built with ``options`` is checked without, when
    ``sent`` go to Lean (by default those it applies): not `warningAsError` where its
    result is ``judged`` by it."""
    sent = options.applied.keys() if sent is None else sent
    return sorted(
        {*options.applied, *options.ignored}.difference(sent, ["warningAsError"] if judged else [])
    )


def _with_ignored(row: dict[str, Any], names: Sequence[str] | None) -> dict[str, Any]:
    """A checked file's ``row``, naming the lakefile's Lean options it was checked without."""
    row = {key: value for key, value in row.items() if key != "lean_options_ignored"}
    if not names or row.get("status") == "not_checked":
        return row
    return {**row, "lean_options_ignored": list(names)}


def _option_groups(
    lakefile: ProjectLeanOptions, files: object, payload: Mapping[str, Any]
) -> list[list[str]]:
    """The ``files`` of a submission by the Lean options each is checked with: none for
    inline proofs, a malformed list or a ``payload`` that names its own options."""
    if not isinstance(files, list | tuple) or "lean_options" in payload:
        return []
    if not all(isinstance(path, str) for path in files):
        return []
    return lakefile.groups(files)


def _cut_off_row(path: str) -> dict[str, Any]:
    """The row of a file a batch's time limit cut off before it finished, as the
    runtime writes it, for a batch LeanWarp stopped before it kept any row: a new one
    each time, the caller's own."""
    return {
        "file": path,
        "status": "not_checked",
        "failure": {
            "kind": "time_limit",
            "retryable": True,
            "message": "The operation's time limit came before this check finished, so "
            "nothing was decided.",
        },
        "diagnostics": [],
    }


# Why a file of `check --all` has no verdict when the run stopped before sending it.
_UNSENT = "This run stopped before it sent this file; `stopped` says why."


def _running(operation: Mapping[str, Any]) -> str:
    """Why a file of `check --all` has no verdict while its batch, ``operation``, runs."""
    return (
        f"Its batch {operation['operation_id']} was still running when this run stopped "
        "waiting for it; `leanwarp wait` collects it."
    )


def _not_reported_row(path: str, why: str, retryable: bool) -> dict[str, Any]:
    """The row of a file of `check --all` that no batch reported on: one never sent, or
    whose batch did not end with results the run can count."""
    return {
        "file": path,
        "status": "not_checked",
        "failure": {"kind": "not_reported", "retryable": retryable, "message": why},
        "diagnostics": [],
    }


def _cancelled(operation: Mapping[str, Any]) -> bool:
    """Whether someone cancelled ``operation``: not LeanWarp, a limit or the credit."""
    return operation.get("state") == "cancelled"


# What `check --all` says when it is interrupted while a batch is sent, or waited for.
_INTERRUPTED_SENDING = (
    "interrupted while it sent a batch, which may have started and is then paid for until "
    "it ends: `leanwarp recover` settles it (if LeanWarp never got the batch, this sends "
    "it), then `leanwarp cancel` stops it"
)


def _interrupted_waiting(operation_id: str) -> str:
    return (
        f"interrupted while it waited for batch {operation_id}, which still runs and is paid "
        "for until it ends: `leanwarp cancel` stops it, or `leanwarp wait` collects it"
    )


def _deadline_stopped(operation: Mapping[str, Any]) -> bool:
    """Whether LeanWarp's own deadline ended ``operation`` before it kept any row."""
    return operation.get("state") == "failed" and operation.get("error_code") == "operation_timeout"


def _money_stopped(report: dict[str, Any], operation: Mapping[str, Any]) -> bool:
    """Say in ``report`` why the batches stopped, in the service's words where it gave
    them, and which limit stopped them, who changes it and what to do next."""
    message = operation.get("error_message")
    code = operation["error_code"]
    report["stopped"] = f"{code}: {message}" if isinstance(message, str) and message else code
    report["money_stop"] = money_stop(code, operation.get("error_scope"))
    return True


# How long a money stop's report waits for the budget it adds (`ProjectSession.priced`),
# a connect or a CLI note for each of its notes (`ProjectSession._quiet_budget` and
# `ProjectSession.capacity_note`).
_QUICK_READ_SECONDS = 2.0


# What `lean_options_ignored` names when the lakefile's options could not be read.
_UNREAD = "leanOptions"


# What a cached pass is worth, said in every report that holds one.
_CACHED_NOTE = (
    "Files marked cached were not checked again: .leanwarp/check-cache.json, a local "
    "speed-up that anyone who can write this folder can change, reports their pass. To "
    "gate CI on the whole project, run `leanwarp check --all --no-cache`; to certify a "
    "proof of a fixed statement, run `leanwarp verify` (with --block in CI)."
)


def _outdated_note(files: int) -> str:
    """Why ``files`` that passed before were checked again, said in a report that has any."""
    return (
        f"{files} file(s) had passes recorded only under another check identity (LeanWarp's "
        "build and checking rules, which a LeanWarp release or a new environment changes), "
        "so they are checked again; new passes are recorded."
    )


def _older_sdk_note(files: int) -> str:
    """Why ``files`` whose only passes an SDK before 0.2.20 recorded were checked again."""
    return (
        f"{files} file(s) had passes recorded only by an SDK before 0.2.20, which did not "
        "note the check identity, so whether the file or LeanWarp changed cannot be told; "
        "they are checked again, and new passes note it."
    )


def _partial_base_note(project: Mapping[str, Any]) -> str | None:
    """Why a recorded pass holds only for the exact project tree it passed in, when the
    base's build failed some modules (see `ProjectSession._file_keys`); None otherwise."""
    modules, built = project.get("modules"), project.get("built")
    if type(modules) is not int or type(built) is not int or built >= modules:
        return None
    # A build that names the modules built vouches for passes over those alone.
    which = (
        "of a file that is or imports one " if isinstance(project.get("built_files"), str) else ""
    )
    return (
        f"{modules - built} of the base's {modules} modules failed to build, so a recorded "
        f"pass {which}is reused only while no project file changes. A new base built once they "
        "compile keeps passes across edits; it is charged, so it is the user's choice "
        "(`stop`, `disconnect`, then `connect --new-base`)."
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
    strict check, `DRAFT_CHECK_SECONDS` for a draft `check`, else None, which leaves the
    service's default for its kind."""
    if timeout_seconds is not None or kind not in _CHECK_KINDS:
        return timeout_seconds
    if payload.get("strict", True) is True:
        return STRICT_CHECK_SECONDS
    return DRAFT_CHECK_SECONDS if kind == "check" else None


def block_seconds(timeout_seconds: int | None) -> float:
    """How long a blocking wait lasts: the execution timeout, plus time to start a worker.

    The service ends an operation at its execution timeout, so a wait this long
    sees it end unless the service itself is unreachable.
    """
    return (timeout_seconds or MAX_EXECUTION_SECONDS) + _BLOCK_GRACE_SECONDS


def _batches_timing(receipts: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Sum the batches' service times. A stop can delay the initial file sync
    or a batch submission. Those waits are separate from ``total_ms``."""
    parts = (
        "total_ms",
        "stop_wait_ms",
        "queued_ms",
        "worker_ms",
        "upload_ms",
        "run_ms",
        "local_imports_ms",
    )
    timings = [receipt.get("timing") or {} for receipt in receipts]
    return {
        part: sum(timing.get(part, 0) for timing in timings)
        for part in parts
        if any(part in timing for timing in timings)
    }


def _same_submission(
    pending: Mapping[str, Any], body: Mapping[str, Any], asked: int | None = None
) -> bool:
    """Whether a resent request submitted exactly the operation now being asked for;
    ``asked`` is the limit the caller gave, before this SDK named its default."""
    arguments = pending["arguments"]

    # As the JSON sent: a tuple is the list the journal saved, and `1` is not `true`.
    def sent(value: Any) -> str:
        return json.dumps(value, sort_keys=True, ensure_ascii=False)

    limited = sent(arguments.get("timeout_seconds")) == sent(body.get("timeout_seconds"))
    if "timeout_seconds" not in arguments and arguments.get("kind") in _SERVICE_CHECK_SECONDS:
        # 0.2.16 left a strict check's limit out, and 0.2.21 a draft `check`'s, so the
        # service gave it its kind's default; this SDK names its own. Running the same
        # command after upgrading, or asking for the limit the work ran with, is still
        # the saved request, which keeps that limit: paid once, not twice.
        limited = asked in (None, _SERVICE_CHECK_SECONDS[arguments["kind"]])
    return (
        pending["method"] in {"submit", "run"}
        and all(
            sent(arguments.get(field)) == sent(body.get(field))
            for field in ("kind", "payload", "resource_profile")
        )
        and limited
        # Leaving retention out asks for the standard one.
        and arguments.get("retention", "standard") == body.get("retention", "standard")
    )


def _absent(error: LeanWarpCloudError) -> bool:
    """Whether LeanWarp answered that what was asked for is not on this account. Asked of
    the connected workspace, whose account the lock confirmed, it is gone."""
    return error.status == 404 and error.code == "not_found"


def _disconnected_gone(workspace_id: str) -> dict[str, Any]:
    """What disconnect reports of a workspace LeanWarp no longer has."""
    return {"status": "disconnected", "workspace_id": workspace_id, "workspace_gone": True}


def _toolchain_hint(root: Path) -> str | None:
    """`missing_v_note` for the `lean-toolchain` in ``root``, if it can be read."""
    with suppress(OSError, UnicodeDecodeError):
        return missing_v_note((root / "lean-toolchain").read_text(encoding="utf-8").strip())
    return None


def _gone(workspace_id: str) -> SessionError:
    """What a command says of a connection whose workspace LeanWarp no longer has."""
    return SessionError(
        f"workspace {workspace_id}, which this project is connected to, no longer exists on "
        "your account (it was deleted); run `leanwarp disconnect` to forget it, then "
        "`leanwarp connect`",
        code="workspace_gone",
    )


def _worker_row(catalog: Mapping[str, Any], profile: object) -> Mapping[str, Any] | None:
    """The price list's one row for the worker ``profile`` names, or its default's."""
    name = profile or catalog.get("default_resource_profile")
    rows = catalog.get("resources")
    named = [
        row
        for row in (rows if isinstance(rows, list) else ())
        if isinstance(row, dict) and row.get("name") == name
    ]
    return named[0] if len(named) == 1 else None


def _check_hold(
    cloud: LeanWarpCloud, cap: int, profile: str | None, ceiling: str | None
) -> str | None:
    """Refuse a cap the worker's hold does not fit in: no operation could start under it.
    Of one that fits the hold but leaves less room for work than `_room` suggests, say
    so: the caller's note."""
    if ceiling and not profile:
        # The service picks the worker under a ceiling by its own resource rules; its
        # refusal names the hold then.
        return None
    try:
        catalog = cloud.resources()
    except LeanWarpError:
        # The service still enforces the cap; this only says so sooner.
        return None
    row = _worker_row(catalog, profile)
    if row is None or type(hold := row.get("hold_microusd")) is not int:
        return None
    room, room_for = _room(row, hold)
    restarts = (
        "each worker start needs its hold free under the limit, so a limit just above the "
        "hold also refuses restarts once the workspace has charged the difference"
    )
    if cap >= room:
        return None
    if cap >= hold:
        return (
            f"a spending limit of {usd(cap)} leaves little room beside the worker's hold of "
            f"{usd(hold)}: {restarts}. A limit with room for work is such as {usd(room)} (the "
            f"hold and {room_for})"
        )
    raise UsageError(
        f"a spending limit of {usd(cap)} is below the worker's hold of {usd(hold)}, so "
        f"nothing could run: {restarts}. Pass a limit with room for work, such as "
        f"{usd(room)} (the hold and {room_for}), or none"
    )


def _room(row: Mapping[str, Any], hold: int) -> tuple[int, str]:
    """A limit with room for work beside the hold, rounded up to the cent, and in words
    what it adds: an hour of the worker at its starting price, or a second hold where
    the price list gives none."""
    minute = starting_minute_microusd(row)
    work = 60 * minute if type(minute) is int and minute > 0 else hold
    room_for = "an hour of the worker at its starting price" if work != hold else "as much again"
    return -(-(hold + work) // 10_000) * 10_000, room_for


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


_BUSY_TIMEOUT = (
    "timed out waiting for the workspace. Your operation was not submitted. "
    "Let the running operation finish, then run this command again"
)


@dataclass
class _Hold:
    """One budget for a busy workspace and, if inline, waiting for our result."""

    seconds: float
    inline: bool = True
    started_at: float | None = None

    def start(self) -> None:
        if self.started_at is None:
            self.started_at = time.monotonic()

    def left(self) -> float:
        """What is left of the wait: all of it when this call sent no submission, as
        when it answered with a lost one's resend."""
        if self.started_at is None:
            return self.seconds
        return self.seconds - (time.monotonic() - self.started_at)


class _Superseded(Exception):
    """The project's workspace, base or files changed since a submission was pinned."""


class _Interrupted(Exception):
    """`check --all` was interrupted while it sent a batch; the message says what to do."""


class CheckAllInterrupted(KeyboardInterrupt):
    """An interruption that ended `ProjectSession.check_all`, with its ``report`` so far."""

    def __init__(self, report: dict[str, Any]) -> None:
        super().__init__("check_all was interrupted")
        self.report = report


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
            valid = set(pending) - {"lean_options_ignored", "warning_as_error", "analysis"} == {
                "method",
                "arguments",
                "idempotency_key",
                "hashes",
            }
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
                and isinstance(pending.get("analysis", ""), str)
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
                    "before reconnecting. Write to contact@isagoge.in if its outcome is unclear."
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
