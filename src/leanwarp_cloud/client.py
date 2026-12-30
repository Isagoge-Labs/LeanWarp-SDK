"""Synchronous agent client with bounded retries and durable operation handles."""

from __future__ import annotations

import contextvars
import email.utils
import functools
import hashlib
import hmac
import itertools
import json
import logging
import math
import os
import random
import re
import stat
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent import futures
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, get_args
from urllib.parse import quote, urlencode, urlparse
from uuid import uuid4

import httpx

from ._version import __version__
from .amounts import validate_spending_cap
from .endpoints import LOOPBACK_HOSTS, api_origin, public_origin
from .environment import (
    Commit,
    ProjectInputs,
    Stamp,
    answer_fingerprints,
    changed_answers,
    commit_holds,
    committed_bytes,
    lake_root,
    project_answers,
    project_inputs,
)
from .errors import (
    UNREAD_CODES,
    ConnectTimeout,
    EnvironmentBuildError,
    LeanWarpCloudError,
    LeanWarpTransportError,
    OperationTimeout,
    ProjectError,
    UsageError,
    reworded,
)
from .project import LAKEFILES, listed_toolchains, newest_toolchain
from .sources import (
    BASE_NAME,
    DEFAULT_BASE,
    LEANWARP_UPDATE,
    inside_project,
    new_base_choices,
    project_base,
    rebuild_after_update,
    too_large,
)
from .transport import DeadlineTransport
from .updates import record as record_releases

# Local wait budget for building a new environment and checking it before attach.
DEFAULT_CONNECT_TIMEOUT_SECONDS = 4 * 60 * 60
# The Lean files of the past base build `build_example` cites.
_EXAMPLE_FILES = 209


def build_example(files: int, size: int) -> str:
    """What a base build of a project of ``files`` Lean files and ``size`` bytes is
    charged for, how that grows, what a connect that builds one waits for, and how long
    a past one took from start to ready: never an estimate."""
    counted = f"{files:,} Lean file{'' if files == 1 else 's'} ({size / 1e6:.1f} MB)"
    larger = " This project is larger." if files > _EXAMPLE_FILES else ""
    return (
        f"This project has {counted}. A base build is charged for its worker's time, which "
        "grows with the number and size of the modules it builds. A connect that builds one "
        "also waits for a worker, fetches the project's dependencies and saves the base: in "
        f"December 2026, one of {_EXAMPLE_FILES} files took 9 minutes from start to ready, "
        f"5 to 6 of them compiling (a past example, not an estimate).{larger} Reusing a "
        "ready base has no build charge, and --no-build (build=false in MCP) requires reuse."
    )


_LOG = logging.getLogger("leanwarp")
# The check a ProjectSession installs for the requests its own command sends.
# The deadline of the connect this thread or task is running, if any: no resend or
# backoff of any request it makes starts after it.
_CONNECT_DEADLINE: ContextVar[float] = ContextVar("leanwarp_connect_deadline", default=math.inf)
# Whether a request may still start past that deadline: only until a connect's first
# submission has been made, so that an environment already ready is returned at once.
_BEFORE_FIRST: ContextVar[bool] = ContextVar("leanwarp_before_first", default=False)
_RESEND_CHECK: ContextVar[tuple[tuple[LeanWarpCloud, Callable[[], None]], ...]] = ContextVar(
    "leanwarp_resend_check", default=()
)
# Checks run before every attempt of every request, each by the client installing it.
_ATTEMPT_CHECKS: ContextVar[tuple[tuple[LeanWarpCloud, Callable[[], None]], ...]] = ContextVar(
    "leanwarp_attempt_checks", default=()
)
# In an upload, whether one of its requests has failed: nothing more is sent for it.
_UPLOAD_FAILED: ContextVar[threading.Event | None] = ContextVar(
    "leanwarp_upload_failed", default=None
)
# The most answers one request carries.
_ANSWER_BATCH = 64
# How often one connect starts its exchange over because the project's files
# changed under it, before it reports the project as unreadable.
_EXCHANGE_RESTARTS = 3
# A build that stays in one phase is reported again this often, so a waiting caller
# sees it is still going.
_PROGRESS_REPEAT_SECONDS = 60.0
# The most environments the service lists at once.
_ENVIRONMENT_PAGE = 100
# The most blobs one upload names.
_UPLOAD_BATCH = 4096
_UPLOAD_RECEIPT_BYTES = 512 * 1024 * 1024
# One request carries this many blobs and this many of their bytes, or one larger blob.
_UPLOAD_GROUP = 64
_UPLOAD_GROUP_BYTES = 256 * 1024
# The most upload requests in flight at once.
_UPLOAD_CONCURRENCY = 8
# Requests in flight carry no more small files than the line has shown it carries in
# this long: the service stops reading most bodies that take longer.
_UPLOAD_SECONDS = 15.0
# About what names each file in a request.
_UPLOAD_LINE_BYTES = 80
# The slowest line a request's own time allows for, up to the longest the service does.
_SLOWEST_BYTES_PER_SECOND = 8 * 1024
_LONGEST_BODY_SECONDS = 270.0
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
# Failures before a connection is made: the request never left the client.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
#: What a proxy's refusal of the tunnel says; never its address or credentials.
_PROXY_REFUSED = (
    "the proxy in HTTPS_PROXY or ALL_PROXY refused the connection or asked for credentials, "
    "so nothing reached LeanWarp; check the proxy's address and credentials, then run the "
    "command again"
)
#: Which SDK surface sends requests; the service reads it from the User-Agent.
Interface = Literal["python", "cli", "mcp"]
_INTERFACES = frozenset(get_args(Interface))
#: Which base a connect may use: only the one there is, the one there is or else a first
#: one built from the files as they are, or always a new one.
BaseAction = Literal["reuse", "first", "new"]
#: The longest the API holds a read of an operation that has not finished.
MAX_SERVER_WAIT_SECONDS = 20.0
#: The most operations one history page holds.
MAX_OPERATION_PAGE = 25
#: The most operations one ``wait_operations`` names.
MAX_WAITED_OPERATIONS = 100
#: Every operation kind the service accepts.
OperationKind = Literal[
    "check",
    "inspect",
    "try_tactics",
    "verify_target",
    "suggest",
    "holes",
    "extract_decls",
    "sorry2lemma",
    "have2lemma",
    "simplify_proofs",
    "repair_proofs",
    "check_files",
    "verify_batch",
    "proof_states",
    "analyze",
]
OPERATION_KINDS: frozenset[str] = frozenset(get_args(OperationKind))
#: How long a finished operation is kept before history may remove it to admit new
#: work: about an hour (a day for check_files and verify_batch), or about a minute
#: with ``"short"``, which only check, inspect and try_tactics accept.
Retention = Literal["standard", "short"]
RETENTIONS: frozenset[str] = frozenset(get_args(Retention))
#: The most files one check_files operation checks.
MAX_BATCH_FILES = 64
#: The most proofs one verify_batch operation checks.
MAX_BATCH_PROOFS = 64
#: The most bytes a verify_batch payload takes, measured as the API measures it
#: (``payload_bytes``).
MAX_BATCH_BYTES = 262_144
#: What a feedback report is about, and how much it got in the way.
FeedbackKind = Literal["bug", "missing_feature", "confusing_result", "docs", "performance", "other"]
FeedbackSeverity = Literal["blocking", "worked_around", "minor"]
FEEDBACK_KINDS: frozenset[str] = frozenset(get_args(FeedbackKind))
FEEDBACK_SEVERITIES: frozenset[str] = frozenset(get_args(FeedbackSeverity))
#: The service's bounds on a feedback summary and its details, in characters.
MIN_FEEDBACK_SUMMARY = 8
MAX_FEEDBACK_SUMMARY = 200
MAX_FEEDBACK_DETAILS = 4000
# Time allowed for a held response to arrive after the server stops waiting.
_RESPONSE_MARGIN = 2.0
# The code of a refusal without the API's error envelope: something in front of the
# API answered, not the API.
_NO_ENVELOPE = "request_failed"
# How long a connect keeps reading its build again through consecutive replies
# without the API's error envelope, if its deadline is later.
_MISSED_POLLS_SECONDS = 60.0
# How long a transient failure keeps being retried when the caller set no deadline.
# An MCP tool call must finish inside the client's own limit, about a minute.
_RETRY_WINDOW_SECONDS = 60.0
# A blob whose address the service is still erasing is sent again this often.
_BUSY_SECONDS = 5.0
_BUSY_RETRIES = 6
_MCP_RETRY_WINDOW_SECONDS = 15.0
_BACKOFF_BASE_SECONDS = 0.25
_BACKOFF_CAP_SECONDS = 5.0


def batch_payload(
    codes: Iterable[Mapping[str, Any]],
    *,
    strict: bool,
    timeout: int | None,
    recheck_libraries: bool = False,
) -> dict[str, Any]:
    """The verify_batch payload for these codes, as it is sent."""
    payload: dict[str, Any] = {
        "codes": [
            {
                "custom_id": code["custom_id"],
                "proof": code["proof"],
                **({"target": code["target"]} if "target" in code else {}),
            }
            for code in codes
        ],
        "strict": strict,
        **recheck_field(recheck_libraries),
    }
    if timeout is not None:
        payload["timeout"] = timeout
    return payload


def recheck_field(recheck_libraries: bool) -> dict[str, bool]:
    """The payload field that re-checks libraries, sent only when asked for."""
    return {"recheck_libraries": True} if recheck_libraries else {}


