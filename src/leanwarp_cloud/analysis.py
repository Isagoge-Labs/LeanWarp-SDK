"""A Lean program run over a project's built modules, its data kept in local files.

LeanWarp answers a page at a time. Each is written here before the next is asked for,
so a run that ends early, however it ends, is continued by the same call: modules
already here are never computed again. What the program returns is its author's data,
never a verdict on a proof.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .client import Pin
from .errors import OperationTimeout, SessionError, UsageError
from .outcome import OperationOutcome, reported
from .session import MAX_OPERATION_LIMIT_SECONDS, ProjectSession, block_seconds

#: The analyzers LeanWarp ships. `source` is each as a file to copy and change.
BUILTINS = ("exports",)
# The modules an analysis can name again in one operation, and the size of a request
# that does: LeanWarp takes 128 KiB, the project's Lean options included.
_MAX_RETRIES, _MAX_RETRY_BYTES = 1000, 112 * 1024
# The seconds each module has unless the call says otherwise.
_DEFAULT_TIMEOUT = 60
# What is kept of what the program printed, over the pages of one call.
_LOG_BYTES = 16 * 1024
# How often whoever watches is told how far it is.
_NOTE_SECONDS = 15.0
_RECORDS, _STATE = "records.jsonl", "analysis.json"
# What says which analysis is asked for; the rest is where to go on, and how.
_REQUEST = ("analyzer", "modules", "imports")
# An analysis that is another each time it is asked for: its files keep changing.
_MOST_CHANGES = 3

Status = Literal["complete", "running", "interrupted", "failed"]


def source(builtin: str) -> str:
    """A built-in analyzer, as a file to copy into a project and change."""
    return (Path(__file__).parent / f"{builtin}.lean").read_text(encoding="utf-8")


@dataclass(frozen=True)
class Analysis:
    """How far an analysis is, and where its data is.

    ``status`` is ``complete`` once every module selected has ended and is here, some
    perhaps failed (``failed``); ``running``; ``interrupted`` when it ended early, so the
    same call continues it; or ``failed`` when it cannot run as asked (``error``).
    """

    status: Status
    #: ``total``, ``finished``, ``saved`` here, ``failed`` of those, and ``lost``: those
    #: that ended with their worker before they were returned, to be computed again.
    modules: dict[str, int]
    #: The records here, one ``{"module": ..., "record": ...}`` a line: the first
    #: ``record_bytes`` of the file. Anything after them was cut off.
    path: Path | None = None
    record_count: int = 0
    record_bytes: int = 0
    #: The modules that failed: ``module``, ``status`` and ``message``.
    failed: list[dict[str, Any]] = field(default_factory=list)
    error: dict[str, Any] | None = None
    message: str | None = None
    metrics: dict[str, Any] = field(default_factory=dict)
    #: What the program printed last.
    log: str = ""
    operation_id: str | None = None
    #: The lakefile's Lean options it ran without: those its libraries do not share.
    lean_options_ignored: list[str] = field(default_factory=list)
    #: Which limit or credit stopped it, who changes it, and what next.
    money_stop: dict[str, Any] | None = None
    #: What the project's files leave checks reading (`session.pinned_note`).
    notices: list[str] = field(default_factory=list)

    @property
    def name(self) -> str | None:
        return None if self.path is None else self.path.parent.name

    @property
    def exit_code(self) -> int:
        """0 every module ended well, 1 some failed or it cannot run, 3 running, 4 ended early."""
        if self.status == "complete":
            return 1 if self.failed else 0
        return {"failed": 1, "running": 3, "interrupted": 4}[self.status]

    def records(self) -> Iterator[tuple[str, Any]]:
        """Each record here with its module, read from the file."""
        if self.path is None:
            return
        with self.path.open("rb") as lines:
            while lines.tell() < self.record_bytes:
                row = json.loads(lines.readline())
                yield row["module"], row["record"]

    def public(self, *, failed: int | None = None) -> dict[str, Any]:
        """As JSON, with at most ``failed`` of the modules that failed."""
        shown = {
            "kind": "analyze",
            "status": self.status,
            "analysis": self.name,
            "path": None if self.path is None else str(self.path),
            "modules": self.modules,
            "records": self.record_count,
            "failed": self.failed[:failed],
            "error": self.error,
            "message": self.message,
            "money_stop": self.money_stop,
            "metrics": self.metrics,
            "log": self.log,
            "operation_id": self.operation_id,
            "lean_options_ignored": self.lean_options_ignored,
            "notices": self.notices,
        }
        return {key: value for key, value in shown.items() if value not in (None, "", {}, [])}


class _Store:
    """One analysis's folder. Its record, `analysis.json`, is always replaced whole: which
    analysis it is (``request``, ``identity``), a row for each module here with where its
    records are in `records.jsonl`, the operation sent for it whose answer is not read yet
    (``pending``), and the retry under way (``retry``). A line of `records.jsonl` that no
    row covers was cut off, and is written over."""

    def __init__(self, directory: Path, request: Mapping[str, Any]):
        self.directory, self.request = directory, dict(request)
        self.identity: str | None = None
        self.total = 0
        self.rows: dict[str, dict[str, Any]] = {}
        self.pending: dict[str, Any] | None = None
        #: ``timeout``, the seconds a module had, and ``done``, the modules run again.
        self.retry: dict[str, Any] | None = None

    @classmethod
    def read(cls, directory: Path) -> _Store | None:
        """What is in ``directory``; None if it holds no analysis."""
        if not (directory / _STATE).exists():
            return None
        try:
            kept = json.loads((directory / _STATE).read_bytes())
            store = cls(directory, kept["request"])
            store.identity, store.total = kept["identity"], kept["modules_total"]
            store.rows = {row["module"]: row for row in kept["modules"]}
            store.pending, store.retry = kept["pending"], kept["retry"]
            if not store.rows or (directory / _RECORDS).stat().st_size >= store.end:
                return store
        except (OSError, ValueError, KeyError, TypeError):
            pass
        raise SessionError(f"{directory} is damaged; move it away and run the analysis again")

    @property
    def end(self) -> int:
        """Where the records of the modules here end."""
        return max((row["offset"] + row["bytes"] for row in self.rows.values()), default=0)

    @property
    def after(self) -> str:
        """The last module here, in the order LeanWarp answers."""
        return next(reversed(self.rows), "")

    @property
    def complete(self) -> bool:
        return self.identity is not None and len(self.rows) == self.total

    def failed(self) -> list[str]:
        return [name for name, row in self.rows.items() if row["status"] != "ok"]

    def to_retry(self, seconds: int) -> list[str]:
        """The modules that failed and that the retry with ``seconds`` a module has not
        run again: all of them if another retry is under way."""
        ours = self.retry and self.retry["timeout"] == seconds
        done = set(self.retry["done"]) if self.retry and ours else set()
        return [name for name in self.failed() if name not in done]

    def retried(self) -> None:
        """The retry is over: another one runs all that failed again."""
        if self.retry is not None:
            self.retry = None
            self._keep()

    def sent(self, operation_id: str, asked: Mapping[str, Any], ignored: list[str]) -> None:
        """Keep an operation LeanWarp accepted for this analysis until its answer is."""
        self.pending = {
            "operation_id": operation_id,
            "asked": dict(asked),
            "lean_options_ignored": ignored,
        }
        self._keep()

    def answered(self, page: Mapping[str, Any] | None) -> None:
        """Keep the page the pending operation answered with, records first, and forget
        the operation, in one replace of the record."""
        asked = (self.pending or {}).get("asked", {})
        if page is not None and page.get("identity"):
            again = asked.get("only")
            restarted = page["identity"] != self.identity
            if restarted:
                # Of other sources than what is here: it starts from the beginning, what
                # is here kept beside it.
                if self.rows and self.identity is not None:
                    self._set_aside(self.identity)
                self.identity, self.total = page["identity"], page["modules_total"]
                self.rows, self.retry = {}, None
            if again is None and asked.get("after", "") == self.after:
                self._add(page)
            elif again is not None and not restarted:
                self._add(page)
                # A retry with another time a module starts once a module of it is here.
                seconds = asked.get("timeout") or _DEFAULT_TIMEOUT
                if done := [row["module"] for row in page.get("modules") or ()]:
                    if not self.retry or self.retry["timeout"] != seconds:
                        self.retry = {"timeout": seconds, "done": []}
                    self.retry["done"] = [*self.retry["done"], *done]
        self.pending = None
        self._keep()

    def _add(self, page: Mapping[str, Any]) -> None:
        """A page's records; its rows are kept with the record. A module asked for again
        keeps its place."""
        packed = io.BytesIO(base64.b64decode(page.get("records_gzip") or ""))
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.rows:
            # Never written over: an analysis set aside may still hold the file.
            (self.directory / _RECORDS).unlink(missing_ok=True)
        fd = os.open(self.directory / _RECORDS, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+b") as kept, gzip.open(packed) as lines:
            kept.truncate(self.end)
            kept.seek(self.end)
            for row in page.get("modules") or ():
                start = kept.tell()
                for _ in range(row["records"]):
                    line = lines.readline()
                    if not line.endswith(b"\n"):
                        raise SessionError("LeanWarp's response was incomplete; run it again")
                    kept.write(line)
                self.rows[row["module"]] = {**row, "offset": start, "bytes": kept.tell() - start}
            kept.flush()
            os.fsync(kept.fileno())

    def _set_aside(self, identity: str) -> None:
        """Keep the analysis here, paid for, in a folder of its own below this one,
        named after its ``identity``: once, however often this is interrupted."""
        name, number = identity[:8], 1
        while (self.directory / name).exists():
            with suppress(OSError, ValueError, KeyError, TypeError):
                kept = json.loads((self.directory / name / _STATE).read_bytes())
                if kept["identity"] == identity and kept["modules"] == list(self.rows.values()):
                    return
            number += 1
            name = f"{identity[:8]}-{number}"
        aside = _Store(self.directory / name, self.request)
        aside.identity, aside.total, aside.rows = identity, self.total, self.rows
        aside.directory.mkdir(mode=0o700)
        try:
            os.link(self.directory / _RECORDS, aside.directory / _RECORDS)
        except OSError:
            # A drive without hard links.
            shutil.copyfile(self.directory / _RECORDS, aside.directory / _RECORDS)
            with open(aside.directory / _RECORDS, "rb") as copy:
                os.fsync(copy.fileno())
        aside._keep()
        # Kept on disk before the analysis here moves on.
        for folder in (aside.directory, self.directory):
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def _keep(self) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        record = {
            "request": self.request,
            "identity": self.identity,
            "modules_total": self.total,
            "pending": self.pending,
            "retry": self.retry,
            "modules": list(self.rows.values()),
        }
        fd, temporary = tempfile.mkstemp(prefix=f"{_STATE}-", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(record, stream, ensure_ascii=False, indent=1)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.directory / _STATE)
        finally:
            Path(temporary).unlink(missing_ok=True)


def sent(directory: Path, operation_id: str, asked: Mapping[str, Any], ignored: list[str]) -> None:
    """Keep in ``directory`` the operation LeanWarp just accepted for the analysis there:
    the session calls this as it records the acceptance, so it is never asked for twice."""
    request = {key: asked[key] for key in _REQUEST if key in asked}
    (_Store.read(directory) or _Store(directory, request)).sent(operation_id, asked, ignored)


def run(
    session: ProjectSession,
    analyzer: str,
    modules: Sequence[str],
    *,
    imports: Sequence[str],
    timeout: int | None,
    retry_failed: bool,
    output: str | Path | None,
    wait_seconds: float | None,
    on_progress: Callable[[dict[str, int]], None] | None,
) -> Analysis:
    """See `ProjectSession.analyze`."""
    request = _request(analyzer, modules, imports)
    timed = {} if timeout is None else {"timeout": timeout}
    seconds = timeout or _DEFAULT_TIMEOUT
    until = None if wait_seconds is None else time.monotonic() + wait_seconds
    folder = Pin.now(session.root)
    root = _analyses(session)
    # Resolved: a resend writes to the folder it was sent for, wherever a link points.
    at = None if output is None else Path(output).resolve()
    if at is not None and ".leanwarp" in at.parts:
        raise UsageError(".leanwarp is LeanWarp's own: choose another folder")
    directory = at or _place(root, request)
    with _alone(root), nullcontext() if at is None else _alone(at):
        # A request another command left is sent first: one of an analysis is kept in
        # its folder as it is accepted.
        session._settle_now()
        store = _Store.read(directory)
        if store is None and (directory / _RECORDS).exists():
            raise UsageError(f"{directory / _RECORDS} is not an analysis's: choose another folder")
        if store is not None and store.request != request:
            raise UsageError(f"{directory} holds another analysis; choose another folder")
        store = store or _Store(directory, request)
        changes, log, metrics = 0, "", dict[str, int]()
        while True:
            if store.pending is None:
                asked = {**request, **timed}
                if store.identity is not None:
                    asked["identity"] = store.identity
                    if again := store.to_retry(seconds) if retry_failed else []:
                        asked["only"] = _one_request(asked, again)
                    elif store.after:
                        asked["after"] = store.after
                operation = session.submit(
                    "analyze",
                    asked,
                    timeout_seconds=MAX_OPERATION_LIMIT_SECONDS,
                    _folder=folder,
                    _analysis=directory,
                )
                # As the session kept it in the folder when LeanWarp accepted it.
                store.pending = {"operation_id": operation["operation_id"], "asked": asked}
                current = True
                ignored = operation.get("lean_options_ignored")
            elif found := session._sent_analysis(store.pending["operation_id"]):
                operation, current = found
                asked = store.pending["asked"]
                ignored = store.pending.get("lean_options_ignored")
            else:
                # LeanWarp no longer has it.
                store.answered(None)
                continue
            operation = _ended(session, operation, until, _told(on_progress, store, asked))
            # What the lakefile sets that it ran without, as recorded when it was sent.
            if ignored:
                operation = {**operation, "lean_options_ignored": ignored}
            outcome = OperationOutcome(operation)
            page = outcome.result or {}
            printed = (log + (page.get("log") or "")).encode()
            log = printed[-_LOG_BYTES:].decode(errors="ignore")
            metrics = _added(metrics, {**(page.get("metrics") or {}), **_building(operation)})
            page = {**page, "log": log, "metrics": metrics}
            if not outcome.terminal:
                return _analysis(session, "running", store, operation, page, asked)
            session._note_finished(operation, folder)
            error = page.get("error") if page.get("status") == "failed" else None
            if operation.get("error_code") == "analyze_unsupported":
                # This Lean version cannot run it: nothing ran, and running it again fails again.
                error = {"kind": "analyze_unsupported", "message": operation.get("error_message")}
                page = {**page, "status": "failed", "error": error}
            changed = error is not None and error.get("kind") == "analysis_changed"
            rows = page.get("modules") or []
            store.answered(page if error is None or changed else None)
            if error is None and rows:
                session._read_analysis(operation["operation_id"])
            if changed:
                changes += 1
                if changes <= _MOST_CHANGES:
                    continue
            if error is not None and not current:
                # It was about the sources as they were.
                continue
            unretried = retry_failed and bool(store.to_retry(seconds))
            if error is not None:
                status: Status = "failed"
            elif operation.get("state") != "completed":
                status = "interrupted"
            elif store.complete and current and not unretried:
                if retry_failed:
                    store.retried()
                status = "complete"
            elif rows or not current or (unretried and "only" not in asked):
                # Once every module is here, only to learn which analysis it is now.
                continue
            else:
                status = "interrupted"
            return _analysis(session, status, store, operation, page, asked)


def _request(analyzer: str, modules: Sequence[str], imports: Sequence[str]) -> dict[str, Any]:
    """What identifies an analysis to its caller: the same request continues it."""
    if analyzer not in BUILTINS and not analyzer.endswith(".lean"):
        raise UsageError(f"the analyzer is {' or '.join(BUILTINS)}, or a .lean file of the project")
    if isinstance(modules, str) or isinstance(imports, str) or not modules:
        raise UsageError("modules is a list of at least one module, such as Mathlib.Order.*")
    named = {"builtin": analyzer} if analyzer in BUILTINS else {"file": analyzer}
    request: dict[str, Any] = {"analyzer": named, "modules": sorted(set(modules))}
    return {**request, "imports": sorted(set(imports))} if imports else request


def _one_request(asked: Mapping[str, Any], names: Sequence[str]) -> list[str]:
    """As many of ``names``, from the first, as an operation that asks for ``asked`` can
    ask for again; always one."""
    size = len(json.dumps({**asked, "only": []}))
    for count, name in enumerate(names[:_MAX_RETRIES]):
        size += len(json.dumps(name)) + 2
        if count and size > _MAX_RETRY_BYTES:
            return list(names[:count])
    return list(names[:_MAX_RETRIES])


def _added(metrics: Mapping[str, int], page: Mapping[str, int]) -> dict[str, int]:
    """The metrics of the pages so far and of one more: all add up, except the most there
    was of something at once."""
    added = dict(metrics)
    for name, value in page.items():
        held = added.get(name, 0)
        most = name in {"processes", "peak_private_bytes"}
        added[name] = max(held, value) if most else held + value
    return added


def _analyses(session: ProjectSession) -> Path:
    """The folder of this project's analyses."""
    root = session.directory / "analyses"
    with session._locked() as state:
        session._workspace(state)
        root.mkdir(mode=0o700, exist_ok=True)
    return root


@contextmanager
def _alone(folder: Path) -> Iterator[None]:
    """``folder``, held: one call at a time writes there."""
    import fcntl

    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        raise UsageError(f"{folder} cannot hold an analysis: {error.strerror}") from error
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SessionError(
                f"another LeanWarp command is running an analysis in {folder}; let it finish",
                code="project_busy",
                retryable=True,
            ) from None
        yield
    finally:
        os.close(fd)


def _place(root: Path, request: Mapping[str, Any]) -> Path:
    """The folder of this project that holds the analysis ``request`` asks for."""
    analyzer = request["analyzer"]
    name = analyzer.get("builtin") or Path(analyzer["file"]).stem
    named = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    return root / f"{re.sub(r'[^A-Za-z0-9_.]', '_', name)}-{named[:8]}"


def _building(operation: Mapping[str, Any]) -> dict[str, int]:
    """What building the project's modules took before any was loaded, as a check's
    `timing` says it."""
    timing = operation.get("timing") or {}
    names = ("local_imports_ms", "local_imports_rebuilt")
    return {name: timing[name] for name in names if timing.get(name) is not None}


def _ended(
    session: ProjectSession,
    operation: dict[str, Any],
    until: float | None,
    told: Callable[[Mapping[str, Any]], None],
) -> dict[str, Any]:
    """The operation once it ends, or as last read when the wait does."""
    sent = {"operation_id": operation["operation_id"], "operation_revision": operation["revision"]}
    if operation.get("base_sha256") is not None:
        sent["base"] = {"sha256": operation["base_sha256"]}
    if until is None:
        until = time.monotonic() + block_seconds(MAX_OPERATION_LIMIT_SECONDS)
    while not OperationOutcome(operation).terminal and (left := until - time.monotonic()) > 0:
        try:
            latest = session.cloud.wait(sent["operation_id"], timeout=min(_NOTE_SECONDS, left))
        except OperationTimeout as error:
            latest = error.operation or operation
        operation = session._checked_operation(sent, latest)
        told(operation)
    return operation