def payload_bytes(value: Any) -> int:
    """UTF-8 bytes of ``value`` as JSON, as the API measures a verify_batch payload."""
    return len(json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8"))


def _frozen(value: Any) -> Any:
    """A read-only copy, all the way down: what an observer is given."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _frozen(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_frozen(item) for item in value)
    return value


def _upload_batches(sizes: Mapping[str, int]) -> Iterator[dict[str, int]]:
    batch: dict[str, int] = {}
    total = 0
    for digest, size in sizes.items():
        if batch and (len(batch) == _UPLOAD_BATCH or total + size > _UPLOAD_RECEIPT_BYTES):
            yield batch
            batch = {}
            total = 0
        batch[digest] = size
        total += size
    if batch:
        yield batch


def _changed(read: Mapping[str, Mapping[str, Any]], *, finished: bool = False) -> ProjectError:
    """Paths that changed after a build read them, each named with what it read there
    (a file, a directory or absent); ``finished``, once a build of the connect is
    ready, and so kept."""
    named = ", ".join(f"{path} ({answer.get('kind')})" for path, answer in sorted(read.items()))
    them = "it" if len(read) == 1 else "them"
    message = f"{named} changed while connect ran, after the build read {them}"
    if finished:
        message += (
            ". The build finished and is kept: once these paths are as it read them again, "
            "run connect again and it attaches to that build without building"
        )
    else:
        message += "; run connect again"
    if any(answer.get("kind") != "absent" for answer in read.values()):
        message += (
            ". Commit a file before a build reads it and LeanWarp reads the committed copy, "
            "whatever you edit meanwhile"
        )
    return ProjectError(message, retryable=True)


@dataclass(frozen=True)
class Pin:
    """A project folder a command began with, as that folder itself (its device and
    inode), never whatever takes its path later; with ``lake``, a Lake project whose
    lakefile is still the one Lake selected then, of the same kind; with ``outside``,
    plain files no Lake project encloses still; with ``path``, one the path the caller
    named still leads to, through any link on the way."""

    root: Path
    identity: tuple[int, int]
    lake: bool = True
    lakefile: tuple[str, int] | None = None
    path: Path | None = None
    outside: bool = False

    @classmethod
    def of(cls, folder: str | Path, *, lake: bool = True) -> Pin:
        """The folder now at ``folder``'s resolved path."""
        return cls.at(Path(folder).resolve(strict=True), lake=lake)

    @classmethod
    def at(cls, root: Path, *, lake: bool = True) -> Pin:
        """The folder now at the resolved path ``root``, which must not be a link."""
        identity = _folder(root)
        if lake:
            return cls(root, identity, lake, _lakefile(root))
        return cls(root, identity, lake, outside=_enclosing(root) is None)

    @classmethod
    def now(cls, root: Path) -> Pin:
        """The folder now at the resolved path ``root``, with the lakefile Lake selects
        there, if it has one."""
        return cls.at(root, lake=_lakefile(root) is not None)

    def via(self, path: str | Path) -> Pin:
        """This folder, as long as ``path`` also leads to it."""
        return replace(self, path=Path(path).absolute())

    def check(self) -> None:
        """Refuse once another folder, or a link, is at its path, or Lake would select
        another lakefile there, or none, or one that became a link, or plain files
        became a Lake project, or the caller's path leads elsewhere."""
        if _folder(self.root) != self.identity or (
            self.lake and (self.lakefile is None or _lakefile(self.root) != self.lakefile)
        ):
            raise ProjectError(_MOVED)
        if self.outside and _enclosing(self.root) is not None:
            raise ProjectError(_MOVED)
        if self.path is not None:
            _reached(self, self.path)


def _source_changes(
    files: Mapping[str, str], delete_paths: Sequence[str], restore_paths: Sequence[str]
) -> dict[str, Any]:
    """A workspace's source changes as a request carries them: upserts, deletions and,
    when there are any, restores, in that order."""
    changes: dict[str, Any] = {"files": dict(files), "delete_paths": list(delete_paths)}
    if restore_paths:
        changes["restore_paths"] = list(restore_paths)
    return changes


def _reached(pin: Pin, root: str | Path) -> None:
    """Refuse unless ``root`` still leads to the folder ``pin`` holds: to its Lake
    project, or for plain files to that very folder, through any link on the way."""
    try:
        here = lake_root(root) if pin.lake else Path(root).resolve(strict=True)
    except (OSError, RuntimeError):  # RuntimeError: a link loop, before Python 3.13
        raise ProjectError(_MOVED) from None
    if here != pin.root:
        raise ProjectError(_MOVED)


def _enclosing(root: Path) -> Path | None:
    """The Lake project that encloses ``root``, if any."""
    try:
        return lake_root(root)
    except (OSError, RuntimeError):
        raise ProjectError(_MOVED) from None


def _lakefile(root: Path) -> tuple[str, int] | None:
    """The lakefile Lake selects in ``root``, as Lake does (the first that is a file,
    through any link; a link that leads nowhere is none), and the kind of the entry
    itself (file, link...); None if there is none. An edit keeps both: the connect
    reads the lakefile as it is at each submission."""
    for name in LAKEFILES:
        try:
            if not (root / name).is_file():
                continue
            found = os.stat(root / name, follow_symlinks=False)
        except OSError:
            raise ProjectError(_MOVED) from None
        return (name, stat.S_IFMT(found.st_mode))
    return None


def _folder(root: Path) -> tuple[int, int]:
    """The device and inode of the folder at ``root`` itself, never through a link."""
    try:
        found = os.stat(root, follow_symlinks=False)
    except OSError:
        raise ProjectError(_MOVED) from None
    if not stat.S_ISDIR(found.st_mode):
        raise ProjectError(_MOVED)
    return (found.st_dev, found.st_ino)


@dataclass
class _Exchange:
    """One connect's deadline and the restarts it has made because the project's
    files changed under it."""

    deadline: float = math.inf
    restarts: int = 0
    # Whether a base build is still to be told of (see `building`).
    build_cost: bool = False
    try_automatic: bool = False
    # Before a possible paid build, phase "build_cost" with a dated "build_example".
    # Then each change in a waited-on build (its phase, or the reads it asks for), and
    # again every _PROGRESS_REPEAT_SECONDS it lasts; and, before any build, once as the
    # project's files start to upload: phase "uploading", with their "files" and "bytes",
    # and the inputs' "notes" (see `ProjectInputs.notes`) where there are any.
    progress: Callable[[Mapping[str, Any]], None] | None = None
    _seen: tuple[object, ...] | None = field(default=None, init=False)
    _reported_at: float = field(default=-math.inf, init=False)
    # The connect's first request is made whatever its deadline: an environment
    # already ready is returned at once.
    exempt: bool = True
    # Each answered file its repository's commit holds as it was answered.
    committed: dict[str, Commit] = field(default_factory=dict)
    # The first answer each build was given for a path, with its commit then: every
    # build this connect answered must have read the same, still when it attaches.
    given: dict[str, tuple[Any, Commit | None, Stamp | None]] = field(default_factory=dict)
    # What each latest answer was read from, as it was then.
    stamps: dict[str, Stamp] = field(default_factory=dict)
    # Once a stored copy was lost: an answer a build already got from a commit is
    # given again with its bytes, as that commit holds them.
    restore: bool = False
    # The folder the connect began with, a Lake project or plain files: every answer
    # is read from it, and no request is sent once another is at its path.
    pin: Pin | None = None
    # Once a build this connect waited on is ready: it is kept, whatever is refused after.
    ready: bool = False
    # Each build attempt this connect saw running, as (environment_id, attempt_id).
    watched: set[tuple[Any, Any]] = field(default_factory=set)
    # The connect makes a workspace in the environment: the service refuses a build
    # first if the account has no room for one.
    new_workspace: bool = False

    @property
    def project(self) -> Path | None:
        """The Lake project the connect reads, or None for plain files."""
        return self.pin.root if self.pin is not None and self.pin.lake else None

    def give(self, answers: Mapping[str, Any], committed: Mapping[str, Commit]) -> None:
        """Record answers sent to a build; one that differs from an earlier answer to
        the same path refuses the connect."""
        self.agree(answers)
        for path, answer in answers.items():
            self.given.setdefault(path, (answer, committed.get(path), self.stamps.get(path)))

    def held(self, root: str | Path, paths: Iterable[str]) -> dict[str, Any]:
        """The answers builds already got from a commit that still holds: given again
        as they were, whatever the working copies hold since."""
        project = self.project or lake_root(root)
        heads: dict[str, str | None] = {}
        held: dict[str, Any] = {}
        for path in paths:
            answer, commit, _ = self.given.get(path, (None, None, None))
            if commit is None or project is None:
                continue
            if commit_holds(project, path, commit, heads, deadline=self.deadline):
                held[path] = answer
                self.committed[path] = commit
        return held

    def read(
        self, root: str | Path, paths: Iterable[str], committed: dict[str, Commit]
    ) -> tuple[dict[str, Any], dict[str, bytes]]:
        """This connect's answers to ``paths``: a committed one a build already got,
        while its commit holds; any other read from the project now."""
        if self.pin is not None:
            self.pin.check()
        held = self.held(root, paths)
        try:
            answers, blobs = project_answers(
                root,
                sorted(set(paths) - set(held)),
                committed=committed,
                stamps=self.stamps,
                deadline=self.deadline,
                project=self.project,
            )
        except Exception:
            # A read that failed as the folder moved reports the move.
            self.in_project()
            raise
        if self.pin is not None:
            # Read from that folder still, never one a link on the way led to since.
            self.pin.check()
        committed.update({path: self.given[path][1] for path in held})  # type: ignore[misc]
        return {**answers, **held}, blobs

    def agree(self, answers: Mapping[str, Any]) -> None:
        """Refuse answers that differ from what a build was already given."""
        conflicts = {
            path: self.given[path][0]
            for path, answer in answers.items()
            if path in self.given and self.given[path][0] != answer
        }
        if conflicts:
            raise _changed(conflicts, finished=self.ready)

    def changed(self, root: str | Path, answered: Mapping[str, Any]) -> None:
        """Refuse the connect if an answer it gave no longer holds."""
        self.agree(answered)
        answers = {path: answer for path, (answer, _, _) in self.given.items()}
        commits = {path: commit for path, (_, commit, _) in self.given.items() if commit}
        stamps = {path: stamp for path, (_, _, stamp) in self.given.items() if stamp}
        for path, answer in answered.items():
            if path not in self.given:
                answers[path] = answer
                if path in self.committed:
                    commits[path] = self.committed[path]
                if path in self.stamps:
                    stamps[path] = self.stamps[path]
        # Read from the folder the connect holds to, never one put in its place.
        self.in_project()
        try:
            changed = changed_answers(
                root, answers, commits, stamps, deadline=self.deadline, project=self.project
            )
        except Exception:
            self.in_project()
            raise
        self.in_project()
        if changed:
            raise _changed({path: answers[path] for path in changed}, finished=self.ready)

    def uploading(self, inputs: ProjectInputs) -> None:
        """Tell the observer the project's files start to upload: how many (its own by
        path, the rest by content), and the bytes of those that differ, the most sent."""
        sizes = _blob_sizes(inputs)
        files = len(inputs.blobs) + (0 if inputs.base is None else len(inputs.base.listing.files))
        # Each upload is told, even one right after another.
        self._seen = None
        notes = {"notes": inputs.notes} if inputs.notes else {}
        self.report({"phase": "uploading", "files": files, "bytes": sum(sizes.values()), **notes})

    def building(self, inputs: ProjectInputs) -> None:
        """Tell the observer once, just before authorizing a build or retry."""
        if self.build_cost and inputs.base is not None:
            self.build_cost = False
            sizes = [size for _, size in inputs.base.listing.files.values()]
            self.report(
                {"phase": "build_cost", "build_example": build_example(len(sizes), sum(sizes))}
            )

    def report(self, environment: Mapping[str, Any]) -> None:
        """Tell the observer of a change, once, and of a build still unchanged, every
        few minutes: a read-only copy it cannot alter the exchange through, and
        whatever it raises, the connect goes on. It runs on the caller's own thread, so
        a slow one spends the caller's own deadline."""
        if self.progress is None:
            return
        requests = tuple(str(path) for path in environment.get("input_requests") or ())
        seen = (environment.get("environment_id"), environment.get("phase"), requests)
        now = time.monotonic()
        if seen == self._seen and now - self._reported_at < _PROGRESS_REPEAT_SECONDS:
            return
        self._seen, self._reported_at = seen, now
        try:
            self.progress(_frozen({**environment, "input_requests": requests}))
        except Exception:
            _LOG.debug("leanwarp connect progress observer failed")

    def spend(self) -> None:
        if self.exempt:
            self.exempt = False
            self.in_project()
        else:
            self.check()

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def check(self) -> None:
        """Before each request or upload read of the connect: its project still the one
        it began with, and, however long that took, within its deadline."""
        self.in_project()
        if time.monotonic() >= self.deadline:
            raise ConnectTimeout()

    def in_project(self) -> None:
        if self.pin is not None:
            self.pin.check()

    def restart(self) -> None:
        self.restarts += 1
        if self.restarts > _EXCHANGE_RESTARTS:
            raise LeanWarpCloudError(
                409,
                "invalid_project_input",
                "the project's files kept changing while it connected; connect again once "
                "they are saved",
            )


class LeanWarpCloud:
    def __init__(
        self,
        api_key: str | None,
        *,
        base_url: str | None = None,
        timeout: float = 30.0,
        retries: int | None = None,
        transport: httpx.BaseTransport | None = None,
        interface: Interface = "python",
    ) -> None:
        """Without a key, only ``versions`` works: the production catalog is public,
        so a project can be checked before signing up.

        Reads, ``stop``, ``cancel``, ``delete`` and writes with an idempotency key are
        resent after 408, 429, 502, 503, 504 or a transport failure until the caller's
        deadline, or a minute without one. ``retries`` further limits how many times;
        0 sends each request once.
        """
        if base_url is None:
            base_url = public_origin() if api_key is None else api_origin(api_key)
        parsed = urlparse(base_url)
        local = parsed.hostname in LOOPBACK_HOSTS
        if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
            raise UsageError("base_url must use HTTPS (HTTP is supported only on localhost)")
        if (
            not parsed.hostname
            or parsed.path not in {"", "/"}
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise UsageError(
                "base_url must be an origin without a path, credentials, query or fragment"
            )
        if api_key is not None and (
            not api_key or api_key.strip() != api_key or "\n" in api_key or "\r" in api_key
        ):
            raise UsageError("api_key must be a nonempty token")
        if timeout <= 0 or (retries is not None and not 0 <= retries <= 5):
            raise UsageError("timeout must be positive and retries must be between zero and five")
        if interface not in _INTERFACES:
            raise UsageError("interface must be python, cli or mcp")
        self._own_transport: DeadlineTransport | None = None
        if transport is None:
            transport = self._own_transport = DeadlineTransport(base_url)
        self._client = httpx.Client(
            base_url=base_url.rstrip("/") + "/",
            headers={
                **({"Authorization": f"Bearer {api_key}"} if api_key is not None else {}),
                "Accept-Encoding": "identity",
                "User-Agent": f"leanwarp-sdk/{__version__} ({interface})",
            },
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )
        self._retries = retries
        self._timeout = timeout
        self._interface = interface
        self._retry_window = (
            _MCP_RETRY_WINDOW_SECONDS if interface == "mcp" else _RETRY_WINDOW_SECONDS
        )
        self.base_url = base_url.rstrip("/")
        self._owner: str | None = None
        # Whether a submission may still ask the server to hold it: not once a held
        # one was cut, as by a proxy that ends held requests (`_held_submission`).
        self._holds_submissions = True
        # Proves an account binding was made with this key at this service, so a
        # project can trust its saved account without asking again.
        self._binding_secret = (
            None
            if api_key is None
            else hashlib.sha256(f"leanwarp-account\0{self.base_url}\0{api_key}".encode()).digest()
        )

    @property
    def resend_horizon(self) -> float:
        """About how long after a request starts this client may still send it again
        without a deadline: its retry window and one attempt's timeout. Connection
        setup and a delayed retry can add a few seconds."""
        return self._retry_window + self._timeout

    @contextmanager
    def resends_checked(self, check: Callable[[], None]) -> Iterator[None]:
        """Run ``check`` before every automatic resend of a write this block sends.

        The check belongs to this thread or task alone, so projects sharing a client
        never run each other's."""
        token = _RESEND_CHECK.set((*_RESEND_CHECK.get(), (self, check)))
        try:
            yield
        finally:
            _RESEND_CHECK.reset(token)

    @contextmanager
    def attempts_checked(self, check: Callable[[], None]) -> Iterator[None]:
        """Run ``check`` before every attempt of every request this block sends, reads
        included, on this thread or task and the upload threads it starts."""
        token = _ATTEMPT_CHECKS.set((*_ATTEMPT_CHECKS.get(), (self, check)))
        try:
            yield
        finally:
            _ATTEMPT_CHECKS.reset(token)

    def _open_early(self) -> None:
        """Begin connecting to the API on a thread, so a request soon after does not
        wait for it (see `DeadlineTransport.open_early`). It sends nothing; a transport
        the caller gave is left alone."""
        if self._own_transport is not None:
            self._own_transport.open_early(self._timeout)

    def _drop_early(self) -> None:
        """Close a connection `_open_early` began that no request took."""
        if self._own_transport is not None:
            self._own_transport.drop_early()

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> LeanWarpCloud:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def account(self) -> dict[str, Any]:
        """Authenticated owner and exact posted, reserved and available microdollars."""
        account = self._request("GET", "account")
        owner = account.get("owner_id") if isinstance(account, dict) else None
        if isinstance(owner, str) and owner:
            self._owner = owner
        return account

    def account_binding(self, owner_id: str) -> str | None:
        """An HMAC binding ``owner_id`` to this key, or None without a key.

        Only a holder of the key can produce it, so a saved binding cannot be forged.
        """
        if self._binding_secret is None:
            return None
        return hmac.new(self._binding_secret, owner_id.encode(), hashlib.sha256).hexdigest()

    def owner_id(self) -> str | None:
        """The key's account, read once: a client's key, and so its owner, never changes."""
        if self._owner is None:
            self.account()
        return self._owner

    def versions(self) -> dict[str, Any]:
        """The Lean versions LeanWarp serves, under `toolchains`."""
        return self._request("GET", "versions")

    def resources(self) -> dict[str, Any]:
        """Worker prices and billing terms, as the API returns them; starts no compute."""
        return self._request("GET", "resources")

    def budget(
        self,
        workspace_id: str | None = None,
        *,
        deadline: float | None = None,
        retry: bool | None = None,
    ) -> dict[str, Any]:
        """What work can still commit, in exact microdollars: under the account's shared
        limit, the workspace's limit when one is named, and in prepaid credit, with who
        can change each limit. A snapshot as of ``as_of``; it reserves nothing.
        ``deadline`` and ``retry`` are as for every request (see ``_request``)."""
        query = "" if workspace_id is None else f"?workspace_id={_segment(workspace_id)}"
        return self._request("GET", f"budget{query}", deadline=deadline, retry=retry)

    def set_workspace_budget(
        self, workspace_id: str, *, expected_limit_microusd: int | None, limit_microusd: int | None
    ) -> dict[str, Any]:
        """Set, change or clear an agent's limit on a workspace, in exact microdollars:
        one with no limit, or one an agent set. ``expected_limit_microusd`` is the limit
        as read; a limit changed since is refused (`limit_conflict`), and so is one the
        account owner set (`limit_protected`). Needs a general key that can write and
        execute."""
        validate_spending_cap(expected_limit_microusd)
        validate_spending_cap(limit_microusd)
        return self._request(
            "PUT",
            f"workspaces/{_segment(workspace_id)}/budget",
            body={
                "expected_limit_microusd": expected_limit_microusd,
                "limit_microusd": limit_microusd,
            },
            # Compare-and-set: a resend after a lost response is refused as stale.
            retry=True,
        )

    def upload_project_inputs(
        self, inputs: ProjectInputs, *, before: Callable[[], None] = lambda: None
    ) -> None:
        """Send the blobs an environment request names that the account does not hold.

        Each blob is named by its SHA-256 first, so nothing already held is resent.
        ``before`` runs before each request (a connect's deadline check), on the
        threads that send when ``inputs.names`` lets several go at once.
        """
        names = inputs.names
        base = inputs.base

        def read(name: str) -> bytes:
            # The project's own files, read again as they are sent; never all at once.
            return inputs.blobs[name] if base is None or name in inputs.blobs else base.read(name)

        if base is not None:
            names = {**(names or {}), **base.names()}
        self._upload(_blob_sizes(inputs), read, before, names)

    def _upload(
        self,
        sizes: Mapping[str, int],
        read: Callable[[str], bytes],
        before: Callable[[], None],
        names: Mapping[str, Collection[str]] | None,
    ) -> None:
        """Name each blob by digest and size, a batch to a receipt, then send only those
        the service lacks, several at once, each read just before it is sent.

        ``sizes`` lists each blob after every blob it names, as ``names`` tells: one is
        sent only once those are stored. Without ``names``, blobs are sent in turn."""
        failed = threading.Event()
        token = _UPLOAD_FAILED.set(failed)
        try:
            for batch in _upload_batches(sizes):
                before()
                receipt = self._request(
                    "POST",
                    "environment-uploads",
                    body={"blobs": batch},
                    idempotency_key=uuid4().hex,
                )
                missing = receipt.get("missing")
                upload = receipt.get("upload_id")
                if not isinstance(missing, list) or not isinstance(upload, str):
                    raise LeanWarpCloudError(502, "invalid_response", "expected an upload receipt")
                absent = set(missing)
                if not absent <= set(batch):
                    raise LeanWarpCloudError(502, "invalid_response", "unexpected upload")
                lacking = {name: size for name, size in batch.items() if name in absent}
                self._send_blobs(upload, lacking, read, before, names, failed)
        finally:
            _UPLOAD_FAILED.reset(token)

    def _send_blobs(
        self,
        upload: str,
        sizes: Mapping[str, int],
        read: Callable[[str], bytes],
        before: Callable[[], None],
        names: Mapping[str, Collection[str]] | None,
        failed: threading.Event,
    ) -> None:
        """Send one receipt's blobs, many to a request; returns or raises only once none
        is in flight, and raises the first failure. Once the service stopped reading one
        for its slowness, its blobs and all the rest go in one request at a time, from one
        blob up again."""

        def load(name: str) -> bytes:
            # Read only from the folder the connect holds to; a read that fails as it
            # moves reports the move.
            before()
            try:
                return read(name)
            except Exception:
                before()
                raise

        if names is None:
            for name in sizes:
                self._send_group(upload, [name], load, before)
            return
        errors: list[BaseException] = []
        limit = _UPLOAD_CONCURRENCY

        def send(group: Sequence[str], final: bool) -> bool:
            """Whether it is done with: sent, or failed for good."""
            try:
                self._send_group(upload, group, load, before)
            except BaseException as error:
                if not final and getattr(error, "code", None) == "request_body_timeout":
                    return False
                errors.append(error)
                failed.set()
            return True

        waiting = deque(sizes)
        sending: dict[futures.Future[bool], list[str]] = {}
        started = time.monotonic()
        sent = 0
        slowed = False

        def take() -> list[str]:
            """The next request's blobs, in order, or none while they must wait: one blob,
            and as many more as fit its share of the line. None names another of them or
            one in flight."""
            group: list[str] = []
            if len(sending) >= limit:
                return group
            unsent = {name for other in sending.values() for name in other}
            speed = sent / max(time.monotonic() - started, 0.001)
            room = min(_UPLOAD_GROUP_BYTES, speed * _UPLOAD_SECONDS / limit)
            while waiting and len(group) < _UPLOAD_GROUP:
                name = waiting[0]
                room -= sizes[name] + _UPLOAD_LINE_BYTES
                if (group and room < 0) or not unsent.isdisjoint(names.get(name, ())):
                    break
                group.append(waiting.popleft())
                unsent.add(name)
            return group

        with futures.ThreadPoolExecutor(limit, thread_name_prefix="leanwarp-upload") as threads:
            # A thread starts with no context: each send gets the connect's own.
            try:
                while sending or (waiting and not failed.is_set()):
                    if not failed.is_set() and (group := take()):
                        run = contextvars.copy_context().run
                        final = limit == len(group) == 1
                        sending[threads.submit(run, send, group, final)] = group
                        continue
                    done, _ = futures.wait(sending, return_when=futures.FIRST_COMPLETED)
                    for future in done:
                        group = sending.pop(future)
                        if future.result():
                            sent += sum(sizes[name] for name in group)
                        else:
                            limit, slowed = 1, True
                            waiting.extendleft(reversed(group))
                    if slowed and not sending:
                        # What the line carried before says nothing now: one blob goes
                        # next, and the line is measured anew.
                        started, sent, slowed = time.monotonic(), 0, False
            except BaseException:
                # Interrupted here too, nothing more is sent.
                failed.set()
                raise
        if errors:
            raise errors[0]

    def _send_group(
        self,
        upload: str,
        group: Iterable[str],
        load: Callable[[str], bytes],
        before: Callable[[], None],
    ) -> None:
        """Send blobs as one request: each a line with its digest and size, then its bytes."""
        body = bytearray()
        for name in group:
            data = load(name)
            body += f"{name} {len(data)}\n".encode() + data
        raw = bytes(body)
        for attempt in itertools.count():
            before()
            try:
                self._request(
                    "PUT",
                    f"environment-uploads/{quote(upload, safe='')}/blobs",
                    raw=raw,
                    retry=True,
                    slow_is_final=True,
                )
                return
            except LeanWarpCloudError as error:
                # A blob's stored copy is being removed (it was found lost or
                # unrecorded): the address is free again within seconds.
                left = _CONNECT_DEADLINE.get() - time.monotonic()
                if error.code != "upload_busy" or attempt >= _BUSY_RETRIES or left <= 0:
                    raise
                if not _wait(min(_BUSY_SECONDS, left)):
                    raise

    def submit_environment(
        self, inputs: ProjectInputs, *, root: str | Path | None = None
    ) -> dict[str, Any]:
        """Find or start the environment for a project's inputs: ready, or building.

        Inputs the account already holds are not uploaded again. A ready set whose
        build read files outside the project is reused only if the project at
        ``root`` holds the same there; without ``root`` that refusal is raised."""
        return self._submit(inputs, root, _Exchange())[0]

    def _submit(
        self, inputs: ProjectInputs, root: str | Path | None, exchange: _Exchange
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """The environment, and the answers this submission gave about the project."""
        # Only a Lake project builds: plain files are ready at once, with nothing to refuse.
        new_workspace = exchange.new_workspace and not inputs.plain
        body = {**inputs.request, "new_workspace": True} if new_workspace else inputs.request
        uploaded = False
        while True:
            # Every request after the connect's first counts against its deadline.
            first = exchange.exempt
            exchange.spend()
            check_build = exchange.build_cost and body.get("base_action") in ("first", "new")
            try:
                try:
                    # A lost acknowledgement may hide a successful selection. Repeating
                    # it could overwrite another checkout's later choice.
                    environment = self._request(
                        "POST",
                        "environments?check_build=true" if check_build else "environments",
                        body=body,
                        retry=body.get("base_action") != "new",
                    )
                finally:
                    if first:
                        _BEFORE_FIRST.set(False)
                return environment, dict(body.get("inputs", {}))
            except LeanWarpCloudError as error:
                if check_build and error.code == "build_required":
                    exchange.check()
                    exchange.building(inputs)
                    continue
                if (
                    error.code == "base.changed"
                    and "changed" in error.details
                    and "base" in body
                    and "confirm_environment_id" not in body
                ):
                    # The project and base this connect named: another folder's, perhaps.
                    # A confirmation is compared with its own environment instead.
                    message = base_changed(
                        error.details["changed"],
                        error.details,
                        project=body["project"]["name"],
                        base=body["base"],
                    )
                    raise reworded(error, message) from None
                if error.code == "upload_required" and not set(
                    error.details.get("blobs", ())
                ).issubset(_blob_sizes(inputs)):
                    # A stored copy this project cannot send: its base's file list.
                    raise _BaseLost(_BASE_LOST) from None
                if error.code == "upload_required" and not uploaded:
                    exchange.uploading(inputs)
                    self.upload_project_inputs(inputs, before=exchange.check)
                    uploaded = True
                elif (
                    error.code == "inputs_required"
                    and root is not None
                    and (
                        asked := [
                            path for path in error.paths if path not in body.get("inputs", {})
                        ]
                    )
                ):
                    # Ready sets are offered in batches: answer each batch's reads too,
                    # in one pass with every earlier answer, which must still hold.
                    previous = body.get("inputs", {})
                    answers, _ = exchange.read(
                        root, sorted({*previous, *asked}), exchange.committed
                    )
                    # Never what a build of this connect was given, changed since.
                    exchange.agree(answers)
                    if any(answers[path] != answer for path, answer in previous.items()):
                        exchange.restart()
                        body = {key: value for key, value in body.items() if key != "inputs"}
                        continue
                    body = {**body, "inputs": answers}
                else:
                    raise

    def answer_environment_inputs(
        self,
        environment: Mapping[str, Any],
        root: str | Path,
        *,
        before: Callable[[], None] = lambda: None,
        exchange: _Exchange | None = None,
    ) -> dict[str, Any]:
        """Answer the reads a build waits on from the project's own files; ``before``
        runs before each request. Within a connect, ``exchange`` records what each
        build was given and refuses an answer that differs from an earlier one."""
        paths = [str(path) for path in environment.get("input_requests", [])]
        committed: dict[str, Commit] = {}
        answers, blobs = (
            project_answers(root, paths, committed=committed)
            if exchange is None
            else exchange.read(root, paths, committed)
        )
        if exchange is not None:
            # Never a different answer than one a build of this connect accepted.
            exchange.agree(answers)
        if blobs:
            self.upload_project_inputs(
                ProjectInputs(request={}, blobs=blobs, names={}), before=before
            )
        reply: dict[str, Any] = dict(environment)
        names = list(answers)
        for start in range(0, len(names), _ANSWER_BATCH):
            before()
            batch = {name: answers[name] for name in names[start : start + _ANSWER_BATCH]}
            if exchange is not None and exchange.restore:
                self._restore_committed(root, exchange, batch, set(blobs), before)
            try:
                reply = self._request(
                    "POST",
                    f"environments/{quote(str(environment['environment_id']), safe='')}/inputs",
                    body={
                        "attempt_id": environment["attempt_id"],
                        # The reads' epoch: answers read for it never satisfy a later one.
                        "request_token": environment.get("input_token"),
                        "answers": batch,
                    },
                    retry=True,
                )
            except LeanWarpCloudError as error:
                # Refused at every send, a build never read them; any other outcome,
                # a refused resend of a send whose reply was lost included, may have
                # reached one, so those answers are kept.
                if exchange is not None and (error.resent or not 400 <= (error.status or 0) < 500):
                    exchange.give(batch, committed)
                raise
            except LeanWarpTransportError:
                if exchange is not None:
                    exchange.give(batch, committed)
                raise
            if exchange is not None:
                exchange.give(batch, committed)
        return reply

    def _restore_committed(
        self,
        root: str | Path,
        exchange: _Exchange,
        batch: Mapping[str, Any],
        sent: set[str],
        before: Callable[[], None],
    ) -> None:
        """After a stored copy was lost: the answers in ``batch`` reused from this
        connect's record are named to the service once, and each it lacks is read from
        its commit and sent alone, so one file's bytes are held at a time."""
        commits: dict[str, tuple[str, Commit]] = {}
        sizes: dict[str, int] = {}
        for path, answer in batch.items():
            given = exchange.given.get(path)
            commit = None if given is None else given[1]
            if commit is None or answer.get("kind") != "file" or answer["sha256"] in sent:
                continue
            commits[answer["sha256"]] = (path, commit)
            sizes[answer["sha256"]] = int(answer["size"])

        def read(digest: str) -> bytes:
            path, commit = commits[digest]
            data = committed_bytes(root, path, commit, exchange.deadline, exchange.project)
            if data is None or hashlib.sha256(data).hexdigest() != digest:
                raise _changed({path: batch[path]})
            return data

        if sizes:
            self._upload(sizes, read, before, None)

    def _answer_or_reread(
        self, environment: Mapping[str, Any], root: str | Path, exchange: _Exchange
    ) -> dict[str, Any]:
        """Answer the reads the build waits on; if it has moved on since they were
        read (another waiter answered, or it restarted), read it again."""
        try:
            return self.answer_environment_inputs(
                environment, root, before=exchange.check, exchange=exchange
            )
        except LeanWarpCloudError as error:
            if error.code not in ("stale_attempt", "invalid_request"):
                raise
            exchange.check()
            current = self.environment(str(environment["environment_id"]))
            unchanged = all(
                current.get(key) == environment.get(key)
                for key in ("state", "attempt_id", "input_requests")
            )
            if error.code == "invalid_request" and unchanged:
                raise
            return current

    def environment(self, environment_id: str) -> dict[str, Any]:
        return self._request("GET", f"environments/{_segment(environment_id)}")

    def environment_base(self, environment_id: str) -> dict[str, Any]:
        """The file list of the project's base an environment was built from."""
        return self._request("GET", f"environments/{_segment(environment_id)}/base")

    def environments(self) -> dict[str, Any]:
        """Every environment of this account, oldest first: the service's pages, each
        read after the last one's final entry, until one is not full."""
        listed: list[Any] = []
        query: dict[str, Any] = {}
        while True:
            page = self._request(
                "GET", f"environments?{urlencode({**query, 'limit': _ENVIRONMENT_PAGE})}"
            )
            entries = page.get("environments")
            if not isinstance(entries, list):
                raise LeanWarpCloudError(502, "invalid_response", "expected environments")
            listed.extend(entries)
            if len(entries) < _ENVIRONMENT_PAGE:
                return {**page, "environments": listed}
            last = entries[-1]
            after = {
                "after_created_at": last.get("created_at") if isinstance(last, dict) else None,
                "after_id": last.get("environment_id") if isinstance(last, dict) else None,
            }
            # Each page must move past the one before, so the listing ends.
            if not all(after.values()) or after == query:
                raise LeanWarpCloudError(502, "invalid_response", "expected a later page")
            query = after

    def retry_environment(self, environment_id: str, attempt_id: str) -> dict[str, Any]:
        """Retry a failed or cancelled build, naming the attempt it failed in."""
        return self._request(
            "POST",
            f"environments/{_segment(environment_id)}/retry",
            body={"attempt_id": attempt_id},
            idempotency_key=uuid4().hex,
        )

    def cancel_environment(self, environment_id: str, attempt_id: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"environments/{_segment(environment_id)}/cancel",
            body={"attempt_id": attempt_id},
            retry=True,
        )

    def delete_environment(
        self, environment_id: str, *, expected_workspaces: int
    ) -> dict[str, Any]:
        """Delete an environment with every workspace that uses it, only while that is
        ``expected_workspaces`` of them (its ``affected_workspaces``): otherwise LeanWarp
        refuses with `preview_changed`, naming the count now in ``details`` as
        ``affected_workspaces`` when it gives one. Returns the deletion."""
        return self._request(
            "DELETE",
            f"environments/{_segment(environment_id)}"
            f"?{urlencode({'expected_workspaces': expected_workspaces})}",
        )

    def connect_environment(
        self,
        root: str | Path,
        *,
        timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        poll_seconds: float = 5,
        progress: Callable[[Mapping[str, Any]], None] | None = None,
        retry: bool = False,
        mathlib: bool = True,
        libraries: Sequence[str] = (),
        base: str = DEFAULT_BASE,
        base_action: BaseAction = "first",
        lake: str | Path | Pin | Literal[False] | None = None,
        attached: Mapping[str, Any] | None = None,
        lakefile_like: bytes | None = None,
        new_workspace: bool = False,
        _try_automatic: bool = False,
    ) -> dict[str, Any]:
        """The ready environment for the project at ``root``, waiting while it builds.

        Its toolchain, lakefile, lockfile and path dependencies define it; LeanWarp
        fetches pinned Git dependencies and builds it once. Each dependency's default
        libraries are built, and each of ``libraries`` (`package/Target`, such as
        `mathlib/Archive`) beside them. Plain files use Mathlib by default or core Lean with
        ``mathlib=False``. A Lake project's own files are built with it, as its base
        named ``base``, when ``base_action`` allows it. Raises ``EnvironmentBuildError`` with the
        logical file or package if it fails; with ``retry``, a failed or cancelled
        build is retried once first. Every read must find the Lake project whose
        lakefile is in the directory ``lake`` names, or the folder a ``Pin`` holds (by
        default, the one found from ``root`` now), or plain files when it is false or a
        ``Pin`` without ``lake`` (which holds their folder): a checkout that changes
        meanwhile is refused before anything more is sent.

        ``attached`` is a ready environment a workspace already uses, as read: only it
        is accepted, if the project's configuration is the one it was built with, over
        its own base whatever the project's files are now. Nothing is built, and no
        base name moves, so ``base_action`` must be ``reuse``.

        With ``new_workspace``, the caller will make a workspace in the environment:
        an account with no room for one is refused before anything is built.
        """
        if BASE_NAME.fullmatch(base) is None:
            raise UsageError("a base name is 1 to 64 letters, digits, dots, hyphens or underscores")
        if base_action not in get_args(BaseAction):
            raise UsageError("base_action must be reuse, first or new")
        # Anchored once: a working directory changed meanwhile leads nowhere new.
        root = Path(root).absolute()
        # The folder this connect holds to: a Lake project, or plain files in ``root``.
        if isinstance(lake, Pin):
            pin = lake
        elif lake is None and (found := lake_root(root)) is not None:
            # Pinned as found, never resolved again.
            pin = Pin.at(found)
        elif lake:
            pin = Pin.of(lake)
        else:
            pin = Pin.of(root, lake=False)
        if pin.path is None:
            pin = pin.via(root)
        if retry and base_action == "reuse" and pin.lake:
            raise UsageError("this connect builds nothing, so there is no build to retry")
        if attached is not None and base_action != "reuse":
            raise UsageError("a workspace's own environment is only reused, never built")
        own = (base, base_action)

        @functools.cache
        def default() -> str | None:
            # Asked only of the folder this connect holds to.
            pin.check()
            return self._default_toolchain(mathlib=mathlib)

        read = functools.partial(
            project_inputs,
            libraries=libraries,
            mathlib=mathlib,
            default_toolchain=default,
            lakefile_like=lakefile_like,
        )
        read = functools.partial(_as_asked, read, pin)
        # One deadline, one restart budget and one record of what each build read
        # for the whole exchange: submission, waiting, replay, a retry and the final
        # check alike, every resend included.
        exchange = _Exchange(
            deadline=time.monotonic() + timeout,
            progress=progress,
            pin=pin,
            build_cost=pin.lake and base_action != "reuse" and progress is not None,
            try_automatic=_try_automatic,
            new_workspace=new_workspace,
        )
        bound = _CONNECT_DEADLINE.set(min(exchange.deadline, _CONNECT_DEADLINE.get()))
        before_first = _BEFORE_FIRST.set(exchange.exempt)
        try:
            # Every attempt of the connect's requests, an upload's included, checks its
            # project as well.
            with self.attempts_checked(exchange.in_project):
                try:
                    return self._connect(root, exchange, poll_seconds, read, own, attached=attached)
                except EnvironmentBuildError as error:
                    failed = error.environment
                    attempt = failed.get("environment_id"), failed.get("attempt_id")
                    if failed.get("state") == "cancelled" and attempt in exchange.watched:
                        # Cancelled while this connect waited on it: stopped, as asked.
                        # A retry is of a build already ended when the connect began.
                        raise
                    # A build another client retried while this one waited out the
                    # failed build's cleanup: judged as this connect's own retry is.
                    retried = None
                    if retry and failed.get("phase") == "retiring":
                        failed = self._cleaned_up(failed, exchange, poll_seconds)
                        if failed.get("state") not in ("failed", "cancelled"):
                            retried = failed
                    if not retry or (
                        retried is None and failed.get("state") not in ("failed", "cancelled")
                    ):
                        raise
                    # Nothing is asked once the connect's deadline has passed.
                    exchange.check()
                    # A project whose configuration changed since is connected as it is: its
                    # own environment, not a retry of the old one as well. So is one whose
                    # files changed, for a new base, or for a repair, which must offer the
                    # files the failed build lists. Judged again just before the retry.
                    repairing = (failed.get("error") or {}).get("code") == "stored_file_missing"
                    files = base_action == "new" or repairing
                    current = _over(read(root), own, exchange.pin, attached)
                    if _changed_since(failed, current, files=files):
                        return self._connect(
                            root, exchange, poll_seconds, read, own, attached=attached
                        )
                    if repairing:
                        # An answer reused from this connect's record is sent with its
                        # bytes from now on, read from its commit: they may be what was
                        # lost, whichever build of this connect asks next.
                        exchange.restore = True
                        # A stored copy of an input was lost: every input is offered
                        # again, and the service asks for those it no longer holds.
                        exchange.uploading(current)
                        self.upload_project_inputs(current, before=exchange.check)
                        current = _over(read(root), own, exchange.pin, attached)
                        if _changed_since(failed, current, files=files):
                            return self._connect(
                                root, exchange, poll_seconds, read, own, attached=attached
                            )
                    if base_action == "reuse" and not current.plain:
                        # A connect that builds nothing retries no build, whatever its
                        # project became since it was judged.
                        raise
                    # However long judging it took, nothing starts past the deadline.
                    exchange.check()
                    if retried is None:
                        exchange.building(current)
                        exchange.check()
                    resumed = retried or self.retry_environment(
                        str(failed["environment_id"]), str(failed["attempt_id"])
                    )
                    # The retried build is of the files just judged: an edit since is the
                    # workspace's first change, never another build.
                    return self._connect(
                        root,
                        exchange,
                        poll_seconds,
                        read,
                        own,
                        current,
                        resumed if base_action == "new" else None,
                        attached=attached,
                    )
        finally:
            _BEFORE_FIRST.reset(before_first)
            _CONNECT_DEADLINE.reset(bound)

    def _cleaned_up(
        self, failed: dict[str, Any], exchange: _Exchange, poll_seconds: float
    ) -> dict[str, Any]:
        """``failed`` once its build's cleanup has finished, as a retry needs."""
        environment = failed
        while environment.get("phase") == "retiring":
            exchange.report(environment)
            environment = self._poll_environment(environment, exchange, poll_seconds)
        # What was submitted stays: a retry is of those inputs only.
        return {**failed, **environment}

    def _poll_environment(
        self, environment: Mapping[str, Any], exchange: _Exchange, poll_seconds: float
    ) -> dict[str, Any]:
        """The environment a connect waits on, read again after ``poll_seconds``.

        A reply without the API's error envelope, such as a proxy's 403, is a missed
        read, as in `wait`: the build goes on whether or not this client can read it.
        It is read again until the connect's deadline, or until such replies have
        lasted ``_MISSED_POLLS_SECONDS``, about a minute, when the last one is raised.
        One the request already retried for its own window, such as a bare 502, is
        raised at once."""
        first_missed, missed, delay = math.inf, 0, poll_seconds
        while True:
            # Never asleep past the deadline, and no read once it has passed.
            time.sleep(min(delay, exchange.remaining()))
            exchange.check()
            try:
                return self.environment(str(environment["environment_id"]))
            except LeanWarpCloudError as error:
                first_missed = min(first_missed, time.monotonic())
                if (
                    error.code != _NO_ENVELOPE
                    or error.retryable
                    or time.monotonic() - first_missed >= _MISSED_POLLS_SECONDS
                ):
                    raise
                delay = max(poll_seconds, _retry_delay(None, missed))
                missed += 1

    def _connect(
        self,
        root: str | Path,
        exchange: _Exchange,
        poll_seconds: float,
        read: Callable[..., ProjectInputs],
        own: tuple[str, BaseAction],
        pinned: ProjectInputs | None = None,
        resumed: dict[str, Any] | None = None,
        *,
        attached: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        while True:
            # The project's own files are one snapshot, whatever is edited while a base
            # is built from them: an edit since is the workspace's first change. So are
            # ``pinned``, the inputs a retried build was judged by, while the project's
            # configuration is still theirs.
            read_now = read(root)
            if pinned is not None and read_now.digest == pinned.digest:
                inputs = pinned
            else:
                resumed = None
                inputs = _over(read_now, own, exchange.pin, attached)
            if resumed is None:
                try:
                    try:
                        environment, answered = self._submit(inputs, root, exchange)
                    except LeanWarpCloudError as refusal:
                        if not exchange.try_automatic or refusal.code != "base.changed":
                            raise
                        # A different checkout may already have prepared these
                        # inputs. Reuse only, under the same deadline and checks.
                        inputs = replace(
                            inputs,
                            request={
                                **inputs.request,
                                "base": inputs.automatic_base,
                                "base_action": "reuse",
                            },
                        )
                        try:
                            environment, answered = self._submit(inputs, root, exchange)
                        except LeanWarpCloudError as missing:
                            if missing.code in ("base.missing", "base.changed"):
                                raise refusal from None
                            raise
                    except _BaseLost:
                        if attached is None or inputs.base is not None:
                            raise
                        # Only a checkout of the base's own files can send its lost
                        # file list again: then the same confirmation, sent with it.
                        inputs = _over(read_now, own, exchange.pin, attached, restore=True)
                        environment, answered = self._submit(inputs, root, exchange)
                except LeanWarpCloudError as error:
                    # A confirmation is answered only by that environment: otherwise
                    # it is not found, and nothing is built.
                    if attached is not None and error.code == "base.changed":
                        changed = _shown(error.details.get("changed", ()), error.details)
                        raise reworded(error, f"{_NOT_ATTACHED}. It differs in {changed}") from None
                    if attached is None or (error.status, error.code) != (404, "not_found"):
                        raise
                    raise _NoMatch(_NOT_ATTACHED) from None
                if attached is not None and (
                    environment.get("environment_id") != attached["environment_id"]
                ):
                    # Never waited on: whatever it is, it is not the workspace's.
                    raise ProjectError(_NOT_ATTACHED)
            else:
                # The retry already started this build. Selecting it again can undo
                # a later checkout's selection.
                environment, answered = resumed, {}
            environment, answered = self._attach(
                environment,
                answered,
                inputs,
                root,
                exchange,
                poll_seconds,
                confirm_ready=resumed is not None,
            )
            # Attached only if the project still is what was keyed and answered: a
            # file answered from its commit holds while that commit does; any other
            # answered file must still be as it was read.
            if read(root).digest != inputs.digest:
                # Another configuration: its own files, read afresh.
                pinned = None
                exchange.restart()
                continue
            exchange.changed(root, answered)
            # Ready, but only within the deadline: checking took time too.
            exchange.check()
            observations = {path: value[0] for path, value in exchange.given.items()}
            observations.update(answered)
            selected = environment.get("observed_paths")
            if isinstance(selected, list):
                # Only what the selected set's build read stays out of source sync; other ready
                # sets' reads were answered only to choose between them. A service
                # that does not name them keeps every answer out of source sync.
                observations = {
                    path: answer for path, answer in observations.items() if path in selected
                }
            commits = dict(exchange.committed)
            for path, (_, commit, _) in exchange.given.items():
                if commit is None:
                    commits.pop(path, None)
                else:
                    commits[path] = commit
            return {
                **environment,
                "inputs_sha256": inputs.digest,
                # A Lake project, as the inputs connected were read: it has a base.
                "lake": not inputs.plain,
                "inputs": {} if inputs.plain else inputs.parts,
                # The path trees the environment was built with, whose files are its.
                "path_trees": [tree["dir"] for tree in inputs.request.get("path_trees", ())],
                "input_observations": answer_fingerprints(
                    root, observations, commits, exchange.project
                ),
            }

    def _attach(
        self,
        environment: dict[str, Any],
        answered: dict[str, Any],
        inputs: ProjectInputs,
        root: str | Path,
        exchange: _Exchange,
        poll_seconds: float,
        *,
        confirm_ready: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Wait for the build, answering its reads, then replay until attached."""
        while True:
            while environment.get("state") == "building":
                # Whoever answers its reads, a build this waits on may be shared.
                confirm_ready = True
                if environment.get("phase") != "retiring":
                    # A cancel that cleanup still ends came before this connect.
                    exchange.watched.add(
                        (environment.get("environment_id"), environment.get("attempt_id"))
                    )
                exchange.report(environment)
                exchange.check()
                if environment.get("input_requests"):
                    # The build reads files outside the project: this project's own.
                    environment = self._answer_or_reread(environment, root, exchange)
                    continue
                environment = self._poll_environment(environment, exchange, poll_seconds)
            if environment.get("state") != "ready":
                # With what was submitted: a retry is of these inputs only.
                raise EnvironmentBuildError({**environment, "inputs_sha256": inputs.digest})
            exchange.ready = True
            if not confirm_ready:
                return environment, answered
            # What this connect told the build must still hold, before a replay could
            # start another build from changed files.
            exchange.changed(root, {})
            # A build shared with other waiters may have read other copies of those
            # files: attach only to a set whose reads this project's files agree with.
            if inputs.request.get("base_action") == "new":
                # Another checkout may have selected a different base while we waited.
                # Verify this build's recorded reads without selecting it a second time.
                expected = environment["environment_id"]
                confirm = replace(
                    inputs,
                    request={
                        **inputs.request,
                        "base_action": "reuse",
                        "confirm_environment_id": expected,
                    },
                )
                try:
                    checked, answers = self._submit(confirm, root, exchange)
                except LeanWarpCloudError as error:
                    if error.code != "base.changed":
                        raise
                    # A build another checkout shared, which read those files otherwise.
                    changed = _shown(error.details.get("changed", ()), error.details)
                    message = (
                        f"the new base was built, but its build read {changed} other than "
                        "this folder has them, so no workspace was created. Make them agree "
                        "and connect again"
                    )
                    raise reworded(error, message) from None
                if checked.get("environment_id") != expected or checked.get("state") != "ready":
                    raise LeanWarpCloudError(
                        502, "invalid_response", "expected the confirmed build"
                    )
                return checked, answers
            environment, answered = self._submit(inputs, root, exchange)
            confirm_ready = False

    def toolchain_environment(self, lean_toolchain: str | None = None) -> dict[str, Any]:
        """The ready environment plain Lean files run in: the toolchain's ready-built
        Mathlib, by default on the newest served stable Lean version that has one."""
        chosen = lean_toolchain or self._default_toolchain()
        if chosen is None:
            raise LeanWarpCloudError(
                503, "unsupported_toolchain", "no served stable Lean version has Mathlib ready"
            )
        environment = self.submit_environment(
            ProjectInputs(request={"lean_toolchain": chosen}, blobs={})
        )
        if environment.get("state") != "ready":
            raise EnvironmentBuildError(environment)
        return environment

    def _default_toolchain(self, *, mathlib: bool = True) -> str | None:
        """The newest served stable Lean version, for plain Lean files."""
        return newest_toolchain(listed_toolchains(self.versions(), require_mathlib=mathlib))

    def create_workspace_for_project(
        self,
        root: str | Path,
        *,
        resource_profile: str | None = None,
        max_resource_profile: str | None = None,
        max_spend_microusd: int | None = None,
        idempotency_key: str | None = None,
        libraries: Sequence[str] = (),
        base: str = DEFAULT_BASE,
        base_action: BaseAction = "first",
    ) -> dict[str, Any]:
        """Create a workspace in the project's own environment, waiting for it: never
        once another folder, or another lakefile, is at the project's path."""
        validate_spending_cap(max_spend_microusd)
        root = Path(root).absolute()
        project = lake_root(root)
        pin = (Pin.of(root, lake=False) if project is None else Pin.at(project)).via(root)
        environment = self.connect_environment(
            root,
            libraries=libraries,
            base=base,
            base_action=base_action,
            lake=pin,
            new_workspace=True,
        )

        # Every attempt, the first included, checks the folder and where the
        # caller's path leads.
        with self.attempts_checked(pin.check):
            return self.create_workspace(
                str(environment["environment_id"]),
                resource_profile=resource_profile,
                max_resource_profile=max_resource_profile,
                max_spend_microusd=max_spend_microusd,
                idempotency_key=idempotency_key,
            )

    def create_workspace(
        self,
        environment_id: str,
        *,
        resource_profile: str | None = None,
        max_resource_profile: str | None = None,
        max_spend_microusd: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a workspace without compute in a ready environment, optionally
        capped in exact microdollars.

        The limit covers total spending plus reserved credit; None means no limit.
        """
        # Omitted profiles use the service's default. Null means no limit.
        validate_spending_cap(max_spend_microusd)
        body: dict[str, Any] = {
            "environment_id": environment_id,
            "max_spend_microusd": max_spend_microusd,
        }
        if resource_profile is not None:
            body["resource_profile"] = resource_profile
        if max_resource_profile is not None:
            body["max_resource_profile"] = max_resource_profile
        return self._request(
            "POST",
            "workspaces",
            body=body,
            idempotency_key=idempotency_key or uuid4().hex,
        )

    def workspaces(self) -> dict[str, Any]:
        return self._request("GET", "workspaces")

    def workspace(
        self,
        workspace_id: str,
        *,
        check_inputs: bool = False,
        capacity_note: bool = False,
        deadline: float | None = None,
        retry: bool | None = None,
    ) -> dict[str, Any]:
        """The workspace; with ``check_inputs`` what a strict check here reads, and with
        ``capacity_note`` a warning when its project's libraries are so large that checks
        that run at the same time may take longer than usual. ``deadline`` and ``retry``
        are as for every request (see ``_request``)."""
        asked = {"check_inputs": check_inputs, "capacity_note": capacity_note}
        query = urlencode({name: "true" for name, wanted in asked.items() if wanted})
        path = f"workspaces/{_segment(workspace_id)}" + (f"?{query}" if query else "")
        return self._request("GET", path, deadline=deadline, retry=retry)

    def workspace_files(self, workspace_id: str) -> dict[str, Any]:
        """The workspace's committed revision and each file's SHA-256, without contents."""
        return self._request("GET", f"workspaces/{_segment(workspace_id)}/files")

    def operations(
        self, workspace_id: str, *, limit: int = MAX_OPERATION_PAGE, cursor: str | None = None
    ) -> dict[str, Any]:
        """One page of a workspace's operations with their results, newest first.

        Pass the page's ``next_cursor`` to read the next, older page; it is None
        after the last one. A page may hold fewer than ``limit`` operations.
        """
        if isinstance(limit, bool) or not 1 <= limit <= MAX_OPERATION_PAGE:
            raise UsageError(f"limit must be between 1 and {MAX_OPERATION_PAGE}")
        query = {"limit": limit} | ({"cursor": cursor} if cursor is not None else {})
        path = f"workspaces/{_segment(workspace_id)}/operations?{urlencode(query)}"
        return self._request("GET", path)

    def workspace_usage(
        self, workspace_id: str, *, deadline: float | None = None, retry: bool | None = None
    ) -> dict[str, Any]:
        """Each history cap with its current use; finished work makes room after an hour
        (a day for a batch). ``deadline`` and ``retry`` are as for every request (see
        ``_request``)."""
        return self._request(
            "GET", f"workspaces/{_segment(workspace_id)}/usage", deadline=deadline, retry=retry
        )

    def sync_files(
        self,
        workspace_id: str,
        *,
        expected_revision: int,
        files: Mapping[str, str],
        delete_paths: Sequence[str] = (),
        restore_paths: Sequence[str] = (),
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Change a workspace's files. Over a base, ``delete_paths`` are base files the
        project no longer has, and ``restore_paths`` go back to the base: they are no
        change any more. No path is in two of them."""
        body = {
            "expected_revision": expected_revision,
            **_source_changes(files, delete_paths, restore_paths),
        }
        return self._request(
            "PUT",
            f"workspaces/{_segment(workspace_id)}/files",
            body=body,
            idempotency_key=idempotency_key or uuid4().hex,
        )

    def submit(
        self,
        workspace_id: str,
        kind: str,
        *,
        expected_revision: int,
        payload: Mapping[str, Any],
        resource_profile: str | None = None,
        timeout_seconds: int | None = None,
        retention: Retention | None = None,
        idempotency_key: str | None = None,
        deadline: float | None = None,
        _stop_deadline: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "kind": kind,
            "expected_revision": expected_revision,
            "payload": dict(payload),
        }
        if resource_profile is not None:
            body["resource_profile"] = resource_profile
        if timeout_seconds is not None:
            if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 1800:
                raise UsageError("timeout_seconds must be an integer between 1 and 1800")
            body["timeout_seconds"] = timeout_seconds
        _set_retention(body, retention)
        return self._request(
            "POST",
            f"workspaces/{_segment(workspace_id)}/operations",
            body=body,
            idempotency_key=idempotency_key or uuid4().hex,
            deadline=deadline,
            stop_deadline=_stop_deadline,
        )

    def run(
        self,
        workspace_id: str,
        kind: str,
        *,
        expected_revision: int,
        payload: Mapping[str, Any],
        files: Mapping[str, str] | None = None,
        delete_paths: Sequence[str] = (),
        restore_paths: Sequence[str] = (),
        resource_profile: str | None = None,
        timeout_seconds: int | None = None,
        retention: Retention | None = None,
        idempotency_key: str | None = None,
        deadline: float | None = None,
        wait_seconds: float = 0,
        _retry: bool | None = None,
        _stop_deadline: float | None = None,
    ) -> dict[str, Any]:
        """Upload changed sources and submit an operation on the revision they create.

        One request in place of ``sync_files`` and then ``submit``. The response is
        ``{"workspace_id", "revision", "operation"}``. With ``wait_seconds`` (at most
        20), the server holds it until the operation ends, as ``operation`` does.
        ``_retry`` is as `_request` takes it.
        """
        if not 0 <= wait_seconds <= MAX_SERVER_WAIT_SECONDS:
            raise UsageError(f"wait_seconds must be between 0 and {MAX_SERVER_WAIT_SECONDS:g}")
        body: dict[str, Any] = {
            "kind": kind,
            "expected_revision": expected_revision,
            "payload": dict(payload),
            **_source_changes(files or {}, delete_paths, restore_paths),
        }
        if resource_profile is not None:
            body["resource_profile"] = resource_profile
        if timeout_seconds is not None:
            if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 1800:
                raise UsageError("timeout_seconds must be an integer between 1 and 1800")
            body["timeout_seconds"] = timeout_seconds
        _set_retention(body, retention)
        path = f"workspaces/{_segment(workspace_id)}/run"
        if wait_seconds > 0:
            path += f"?wait_seconds={wait_seconds:.3f}"
        return self._request(
            "POST",
            path,
            body=body,
            idempotency_key=idempotency_key or uuid4().hex,
            deadline=deadline,
            hold_seconds=wait_seconds,
            retry=_retry,
            stop_deadline=_stop_deadline,
        )

    def _held_submission(
        self,
        held: Callable[[], dict[str, Any]],
        unheld: Callable[[], dict[str, Any]],
        before_resend: Callable[[], None],
    ) -> dict[str, Any]:
        """A submission the server holds until its operation ends (``held``, sent once),
        or else the same request, with the same key, without the hold (``unheld``).

        The same key names the same operation, so the resend never pays twice. It is
        sent at once after a refusal to hold, such as a 503, or a
        failure on the way, ``before_resend`` first when the held one may have
        reached the service. A held request cut short there, by a timeout or a
        gateway's 502 or 504, is never sent with a hold again: no later submission of
        this client asks for one. Without the hold, a submission is resent as any is.
        """
        if not self._holds_submissions:
            return unheld()
        try:
            return held()
        except LeanWarpTransportError as failure:
            if not failure.retryable:
                # A proxy's refusal: the same request without the hold meets it too.
                raise
            # Whether the held request may have taken effect.
            reached = not isinstance(failure.__cause__, _NOT_SENT)
            cut = failure.timed_out and reached
        except LeanWarpCloudError as error:
            if not error.retryable:
                raise
            reached = error.code not in UNREAD_CODES
            cut = error.status in {502, 504}
        if cut:
            self._holds_submissions = False
        if reached:
            before_resend()
        try:
            return unheld()
        except LeanWarpCloudError as error:
            error.resent = error.resent or reached
            raise

    def operation(
        self, operation_id: str, *, deadline: float | None = None, wait_seconds: float = 0
    ) -> dict[str, Any]:
        """Read an operation; ``deadline`` (``time.monotonic()``) bounds the whole read.

        With ``wait_seconds`` (at most 20), the server holds the read until the
        operation ends or that many seconds pass, instead of answering at once.
        """
        if not 0 <= wait_seconds <= MAX_SERVER_WAIT_SECONDS:
            raise UsageError(f"wait_seconds must be between 0 and {MAX_SERVER_WAIT_SECONDS:g}")
        return self._read_operation(operation_id, deadline, wait_seconds)

    def _read_operation(
        self,
        operation_id: str,
        deadline: float | None,
        wait_seconds: float,
        *,
        retry: bool | None = None,
    ) -> dict[str, Any]:
        path = f"operations/{_segment(operation_id)}"
        if wait_seconds > 0:
            path += f"?wait_seconds={wait_seconds:.3f}"
        result = self._request(
            "GET", path, deadline=deadline, hold_seconds=wait_seconds, retry=retry
        )
        if result.get("operation_id") != operation_id:
            raise LeanWarpCloudError(502, "invalid_response", "operation identity does not match")
        return result

    def wait_operations(
        self,
        operation_ids: Sequence[str],
        *,
        wait_seconds: float = 0,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """Read up to 100 operations in one request.

        With ``wait_seconds`` (at most 20), the server answers as soon as any of them
        ends. The response is ``{"operations": [...], "unread": [...]}``: pending ones
        without results, finished ones in full, and in ``unread`` the IDs of finished
        ones left out to keep the response small; read each with ``operation``.
        """
        if not 1 <= len(operation_ids) <= MAX_WAITED_OPERATIONS or any(
            not isinstance(item, str) or "," in item for item in operation_ids
        ):
            raise UsageError(f"name 1 to {MAX_WAITED_OPERATIONS} operation IDs")
        if not 0 <= wait_seconds <= MAX_SERVER_WAIT_SECONDS:
            raise UsageError(f"wait_seconds must be between 0 and {MAX_SERVER_WAIT_SECONDS:g}")
        path = "operations?ids=" + ",".join(_segment(item) for item in operation_ids)
        if wait_seconds > 0:
            path += f"&wait_seconds={wait_seconds:.3f}"
        result = self._request("GET", path, deadline=deadline, hold_seconds=wait_seconds)
        if not isinstance(result.get("operations"), list) or not isinstance(
            result.get("unread"), list
        ):
            raise LeanWarpCloudError(502, "invalid_response", "expected operations and unread")
        return result

    def check(
        self,
        workspace_id: str,
        file: str,
        *,
        expected_revision: int,
        strict: bool = True,
        through: Literal["edit"] | int | None = None,
        timeout: int | None = None,
        retention: Retention | None = None,
        idempotency_key: str | None = None,
        recheck_libraries: bool = False,
    ) -> dict[str, Any]:
        """Check a file: strictly, or as a draft with ``strict=False``.

        A draft with ``through`` stops after one command: ``"edit"``, the one holding
        the last change, or the last one on a line. Unless that is the file's last command,
        its result is ``partial``, never a success, and ``coverage`` says what it covers.
        ``timeout`` is the seconds of Lean's own work the file may take (1 to 300, 60 by
        default). A strict ``ok`` whose imports reach libraries the environment built
        took them as built and names them in ``trusted_packages``;
        `outcome.trusted_libraries` says so in one line. ``recheck_libraries`` re-checks
        what the file uses of them with Lean's kernel instead: in seconds for most proofs,
        over a minute for very deep ones over the environment's own Mathlib.
        """
        payload: dict[str, Any] = {
            "file": file,
            "strict": strict,
            **recheck_field(recheck_libraries),
        }
        if through is not None:
            payload["through"] = through
        if timeout is not None:
            payload["timeout"] = timeout
        return self.submit(
            workspace_id,
            "check",
            expected_revision=expected_revision,
            payload=payload,
            retention=retention,
            idempotency_key=idempotency_key,
        )

    def inspect(
        self,
        workspace_id: str,
        file: str,
        *,
        expected_revision: int,
        line: int,
        column: int,
        retention: Retention | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self.submit(
            workspace_id,
            "inspect",
            expected_revision=expected_revision,
            payload={"file": file, "line": line, "column": column},
            retention=retention,
            idempotency_key=idempotency_key,
        )

    def try_tactics(
        self,
        workspace_id: str,
        file: str,
        *,
        expected_revision: int,
        line: int,
        column: int,
        tactics: list[str],
        timeout_ms: int = 30_000,
        goals: bool = False,
        retention: Retention | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Try tactics at a hole. With ``goals``, each row says by its ``state`` what a
        check of the edited command would, and gives the ``goals`` the tactic leaves."""
        return self.submit(
            workspace_id,
            "try_tactics",
            expected_revision=expected_revision,
            payload={
                "file": file,
                "line": line,
                "column": column,
                "tactics": tactics,
                "timeout_ms": timeout_ms,
                **({"goals": True} if goals else {}),
            },
            retention=retention,
            idempotency_key=idempotency_key,
        )

    def verify_target(
        self,
        workspace_id: str,
        file: str,
        *,
        expected_revision: int,
        candidate_declaration: str | None = None,
        target_statement: str | None = None,
        target_context: str = "",
        targets: Sequence[Mapping[str, str]] | None = None,
        against: str | None = None,
        theorems: Sequence[str] | None = None,
        stop_at_first_rejection: bool = False,
        execution_mode: Literal["reusable", "fresh"] = "reusable",
        timeout: int = 300,
        resource_profile: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Verify theorems of a file against statements it cannot change.

        One: ``candidate_declaration`` against ``target_statement``. Up to 256 in one
        pass over the file: ``targets``, each ``{"declaration": …, "statement": …}``. Both
        read the statements in ``target_context``. Or ``against``, a challenge: another
        file of the workspace that states each theorem with ``sorry`` for its proof. Every
        one it leaves unproved is checked, or only those named in ``theorems``.

        A result of many has ``counts`` and each theorem's own answer in ``targets``, and
        is ``ok`` only when all are ``verified``. ``stop_at_first_rejection`` leaves the
        theorems after a rejected one unchecked. ``timeout`` is for all of them together.
        """
        if isinstance(theorems, (str, bytes)):
            raise UsageError("theorems must be a list of theorem names, not one string")
        given = {
            "candidate_declaration": candidate_declaration,
            "target_statement": target_statement,
            "targets": None if targets is None else [dict(target) for target in targets],
            "against": against,
            "theorems": None if theorems is None else list(theorems),
            "stop_at_first_rejection": stop_at_first_rejection or None,
        }
        return self.submit(
            workspace_id,
            "verify_target",
            expected_revision=expected_revision,
            payload={
                "file": file,
                **{name: value for name, value in given.items() if value is not None},
                "target_context": target_context,
                "execution_mode": execution_mode,
                "timeout": timeout,
            },
            resource_profile=resource_profile,
            idempotency_key=idempotency_key,
        )

    def suggest(
        self,
        workspace_id: str,
        file: str,
        *,
        expected_revision: int,
        line: int,
        column: int,
        tactics: list[str] | None = None,
        timeout_ms: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Close the hole at a position with a freshly rechecked patch.

        Apply the patch with ``leanwarp_cloud.edits.edited_source`` or, for a local
        project, ``ProjectSession.apply``; it binds to the exact source it read.

        Without tactics, LeanWarp tries its own list. Without timeout_ms, each
        tactic gets 5 seconds; exact?, apply? and rw? get 30. A ``not_closed``
        result's ``timed_out_tactics`` may still close the hole: try them again with a
        longer timeout_ms, at most 60000.
        """
        payload: dict[str, Any] = {"file": file, "line": line, "column": column}
        if tactics is not None:
            payload["tactics"] = tactics
        if timeout_ms is not None:
            payload["timeout_ms"] = timeout_ms
        return self.submit(
            workspace_id,
            "suggest",
            expected_revision=expected_revision,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def holes(
        self,
        workspace_id: str,
        file: str,
        *,
        expected_revision: int,
        goals: bool = True,
        at: list[dict[str, int]] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """List every `sorry` and `?_`, with goals for the first 16; or with ``at`` (1 to
        8 ``{"line", "column"}``), only the holes there, each with its goals."""
        payload: dict[str, Any] = {"file": file, "goals": goals}
        if at is not None:
            payload["at"] = at
        return self.submit(
            workspace_id,
            "holes",
            expected_revision=expected_revision,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def proof_states(
        self,
        workspace_id: str,
        file: str,
        *,
        expected_revision: int,
        cursor: int = 0,
        max_bytes: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """One page of every tactic Lean ran in the file, with its goals before and after.

        Rows come in command order, each tactic before those nested in it, with its
        ``source_range``, ``occurrence`` (a tactic run once per goal repeats its
        range) and ``before`` and ``after`` states naming entries of the page's
        ``states``. Pass ``next_cursor`` as ``cursor`` for the next page; it is
        None after the last. ``max_bytes`` bounds the page (4096 to 524288, 262144
        by default).
        """
        payload: dict[str, Any] = {"file": file, "cursor": cursor}
        if max_bytes is not None:
            payload["max_bytes"] = max_bytes
        return self.submit(
            workspace_id,
            "proof_states",
            expected_revision=expected_revision,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def extract_decls(
        self,
        workspace_id: str,
        file: str,
        *,
        expected_revision: int,
        names: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """The declarations a file adds, with types and dependencies.

        ``names`` (1 to 32) lists only those declarations, each with
        ``dependency_evidence``: how it uses each dependency and the module that
        provides it. ``axiom_audits`` then gives the axioms behind each name, or
        ``status`` ``unavailable`` with a ``reason``, which says nothing about axioms.
        Neither is a verdict: use a strict check or `verify_target`.
        """
        payload: dict[str, Any] = {"file": file}
        if names is not None:
            payload["names"] = names
        return self.submit(
            workspace_id,
            "extract_decls",
            expected_revision=expected_revision,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def sorry2lemma(
        self,
        workspace_id: str,
        file: str,
        *,
        expected_revision: int,
        max_extractions: int = 64,
        name_prefix: str | None = None,
        strict_final_check: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Lift each `sorry` into a named obligation; the file is not changed.

        ``operation_timed_out`` says the operation's time ran out, perhaps only in the
        last check. Targets not tried are ``skipped``; a target that time stopped says
        what ran out in ``timed_out``: ``file`` or ``operation``. ``status`` is
        ``extracted`` only if ``final_check`` and, if requested, ``strict_final_check``
        each ended ``ok``, ``error`` or ``rejected``; if one did not and at least one
        target was extracted, it is ``partial``.
        ``targets_omitted`` counts skipped entries left out of a result too large to
        return; ``skipped`` still counts all. ``timed_out`` on the result itself is
        ``file``: one check of the whole file took too long, so no targets were found.
        That, or ``operation_timed_out`` with no target tried, is no answer: not decided.
        """
        payload: dict[str, Any] = {
            "file": file,
            "max_extractions": max_extractions,
            "strict_final_check": strict_final_check,
        }
        if name_prefix is not None:
            payload["name_prefix"] = name_prefix
        return self.submit(
            workspace_id,
            "sorry2lemma",
            expected_revision=expected_revision,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def have2lemma(
        self,
        workspace_id: str,
        file: str,
        *,
        expected_revision: int,
        max_extractions: int = 64,
        name_prefix: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Lift each named `have` into its own lemma; the file is not changed.

        ``operation_timed_out`` says the operation's time ran out; with reason
        ``recheck_incomplete``, in LeanWarp's audit. Targets not tried are ``skipped``;
        a target that time stopped says what ran out in ``timed_out``: ``file`` or
        ``operation``.
        ``targets_omitted`` counts skipped entries left out of a result too large to
        return; ``skipped`` still counts all. ``timed_out`` on the result itself is
        ``file``: one check of the whole file took too long, so no targets were found.
        That, or ``operation_timed_out`` with no target tried, is no answer: not decided.
        """
        payload: dict[str, Any] = {"file": file, "max_extractions": max_extractions}
        if name_prefix is not None:
            payload["name_prefix"] = name_prefix
        return self.submit(
            workspace_id,
            "have2lemma",
            expected_revision=expected_revision,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def simplify_proofs(
        self,
        workspace_id: str,
        file: str,
        *,
        expected_revision: int,
        tactics: list[str] | None = None,
        timeout_ms: int | None = None,
        max_simplifications: int = 16,
        min_reduction_bytes: int = 1,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Replace theorem proofs with shorter ones that still check; the file is not changed.

        ``timeout_ms`` bounds each attempt's time on the theorem it changes; without
        it, each gets its tactic's own budget. ``operation_timed_out`` says the operation's
        time ran out; with reason ``recheck_incomplete``, in LeanWarp's audit.
        ``targets_omitted`` counts skipped entries left out of a result too large to
        return; ``skipped`` still counts all. ``timed_out`` on the result itself is
        ``file``: one check of the whole file took too long, so no targets were found.
        That, or ``operation_timed_out`` with no target tried, is no answer: not decided.
        """
        payload: dict[str, Any] = {
            "file": file,
            "max_simplifications": max_simplifications,
            "min_reduction_bytes": min_reduction_bytes,
        }
        if timeout_ms is not None:
            payload["timeout_ms"] = timeout_ms
        if tactics is not None:
            payload["tactics"] = tactics
        return self.submit(
            workspace_id,
            "simplify_proofs",
            expected_revision=expected_revision,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def repair_proofs(
        self,
        workspace_id: str,
        file: str,
        *,
        expected_revision: int,
        tactics: list[str] | None = None,
        timeout_ms: int | None = None,
        max_repairs: int = 16,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Try to repair `sorry` holes within the limits. Leaves the local file unchanged.

        ``timeout_ms`` bounds each attempt's time on the theorem it changes; without
        it, each gets its tactic's own budget. ``operation_timed_out`` says the operation's
        time ran out; with reason ``recheck_incomplete``, in LeanWarp's audit.
        ``targets_omitted`` counts skipped entries left out of a result too large to
        return; ``skipped`` still counts all. ``failed`` with ``operation_timed_out``
        and no target tried is no answer: not decided.
        """
        payload: dict[str, Any] = {"file": file, "max_repairs": max_repairs}
        if timeout_ms is not None:
            payload["timeout_ms"] = timeout_ms
        if tactics is not None:
            payload["tactics"] = tactics
        return self.submit(
            workspace_id,
            "repair_proofs",
            expected_revision=expected_revision,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    def check_files(
        self,
        workspace_id: str,
        files: list[str],
        *,
        expected_revision: int,
        strict: bool = True,
        timeout: int | None = None,
        timeout_seconds: int | None = None,
        idempotency_key: str | None = None,
        recheck_libraries: bool = False,
    ) -> dict[str, Any]:
        """Check up to 64 files in one operation; timeout bounds each file in seconds.
        ``recheck_libraries`` as for `check`.

        Without timeout each file has 60 seconds. A timeout must fit the
        operation's budget for its files (timeout_seconds less 31, at most 300).
        """
        if not 1 <= len(files) <= MAX_BATCH_FILES:
            raise UsageError(f"check_files takes 1 to {MAX_BATCH_FILES} files")
        payload: dict[str, Any] = {
            "files": list(files),
            "strict": strict,
            **recheck_field(recheck_libraries),
        }
        if timeout is not None:
            payload["timeout"] = timeout
        return self.submit(
            workspace_id,
            "check_files",
            expected_revision=expected_revision,
            payload=payload,
            timeout_seconds=timeout_seconds,
            idempotency_key=idempotency_key,
        )

    def verify_batch(
        self,
        workspace_id: str,
        codes: list[dict[str, Any]],
        *,
        expected_revision: int,
        strict: bool = True,
        timeout: int | None = None,
        timeout_seconds: int | None = None,
        idempotency_key: str | None = None,
        deadline: float | None = None,
        recheck_libraries: bool = False,
    ) -> dict[str, Any]:
        """Check up to 64 inline proofs in the workspace's environment in one operation.

        Each code is ``{"custom_id": ..., "proof": ...}`` with a unique custom_id.
        Proofs may import the environment's packages, such as Mathlib, but not the
        workspace's own modules. timeout bounds each proof in seconds: 60 without
        one, and at most the operation's budget for its proofs (timeout_seconds
        less 31, at most 300).

        A code may add ``"target": {"context": ..., "statement": ..., "declaration":
        ...}``: the proof must then prove that statement, checked by the checker,
        and an accepted entry carries its ``receipt`` (strict only). Without one, a
        strict ``ok`` means the source compiles, its declarations pass the kernel and
        it uses no extra axioms, and a draft one only that Lean found no errors; not
        that it proves what you meant. ``recheck_libraries`` as for `check`, for the
        codes without a target: one with a target re-checks what it uses already.
        """
        if not 1 <= len(codes) <= MAX_BATCH_PROOFS:
            raise UsageError(f"verify_batch takes 1 to {MAX_BATCH_PROOFS} proofs")
        return self.submit(
            workspace_id,
            "verify_batch",
            expected_revision=expected_revision,
            payload=batch_payload(
                codes, strict=strict, timeout=timeout, recheck_libraries=recheck_libraries
            ),
            timeout_seconds=timeout_seconds,
            idempotency_key=idempotency_key,
            deadline=deadline,
        )

    def verify_many(self, items: Iterable[Mapping[str, Any]], **options: Any) -> dict[str, Any]:
        """Verify many proofs against their statements, streamed to a JSONL file and
        resumable; see `leanwarp_cloud.bulk.verify_many` for the options."""
        from .bulk import verify_many

        return verify_many(self, items, **options)

    def wait(
        self, operation_id: str, *, timeout: float = 300, poll_interval: float = 1
    ) -> dict[str, Any]:
        """Wait until the operation is terminal or ``timeout`` seconds pass.

        Returns only a terminal operation. Raises ``OperationTimeout`` only once
        ``timeout`` has passed, or a definitive error such as not found or
        unauthorized, whose ``operation`` is then the last read of it still
        running, if any. Anything transient is a missed poll: the operation keeps
        running on the service whether or not this client can read it.

        A refusal the API did not send, without its error envelope, is a missed
        poll too, such as a proxy's 403; a 401, 403 or 404 the API sent is final.

        Each read asks the server to hold it until the operation ends, so a
        result arrives as soon as it exists. An API that answers at once is
        polled every ``poll_interval`` seconds instead. Every read and network
        wait shares the same deadline. Platform DNS and caller-injected
        transports retain their own timeout behavior (see ``_request``).
        """
        if timeout <= 0 or poll_interval <= 0:
            raise UsageError("timeout and poll_interval must be positive")
        deadline = time.monotonic() + timeout
        operation: dict[str, Any] | None = None
        use_held_reads = True
        missed = 0
        while True:
            started = time.monotonic()
            # Hold at most half the remaining time, so a stalled connection
            # still leaves room to retry, and leave time for the response.
            hold = min(
                MAX_SERVER_WAIT_SECONDS, max(0.0, (deadline - started) / 2 - _RESPONSE_MARGIN)
            )
            if not use_held_reads:
                hold = 0
            held = False
            delay = poll_interval
            try:
                operation = self._read_operation(operation_id, deadline, hold, retry=False)
            except LeanWarpTransportError as failure:
                if not failure.retryable:
                    # A proxy's refusal: polling again meets it again.
                    raise
                # Some proxies end held reads before the API does; poll from then on.
                use_held_reads = use_held_reads and not failure.timed_out
                missed += 1
                delay = max(poll_interval, _retry_delay(None, missed - 1))
            except LeanWarpCloudError as error:
                if not (error.retryable or error.status == 500 or error.code == _NO_ENVELOPE):
                    error.operation = operation
                    raise
                # A gateway that cannot hold reads answers 502 or 504; a busy
                # service answers 429 or 503 and polling faster would only add load.
                use_held_reads = use_held_reads and error.status not in {502, 504}
                missed += 1
                delay = max(poll_interval, _retry_delay(error.retry_after, missed - 1))
            else:
                if operation.get("state") in {"completed", "failed", "cancelled"}:
                    return operation
                missed = 0
                held = hold > 0 and time.monotonic() - started >= min(hold, poll_interval)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OperationTimeout(operation_id, operation)
            if not held:
                time.sleep(min(delay, remaining))

    def feedback(
        self,
        kind: FeedbackKind,
        summary: str,
        *,
        details: str = "",
        severity: FeedbackSeverity = "minor",
        workspace_id: str | None = None,
        operation_id: str | None = None,
        idempotency_key: str | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """Send the LeanWarp team a report about LeanWarp itself; free, and starts no compute.

        A workspace or operation the account does not hold is dropped, not refused.
        Returns ``feedback_id``, ``duplicate`` and ``occurrences``. Sent once: a
        failed report is not retried, so it never delays the caller's work.
        """
        if kind not in FEEDBACK_KINDS or severity not in FEEDBACK_SEVERITIES:
            raise UsageError("unknown feedback kind or severity")
        return self._request(
            "POST",
            "feedback",
            body={
                "kind": kind,
                "summary": summary,
                "details": details,
                "severity": severity,
                "workspace_id": workspace_id,
                "operation_id": operation_id,
            },
            idempotency_key=idempotency_key or uuid4().hex,
            deadline=deadline,
            retry=False,
        )

    def cancel(self, operation_id: str, *, deadline: float | None = None) -> dict[str, Any]:
        """Ask to cancel. Asking again changes nothing, so a failed attempt is resent."""
        return self._request(
            "POST", f"operations/{_segment(operation_id)}/cancel", deadline=deadline, retry=True
        )

    def stop(
        self,
        workspace_id: str,
        *,
        generation: int | None = None,
        require_idle: bool = False,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """End billing for this generation. GET the workspace to follow cleanup.

        Pass the generation from a prior response to retry that close safely
        across restarts. An unqualified stop acts on the current generation. Set
        require_idle to check for active operations even when replaying a close.
        """
        path = f"workspaces/{_segment(workspace_id)}/stop"
        query: dict[str, str] = {}
        if generation is not None:
            if type(generation) is not int or not 0 <= generation < 2**63:
                raise UsageError("generation must be a nonnegative 64-bit integer")
            query["generation"] = str(generation)
        if require_idle:
            query["require_idle"] = "true"
        if query:
            path += "?" + urlencode(query)
        return self._request("POST", path, deadline=deadline, retry=generation is not None)

    def delete_operation(self, operation_id: str, *, deadline: float | None = None) -> None:
        """Delete a finished operation's stored request and result now, to free the
        account's storage. Deleting again succeeds, so a failed attempt is resent.
        Resubmitting the request afterwards answers ``operation_expired``."""
        self._request(
            "DELETE", f"operations/{_segment(operation_id)}", deadline=deadline, retry=True
        )

    def delete(
        self,
        workspace_id: str,
        *,
        generation: int | None = None,
        revision: int | None = None,
        deadline: float | None = None,
    ) -> None:
        """Delete a workspace. A failed attempt is resent; finding it gone then is success.

        With ``generation`` or ``revision``, only while the workspace is still at them:
        one started, synced or given work since is kept, refused with
        ``workspace_changed``.
        """
        query: dict[str, str] = {}
        for name, value in (("generation", generation), ("revision", revision)):
            if value is not None:
                if type(value) is not int or not 0 <= value < 2**63:
                    raise UsageError(f"{name} must be a nonnegative 64-bit integer")
                query[name] = str(value)
        self._request(
            "DELETE",
            f"workspaces/{_segment(workspace_id)}" + (f"?{urlencode(query)}" if query else ""),
            deadline=deadline,
            retry=True,
            gone_is_done=True,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        raw: bytes | None = None,
        idempotency_key: str | None = None,
        deadline: float | None = None,
        hold_seconds: float = 0,
        retry: bool | None = None,
        gone_is_done: bool = False,
        slow_is_final: bool = False,
        stop_deadline: float | None = None,
    ) -> dict[str, Any]:
        """Send one request, resending it after a transient failure when that is safe.

        By default a read or a write with an idempotency key is resent; ``retry``
        overrides that for writes that are naturally idempotent or must go once.
        Every attempt sends the same bytes and key. With a ``deadline``
        (``time.monotonic()``), no attempt or backoff starts after it; without one,
        no resend starts after the retry window. Each attempt splits its remaining
        budget across connect, response and body reads (see ``_attempt_timeout``).
        ``hold_seconds`` is how long the server may deliberately delay its
        response; the read timeout allows for it. Reads and writes allow for the
        body's size on a slow line. With ``gone_is_done``, a 404 on
        a resend means an earlier attempt took effect and its response was lost.
        With ``slow_is_final``, a body that arrived too slowly is not sent again here.
        """
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        # One request identity always replays the same bytes, even if the caller
        # mutates a nested payload while a response is lost or a retry backs off.
        content = None
        if body is not None:
            try:
                content = json.dumps(
                    body, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                ).encode("utf-8")
            except UnicodeEncodeError as error:
                # A lone surrogate, as Python reads an argument or file name not in UTF-8.
                raise UsageError("a request holds text that is not valid UTF-8") from error
            except ValueError as error:
                raise UsageError(
                    "a request holds NaN or infinity, which JSON cannot carry"
                ) from error
            headers["Content-Type"] = "application/json"
        elif raw is not None:
            content = raw
            headers["Content-Type"] = "application/octet-stream"
        may_retry = (method == "GET" or idempotency_key is not None) if retry is None else retry
        retry_until = min(
            deadline if deadline is not None else time.monotonic() + self._retry_window,
            _CONNECT_DEADLINE.get(),
        )
        # A query can hold a page cursor; the log needs only the resource.
        resource = path.partition("?")[0]
        # How long the service may still be reading the body after it was sent here.
        body_seconds = min(len(content or b"") / _SLOWEST_BYTES_PER_SECOND, _LONGEST_BODY_SECONDS)
        # Whether an earlier attempt may have taken effect: every one except those that
        # never connected or that the service refused unread.
        sent = False
        stop_wait = 0.0
        for attempt in itertools.count():
            for owner, each in _ATTEMPT_CHECKS.get():
                if owner is self:
                    each()
            if attempt and method != "GET":
                # The innermost check this client installed, whatever other clients
                # installed since.
                check = next(
                    (item for owner, item in reversed(_RESEND_CHECK.get()) if owner is self),
                    None,
                )
                if check is not None:
                    check()
            started = time.monotonic()
            if (failed := _UPLOAD_FAILED.get()) is not None:
                # One of an upload's requests: none starts after another failed, or
                # once the deadline has passed, however long this waited to start.
                if failed.is_set():
                    raise futures.CancelledError
                if started >= _CONNECT_DEADLINE.get():
                    raise ConnectTimeout()
            if started >= _CONNECT_DEADLINE.get() and (attempt or not _BEFORE_FIRST.get()):
                # However long its checks took, nothing starts past a connect's
                # deadline: no resend, and no request after its first submission.
                raise ConnectTimeout()
            failure: LeanWarpCloudError | LeanWarpTransportError
            try:
                patience = self._timeout + body_seconds
                timeout = _attempt_timeout(
                    deadline, hold_seconds, default=self._timeout, patience=patience
                )
                io_deadline = deadline
                connect_deadline = _CONNECT_DEADLINE.get()
                if math.isfinite(connect_deadline) and (attempt or started < connect_deadline):
                    io_deadline = min(connect_deadline, deadline or math.inf)
                    if deadline is None:
                        left = max(0.0, io_deadline - started)
                        slow = min(patience, left)
                        timeout = httpx.Timeout(min(self._timeout, left), read=slow, write=slow)
                response = self._send(method, path, content, headers, timeout, io_deadline)
            except httpx.ProxyError as proxy_error:
                # The proxy answered and refused the tunnel, or asked for credentials
                # (407): nothing reached LeanWarp, and sending it again changes nothing.
                _log_attempt(method, resource, "proxy_refused", attempt, started)
                raise LeanWarpTransportError(
                    _PROXY_REFUSED,
                    code="proxy_refused",
                    retryable=False,
                    idempotency_key=idempotency_key,
                ) from proxy_error
            except httpx.TransportError as transport_error:
                _log_attempt(method, resource, "transport_error", attempt, started)
                sent = sent or not isinstance(transport_error, _NOT_SENT)
                message = (
                    "the request timed out"
                    if isinstance(transport_error, httpx.TimeoutException)
                    else "could not reach LeanWarp"
                )
                if sent and method == "POST" and resource.endswith(("/run", "/operations")):
                    message += (
                        ". The operation may already have run. Retry the same request with "
                        "the error's idempotency_key to retrieve it, then wait for it."
                    )
                failure = LeanWarpTransportError(
                    message,
                    timed_out=isinstance(transport_error, httpx.TimeoutException),
                    idempotency_key=idempotency_key,
                )
                failure.__cause__ = transport_error
                retry_after = None
            except LeanWarpCloudError as error:
                _log_attempt(method, resource, error.code, attempt, started)
                error.idempotency_key = idempotency_key
                error.resent = sent
                raise
            else:
                record_releases(response.headers, warn=self._interface == "python")
                _log_attempt(method, resource, response.status_code, attempt, started)
                if response.is_success:
                    try:
                        result = _decoded(response, idempotency_key)
                    except LeanWarpCloudError as error:
                        error.resent = sent
                        raise
                    # A run wraps the operation. A submission or file sync
                    # returns the receipt directly.
                    if stop_wait:
                        receipt = result.get("operation", result)
                        if isinstance(receipt, dict):
                            _note_stop_wait(receipt, round(stop_wait * 1000))
                    return result
                failure = _refusal(response, idempotency_key)
                failure.resent = sent
                sent = sent or failure.code not in UNREAD_CODES
                if gone_is_done and attempt > 0 and failure.code == "not_found":
                    return {}
                if not failure.retryable or (
                    slow_is_final and failure.code == "request_body_timeout"
                ):
                    raise failure
                retry_after = failure.retry_after
            # Time only backoff requested by a stopping worker. A held submission
            # can be resent immediately, and other refusals have their own delays.
            stopping = (
                isinstance(failure, LeanWarpCloudError)
                and failure.details.get("reason") == "worker_stopping"
            )
            # A longer inline wait extends MCP's retry window for a stopping
            # worker. Even a zero result wait keeps normal submission retries.
            until = retry_until
            if stopping and stop_deadline is not None and deadline is None:
                until = min(max(retry_until, stop_deadline), _CONNECT_DEADLINE.get())
            paused = time.monotonic() if stopping else None
            if (
                not may_retry
                or (self._retries is not None and attempt >= self._retries)
                or not _pause(_retry_delay(retry_after, attempt), until)
            ):
                if time.monotonic() >= _CONNECT_DEADLINE.get():
                    raise ConnectTimeout() from failure
                raise failure
            if paused is not None:
                stop_wait += time.monotonic() - paused
        raise AssertionError("unreachable: the attempts above never end")

    def _send(
        self,
        method: str,
        path: str,
        request_content: bytes | None,
        headers: Mapping[str, str],
        timeout: httpx.Timeout | None = None,
        deadline: float | None = None,
    ) -> httpx.Response:
        with self._client.stream(
            method,
            f"v1/leanwarp/{path}",
            content=request_content,
            headers=headers,
            extensions={"leanwarp_deadline": deadline},
            # httpx.USE_CLIENT_DEFAULT keeps the client's configured timeout.
            timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
        ) as response:
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise LeanWarpCloudError(
                    502, "invalid_encoding", "expected an uncompressed response"
                )
            content = bytearray()
            # Fixed-size chunks buffer small transport reads until the chunk is
            # full or EOF, hiding a trickling body from the deadline check.
            for chunk in response.iter_bytes():
                if deadline is not None and time.monotonic() >= deadline:
                    raise httpx.ReadTimeout("deadline reached", request=response.request)
                if len(content) + len(chunk) > _MAX_RESPONSE_BYTES:
                    raise LeanWarpCloudError(
                        502, "response_too_large", "response exceeds SDK limit"
                    )
                content.extend(chunk)
            return httpx.Response(
                response.status_code,
                headers=response.headers,
                content=bytes(content),
                request=response.request,
            )


def _attempt_timeout(
    deadline: float | None, hold_seconds: float, *, default: float, patience: float
) -> httpx.Timeout:
    """Limit each blocking network wait to a third of the remaining budget; without a
    deadline, the body and its response to ``patience``, and every other wait to ``default``.

    A read the server holds for ``hold_seconds`` may wait that long for its
    response, within the remaining budget. The default transport also clamps
    each network read (including headers) to the remaining deadline. Platform
    DNS and caller-injected transports retain their own blocking behavior; no
    background request survives expiry.
    """
    if deadline is None:
        held = hold_seconds + _RESPONSE_MARGIN if hold_seconds > 0 else 0
        return httpx.Timeout(default, read=max(patience, held), write=patience)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise httpx.TimeoutException("deadline reached")
    if hold_seconds <= 0:
        return httpx.Timeout(remaining / 3)
    return httpx.Timeout(remaining / 3, read=min(remaining, hold_seconds + _RESPONSE_MARGIN))


def _retry_delay(retry_after: float | None, attempt: int) -> float:
    """Seconds before the next attempt: the service's ``Retry-After``, or exponential backoff.

    Both are jittered, so processes that failed together do not retry together. A
    service's value is a floor and is never shortened.
    """
    if retry_after:
        return retry_after + random.uniform(0, min(1.0, retry_after / 4))  # noqa: S311
    # Saturate the exponent first: 2**attempt overflows a float long before a
    # long wait runs out, and every exponent past this one gives the cap anyway.
    ceiling = min(_BACKOFF_CAP_SECONDS, _BACKOFF_BASE_SECONDS * 2 ** min(attempt, 16))
    return random.uniform(ceiling / 2, ceiling)  # noqa: S311


def _pause(delay: float, until: float) -> bool:
    """Sleep before a retry, or return False when the retry cannot start in time."""
    if time.monotonic() + delay >= until:
        return False
    # A sleep that ran late starts nothing past the window either.
    return _wait(delay) and time.monotonic() < until


def _wait(delay: float) -> bool:
    """Sleep, or stop and return False once the upload this belongs to has failed."""
    failed = _UPLOAD_FAILED.get()
    if failed is None:
        time.sleep(delay)
        return True
    return not failed.wait(delay)


def _log_attempt(
    method: str, resource: str, outcome: int | str, attempt: int, started: float
) -> None:
    """One debug line per attempt. Never a key, token, source or proof."""
    _LOG.debug(
        "%s %s status=%s attempt=%d latency_ms=%d",
        method,
        resource,
        outcome,
        attempt + 1,
        (time.monotonic() - started) * 1000,
    )


_BASE_LOST = (
    "LeanWarp no longer holds this base's file list, and the project's files are no "
    "longer the base's. Connect from a checkout of the commit the base was built from, "
    f"or build a base from the files as they are: {new_base_choices()}"
)


class _NoMatch(ProjectError):
    """A confirmation found no ready environment matching these inputs."""


class _BaseLost(ProjectError):
    """The service lost a base's file list, and these inputs cannot send it."""


def _blob_sizes(inputs: ProjectInputs) -> dict[str, int]:
    """Every blob a connect with these inputs can send, by digest: its size."""
    sizes = {name: len(data) for name, data in inputs.blobs.items()}
    return sizes if inputs.base is None else {**inputs.base.sizes(), **sizes}


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _changed_since(failed: Mapping[str, Any], inputs: ProjectInputs, *, files: bool) -> bool:
    """Whether a failed build's inputs, and with ``files`` its base's files, are no
    longer the project's (``inputs``, over its own files)."""
    if inputs.digest != failed.get("inputs_sha256"):
        return True
    built = (failed.get("base") or {}).get("sha256")
    return files and built is not None and built != inputs.request["project"]["sha256"]


_MOVED = (
    "the project's lakefile or folder appeared, moved or went away meanwhile; "
    "run the command again once the checkout is settled"
)


def _as_asked(
    read: Callable[[str | Path], ProjectInputs], pin: Pin | None, root: str | Path
) -> ProjectInputs:
    """The inputs at ``root``, of the project the connect was asked for: the Lake project
    ``pin`` holds, read from that folder, or plain files (in the folder ``pin`` holds,
    if it holds no Lake project)."""
    if pin is not None:
        pin.check()
    try:
        inputs = read(root)
    except Exception:
        # A read that failed as the folder or its link moved reports the move.
        if pin is not None:
            pin.check()
        raise
    if inputs.root != (pin.root if pin is not None and pin.lake else None):
        raise ProjectError(_MOVED)
    if pin is not None:
        pin.check()
    return inputs


_NOT_ATTACHED = (
    "this project's configuration is not the one its workspace's environment was built "
    "with; run `leanwarp connect` without a workspace to create one"
)


def _over(
    inputs: ProjectInputs,
    own: tuple[str, BaseAction],
    pin: Pin | None,
    attached: Mapping[str, Any] | None = None,
    *,
    restore: bool = False,
) -> ProjectInputs:
    """A Lake project's inputs with its own files, from the project they were read
    from, for the base it connects to: over an ``attached`` environment, its own base,
    and to ``restore`` that base's file list, those files if they are still its own."""
    name, action = own
    if attached is not None and inputs.plain:
        # A plain checkout cannot be the Lake project the environment was built for.
        raise ProjectError(_NOT_ATTACHED)
    if inputs.plain:
        if action == "new" or name != DEFAULT_BASE:
            # The project was a Lake project when this connect was asked for.
            raise ProjectError("only a Lake project has a base; this project has no lakefile now")
        return inputs
    if inputs.root is None:
        raise ProjectError("these inputs name no Lake project to read files from")
    if attached is not None and not restore:
        # The base it was built with: the project's files differ from it only as its
        # workspace's changes do, and none is read or sent for a build.
        project = {"name": inputs.project_name, "sha256": attached["base"]["sha256"]}
        return replace(
            inputs,
            request={
                **inputs.request,
                "project": project,
                "base": name,
                "base_action": action,
                "confirm_environment_id": attached["environment_id"],
            },
        )
    # The project's own files are those outside the path trees these inputs send.
    trees = inside_project(tree["dir"] for tree in inputs.request.get("path_trees", ()))
    try:
        base = project_base(inputs.root, inputs.project_name, trees)
    except Exception:
        # A scan that failed as the folder moved reports the move.
        if pin is not None:
            pin.check()
        raise
    if pin is not None:
        # Read from the folder the connect began with, not one put in its place since.
        pin.check()
    over = inputs.over(base, name=name, action=action)
    if attached is None:
        return over
    if base.listing.sha256 != attached["base"]["sha256"]:
        raise ProjectError(_BASE_LOST)
    confirm = {"confirm_environment_id": attached["environment_id"]}
    return replace(over, request={**over.request, **confirm})


# What the service calls a refusal about a base or a workspace's changes to it.
_BASE_CODES = {
    "base_missing": "base.missing",
    "base_changed": "base.changed",
    "base_too_large": "base.too_large",
    "changes_too_large": "changes.too_large",
}


def _base_refusal(code: str, error: Mapping[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """A base refusal's message, with what to do about it, and what it names."""
    if code == "base.missing":
        return (
            "the base this connect names does not exist, and a connect with --no-build or "
            "--ephemeral only uses an existing one. A base build is charged from prepaid "
            "credit, separately from --max-spend, which limits workspace use, so it is your "
            "choice. `leanwarp connect` naming the same base, without --no-build or "
            "--ephemeral and with your --max-spend, builds it and leaves a lasting "
            "workspace; an --ephemeral connect builds only a separate base, with "
            "`--ephemeral --base NAME` and your --max-spend",
            {},
        )
    changed, measure = error.get("changed"), error.get("measure")
    limit, value = error.get("limit"), error.get("value")
    if code == "base.changed" and isinstance(changed, list) and changed:
        names = [str(name) for name in changed]
        found = {
            kind: [str(name) for name in error[kind]]
            for kind in _FOUND
            if isinstance(error.get(kind), list)
        }
        return base_changed(names, found), {"changed": names, **found}
    if isinstance(measure, str) and type(limit) is int and type(value) is int:
        details = {"measure": measure, "limit": limit, "value": value}
        return too_large(code, measure, value, limit), details
    return None


# What a base's build found at a path where there was nothing to read.
_FOUND = {"absent": "not there", "empty": "an empty folder"}


def base_changed(
    names: Sequence[str],
    found: Mapping[str, Collection[str]],
    *,
    project: str | None = None,
    base: str | None = None,
    connected: bool = False,
    pending: bool = False,
    ephemeral: bool = False,
) -> str:
    """What differs from the base, and how to make another. A connect names the
    ``project`` and ``base`` it asked for; a connected project's own base changed.
    ``found`` names the paths its build found ``absent`` or an ``empty`` folder. Only
    ``LEANWARP_UPDATE`` changed: LeanWarp was updated, not the folder."""
    shown = _shown(names, found)
    if connected:
        why = f"The following inputs changed since the project's base was built: {shown}. "
        if pending:
            return why + "Run `leanwarp recover` to resend the saved request on its original base."
        if ephemeral:
            return why + "End this temporary workspace with `leanwarp stop --delete`."
        return (
            why + "To authorize a rebuild from prepaid credit and replace the shared base, "
            "run `leanwarp connect --new-base`. Workspace limits do not cover builds."
        )
    if list(names) == [LEANWARP_UPDATE]:
        return rebuild_after_update(base)
    # Bases are this account's, by project name: another folder's may hold the name.
    which = (
        f"base `{base}` of project `{project}`"
        if project is not None and base is not None
        else "the project's base"
    )
    return (
        f"{which} differs from this folder in {shown}. It was built from another folder "
        "with this project's name, or from this project before its files or libraries "
        "changed. "
        f"Nothing was built or sent. {new_base_choices(base)}"
    )


def _shown(names: Sequence[str], found: Mapping[str, Collection[str]]) -> str:
    """Up to ten names, each with what the base's build ``found`` where it found
    nothing, and how many more there are."""
    shown = [
        name
        + "".join(
            f" ({what} when the base was built)"
            for kind, what in _FOUND.items()
            if name in found.get(kind, ())
        )
        for name in names[:10]
    ]
    return ", ".join(shown) + (f" and {len(names) - 10} more" if len(names) > 10 else "")


def _refusal(response: httpx.Response, idempotency_key: str | None) -> LeanWarpCloudError:
    try:
        error = response.json().get("error", {})
    except (ValueError, AttributeError):
        error = {}
    if not isinstance(error, dict):
        error = {}
    message = str(error.get("message", f"request failed with HTTP {response.status_code}"))
    # A project error names the logical file and package to fix.
    where = [
        f"{name} {error[name]}"
        for name in ("package", "file")
        if isinstance(error.get(name), str) and len(error[name]) <= 512
    ]
    paths = error.get("paths")
    code = str(error.get("code", _NO_ENVELOPE))
    details: dict[str, Any] = {}
    if (
        response.status_code == 503
        and code == "workspace_busy"
        and error.get("reason") == "worker_stopping"
    ):
        details["reason"] = "worker_stopping"
    if code in _BASE_CODES:
        code = _BASE_CODES[code]
        message, details = _base_refusal(code, error) or (message, {})
    blobs = error.get("blobs")
    if code == "upload_required" and isinstance(blobs, list) and all(map(_is_sha256, blobs)):
        # The stored copies the service asks for by name.
        details = {"blobs": list(blobs[:64])}
    if error.get("scope") in {"account", "workspace"}:
        # Which limit stopped the work: the account's shared one or the workspace's.
        details["scope"] = error["scope"]
    affected = error.get("affected_workspaces")
    if (
        code == "preview_changed"
        and isinstance(affected, str)
        and re.fullmatch(r"\d{1,9}", affected)
    ):
        # How many workspaces the deletion would take now.
        details["affected_workspaces"] = int(affected)
    minimum = error.get("minimum_microusd")
    if isinstance(minimum, str) and minimum.isdigit() and len(minimum) <= 19:
        # The least a limit can be set to now: what it already counts.
        details["minimum_microusd"] = minimum
    return LeanWarpCloudError(
        response.status_code,
        code,
        message + (f" ({', '.join(where)})" if where else ""),
        details=details,
        retry_after=_retry_after(response.headers.get("Retry-After", "")),
        idempotency_key=idempotency_key,
        paths=(
            tuple(paths)
            if isinstance(paths, list)
            and len(paths) <= 256
            and all(isinstance(item, str) and len(item) <= 512 for item in paths)
            else ()
        ),
    )


def _retry_after(value: str) -> float | None:
    """Seconds a ``Retry-After`` asks for: a number of seconds, or an HTTP date from now."""
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        # Unparsable, such as a zone offset too large to represent: as if absent.
        return None
    # An HTTP date is always in GMT; a date without a zone is not one.
    if when.tzinfo is None:
        return None
    # datetime.UTC needs Python 3.11; the SDK supports 3.10.
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())  # noqa: UP017


def _note_stop_wait(receipt: dict[str, Any], milliseconds: object) -> None:
    """Add this client's pre-admission wait without changing the service's total."""
    if type(milliseconds) is int and milliseconds > 0:
        timing = receipt.get("timing")
        receipt["timing"] = {
            **(timing if isinstance(timing, dict) else {}),
            "stop_wait_ms": milliseconds,
        }


def _decoded(response: httpx.Response, idempotency_key: str | None) -> dict[str, Any]:
    if response.status_code == 204:
        return {}
    try:
        result = response.json()
    except ValueError as error:
        raise LeanWarpCloudError(
            502, "invalid_response", "expected valid JSON", idempotency_key=idempotency_key
        ) from error
    if not isinstance(result, dict):
        raise LeanWarpCloudError(
            502, "invalid_response", "expected a JSON object", idempotency_key=idempotency_key
        )
    return result


def _set_retention(body: dict[str, Any], retention: Retention | None) -> None:
    """Send a retention only when asked for one: the service's default is standard."""
    if retention is None:
        return
    if retention not in RETENTIONS:
        raise UsageError('retention must be "standard" or "short"')
    body["retention"] = retention


def _segment(value: str) -> str:
    if not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise UsageError("identifier must be a nonempty path segment")
    try:
        return quote(value, safe="")
    except UnicodeEncodeError:
        raise UsageError("identifier must be valid UTF-8") from None