def _counts(
    store: _Store, operation: Mapping[str, Any], asked: Mapping[str, Any]
) -> dict[str, int]:
    """What is here, and what the operation has beyond it."""
    saved = len(store.rows)
    counts = {
        "total": store.total,
        "finished": saved,
        "saved": saved,
        "failed": len(store.failed()),
    }
    seen = (operation.get("execution") or {}).get("modules")
    if isinstance(seen, Mapping) and asked.get("only") is None:
        counts["total"] = seen["total"]
        counts["finished"] = max(saved, seen["finished"])
    if isinstance(seen, Mapping) and seen["lost"]:
        counts["lost"] = seen["lost"]
    return counts


def _told(
    on_progress: Callable[[dict[str, int]], None] | None,
    store: _Store,
    asked: Mapping[str, Any],
) -> Callable[[Mapping[str, Any]], None]:
    def told(operation: Mapping[str, Any]) -> None:
        if on_progress is not None:
            on_progress(_counts(store, operation, asked))

    return told


def _analysis(
    session: ProjectSession,
    status: Status,
    store: _Store,
    operation: dict[str, Any],
    page: Mapping[str, Any],
    asked: Mapping[str, Any],
) -> Analysis:
    counts = _counts(store, operation, asked)
    error = page.get("error")
    message = None
    stop = reported(operation).get("money_stop")
    if status == "interrupted":
        ended = (
            (error or {}).get("message")
            or operation.get("error_message")
            or f"It was {operation.get('state')}."
        )
        lost = f"; {counts['lost']} more had finished and were lost" if "lost" in counts else ""
        message = (
            f"{ended} {counts['saved']} of {counts['total']} modules are saved{lost}. "
            "The same command continues from there."
        )
    return Analysis(
        status=status,
        modules=counts,
        path=store.directory / _RECORDS if store.rows else None,
        record_count=sum(row["records"] for row in store.rows.values()),
        record_bytes=store.end,
        failed=[
            {key: row[key] for key in ("module", "status", "message") if key in row}
            for row in store.rows.values()
            if row["status"] != "ok"
        ],
        error=dict(error) if isinstance(error, Mapping) else None,
        message=message,
        metrics=page.get("metrics") or {},
        log=page.get("log") or "",
        operation_id=operation.get("operation_id"),
        lean_options_ignored=operation.get("lean_options_ignored") or [],
        money_stop=session.priced(stop, operation.get("workspace_id")) if stop else None,
    )


#: What `find` answers with, as JSON.
_ANSWER_BYTES = 16 * 1024


def _fits(records: list[dict[str, Any]], cursor: int) -> bool:
    """Whether an answer has room for ``records``, as the text an agent is sent."""
    answer = {"records": records, "next_cursor": cursor}
    return len(json.dumps(answer, ensure_ascii=False, indent=2).encode()) <= _ANSWER_BYTES


def find(
    project: str | Path,
    analysis: str,
    *,
    module: str | None = None,
    contains: str | None = None,
    cursor: int = 0,
    limit: int = 20,
) -> dict[str, Any]:
    """Records of an analysis kept in ``project``, in an answer of at most 16 KiB: those
    of ``module``, and whose JSON has ``contains`` in it. Nothing is sent to LeanWarp."""
    if not 1 <= limit <= 200 or cursor < 0:
        raise UsageError("limit is 1 to 200, and cursor a page's next_cursor")
    root = Path(project) / ".leanwarp" / "analyses"
    names = sorted(path.parent.name for path in root.glob(f"*/{_STATE}"))
    store = _Store.read(root / analysis) if analysis in names else None
    if store is None:
        raise UsageError(
            f"this project has no analysis {analysis!r}: {', '.join(names) or 'run one first'}"
        )
    rows = [row for name, row in store.rows.items() if module in (None, name)]
    if module is not None and not rows:
        raise UsageError(f"{module} is not among the modules of {analysis}")
    found: list[dict[str, Any]] = []
    # In the order of the file, which a module that was run again comes last in.
    spans = sorted((row["offset"], row["offset"] + row["bytes"]) for row in rows)
    last = max((end for _, end in spans), default=0)
    with (store.directory / _RECORDS).open("rb") as lines:
        for start, end in spans:
            at = max(start, cursor)
            lines.seek(at)
            while at < end:
                line = lines.readline()
                record = json.loads(line)
                text = json.dumps(record["record"], ensure_ascii=False)
                if contains is None or contains in text:
                    if not found and not _fits([record], last):
                        # It fits in no answer: its beginning, as text.
                        cut = text.encode()[: _ANSWER_BYTES // 4].decode(errors="ignore")
                        record = {"module": record["module"], "cut": cut, "characters": len(text)}
                    if found and (len(found) == limit or not _fits([*found, record], last)):
                        return {"records": found, "next_cursor": at}
                    found.append(record)
                at += len(line)
    return {"records": found, "next_cursor": None}
