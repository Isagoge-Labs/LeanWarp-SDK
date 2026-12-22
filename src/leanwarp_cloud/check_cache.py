"""A folder's record of the files a strict `check --all` accepted.

A recorded ``ok`` answers again only while the file and every project file it
imports, directly or not, are byte for byte what was checked, under the same check
identity (the service's name for its image, toolchain, libraries and policy) and
the same options. It never stands for anything more: ``verify`` never reads it, and
a draft result is never recorded.

For a base with readers the key also names the exact sources read by the file
and its imports. A read is of bytes or an absence, never of the read file's
imports. An incomplete map means no keys.
What a check reads besides those files is not in a key, so a file is never recorded
when it, or a project file it imports, could read one while it is checked: when its
code names a way to (``include_str``, file paths, file and process IO, ``unsafe``) or
to run its own code with IO then (``#eval`` and its kin, ``initialize``, its own
elaborators, macros, tactics or simprocs). Any mention in the code counts, in a string
too; the header's import names and text certain to be a comment are not code (see
`names_in_code`). An import hides nothing: a project's file is read itself, and the
identity names a library's. Pure code evaluated while checking (``#guard``,
``native_decide``) reads only what its key holds. An imported library command can read
other project files without any of these words in the project. For a Lake project, a
closure the build did not observe unchanged therefore requires an identical
synchronized tree, even if the build recorded no readers.

The record is shared by every command in the folder, including other agents' at the
same moment: each write takes its own lock, reads the record again, merges into it
and replaces it whole. One that cannot be read is an empty record.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import weakref
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

from .lean_text import READS_FILES, names_in_code
from .sources import read_header

# Reader keys append their inputs even for an empty set, so an old import-only
# key cannot match one. Other keys and the entry format stay unchanged. Which files
# get a key is no part of it: an old pass answers only for a file that gets one now.
FORMAT = 1
CACHE_NAME = "check-cache.json"
LOCK_NAME = "check-cache.lock"
# Old entries go first; a project's files several times over.
MAX_ENTRIES = 16_384
MAX_CACHE_BYTES = 64 * 1024 * 1024
# A row with more diagnostics than this is checked again rather than recorded.
MAX_ROW_BYTES = 64 * 1024
# Between completed batches on a long run, keep progress across hard stops.
CHECKPOINT_SECONDS = 30
# In a lakefile: documentation comments Lean elaborates (`doc.verso`), where text
# certain to be a comment could read a file.
_ELABORATES_COMMENTS = re.compile(rb"verso", re.IGNORECASE)


def build_reads(project: Mapping[str, Any], reads: Any) -> dict[str, list[str]] | None:
    """The complete observations for this base, or None if it cannot be keyed.

    If a read could not be attributed, the build keeps no modules and may still
    report zero readers. Exclusions can also mean a module loaded project code.
    """
    readers, built = project.get("readers"), project.get("built")
    excluded = project.get("excluded", 0 if built == project.get("modules") else None)
    if not (
        type(readers) is int
        and type(built) is int
        and built > 0
        and type(excluded) is int
        and excluded == 0
    ):
        return None
    if readers == 0 and reads is None:
        return {}
    if not isinstance(reads, dict) or len(reads) != readers:
        return None
    if not all(
        isinstance(paths, list)
        and all(isinstance(path, str) and path.endswith(".lean") for path in paths)
        for paths in reads.values()
    ):
        return None
    return reads


def file_keys(
    identity: str,
    options: Mapping[str, Any],
    files: Collection[str],
    tree: Mapping[str, str],
    read: Callable[[str], bytes | None],
    *,
    lean_options: Callable[[str], Mapping[str, Any]] = lambda _: {},
    configuration: bytes = b"",
    reads: Mapping[str, list[str]] | None = None,
    base: Mapping[str, str] | None = None,
    built: frozenset[str] | None = None,
) -> dict[str, str]:
    """Each of ``files`` that can be keyed, with its key.

    ``tree`` is every file of the checked revision, with its digest there, whether
    or not this folder has it. Imports are read from the copy here, only where it
    has that digest, its header names every import plainly and its code names no
    way to read other files (`READS_FILES`): a file whose closure holds one not so read has
    no key. An import no file of the tree can be is the toolchain's or a library's,
    which the identity names. ``lean_options`` gives those each file is checked with.
    A lakefile ``configuration`` that may elaborate comments keys no file.
    Plain folders pass ``reads=None``. Lake projects pass at least an empty map, even
    without a base."""
    if _ELABORATES_COMMENTS.search(configuration):
        return {}
    by_suffix: dict[str, list[str]] = {}
    for path in tree:
        if path.endswith(".lean"):
            parts = path.split("/")
            for start in range(len(parts)):
                by_suffix.setdefault("/".join(parts[start:]), []).append(path)
    imports: dict[str, list[str] | None] = {}

    def imported(path: str) -> list[str] | None:
        if path not in imports:
            raw = read(path)
            text = (
                None
                if raw is None or hashlib.sha256(raw).hexdigest() != tree.get(path)
                else raw.decode("utf-8", "replace")
            )
            modules, complete, body = ([], False, 0) if text is None else read_header(text)
            # Every file of the tree a module of that name could be, below any source
            # directory: more than Lake reads is only a key that changes more often.
            imports[path] = (
                sorted(
                    {
                        found
                        for parts in modules
                        for found in by_suffix.get("/".join(parts) + ".lean", ())
                    }
                )
                if text is not None and complete and not names_in_code(READS_FILES, text, body)
                else None
            )
        return imports[path]

    # A missing X.lean can become a directory via X.lean/Y.lean. Never
    # confuse that with the absence the build observed.
    directories: set[str] = set()
    if reads:
        for source in tree:
            while ".lean/" in source:
                source = source.rpartition("/")[0]
                directories.add(source)
    revision: str | None = None
    keys: dict[str, str] = {}
    for path in files:
        closure, pending, known = {path}, [path], True
        while pending and known:
            below = imported(pending.pop())
            if below is None:
                known = False
            else:
                pending.extend(found for found in below if found not in closure)
                closure.update(below)
        if known:
            checked = {**options, "lean_options": lean_options(path)}
            named = [FORMAT, identity, checked, path, sorted((p, tree[p]) for p in closure)]
            # Even a base with zero readers can acquire one through a package
            # command after an edit. Only plain files have no Lake packages.
            if reads is not None:
                observed = {target for p in closure for target in reads.get(p, ())}
                named.append(
                    sorted(
                        (p, tree.get(p, "directory" if p in directories else None))
                        for p in observed
                    )
                )
                # The base didn't observe a recompiled module. A change in its
                # closure or an input can change what it reads next. Confine
                # *that* pass to an identical tree until its base inputs return.
                if (
                    base is None
                    or built is None
                    or not closure <= built
                    or any(
                        tree.get(p) != base.get(p) or p in directories for p in closure | observed
                    )
                ):
                    if revision is None:
                        revision = hashlib.sha256(
                            json.dumps(tree, sort_keys=True).encode()
                        ).hexdigest()
                    named.append(revision)
            keys[path] = hashlib.sha256(json.dumps(named, sort_keys=True).encode()).hexdigest()
    return keys


def _printable(row: Any) -> bool:
    """Whether a recorded row can go into a report: JSON, finite, and UTF-8."""
    try:
        json.dumps(row, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (ValueError, UnicodeError, RecursionError):
        return False
    return True


class CheckCache:
    """The record in a folder's ``.leanwarp``: each key with the row that passed.

    It holds that directory open from when it is made until it is closed, and reads
    and writes only inside it, so a folder put at the project's path meanwhile, or a
    ``.leanwarp`` made again there, is never read or written."""

    def __init__(self, directory: Path) -> None:
        self._pending: dict[str, dict[str, Any]] = {}
        self._checkpoint: float | None = None
        try:
            self._directory: int | None = os.open(
                directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            )
        except OSError:
            self._directory = None
        else:
            self._close = weakref.finalize(self, os.close, self._directory)

    def __enter__(self) -> CheckCache:
        return self

    def __exit__(self, *_: object) -> None:
        try:
            if self._pending:
                self.record(self._pending)
        finally:
            self.close()

    def close(self) -> None:
        """Let the directory go: the record then reads as empty and takes no rows."""
        if self._directory is not None:
            self._directory = None
            self._close()

    def read(self) -> dict[str, dict[str, Any]]:
        """The recorded rows by key; none when the record is missing or unreadable."""
        return {} if self._directory is None else self._read(self._directory)

    @staticmethod
    def _read(directory: int) -> dict[str, dict[str, Any]]:
        try:
            fd = os.open(CACHE_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return {}
                raw = stream.read(MAX_CACHE_BYTES + 1)
            document = json.loads(raw) if len(raw) <= MAX_CACHE_BYTES else None
        except (OSError, ValueError, RecursionError):
            return {}
        if not isinstance(document, dict) or document.get("format") != FORMAT:
            return {}
        entries = document.get("entries")
        if not isinstance(entries, dict):
            return {}
        return {
            key: row
            for key, row in entries.items()
            if isinstance(row, dict)
            and row.get("status") == "ok"
            and "unchecked_packages" not in row
            and isinstance(row.get("file"), str)
            and isinstance(row.get("operation_id"), str)
            and isinstance(row.get("check_identity", ""), str)
            and _printable(row)
        }

    def answers(
        self, keys: Mapping[str, str], identity: str | None
    ) -> tuple[dict[str, dict[str, Any]], int, int]:
        """Each keyed file that passed before, as ``ok`` with ``cached`` set and the
        operation that checked it; how many other keyed files passed before only under
        a check identity other than ``identity``, so are checked again; and how many
        others passed before only in records without an identity, an SDK's before 0.2.20,
        so whether the file or the identity changed cannot be told."""
        recorded = self.read() if keys else {}
        answered = {
            path: {
                **{
                    name: value for name, value in recorded[key].items() if name != "check_identity"
                },
                "file": path,
                "cached": True,
            }
            for path, key in keys.items()
            if key in recorded
        }
        identities: dict[str, set[object]] = {}
        for row in recorded.values():
            identities.setdefault(row["file"], set()).add(row.get("check_identity"))
        # The identities each other keyed file passed under before, if not this one.
        earlier = [
            seen
            for path in keys
            if path not in answered and identity not in (seen := identities.get(path, set()))
        ]
        outdated = sum(1 for seen in earlier if seen - {None})
        return answered, outdated, earlier.count({None})

    def record_passes(
        self,
        keys: Mapping[str, str],
        entries: list[dict[str, Any]],
        operation_id: str,
        identity: str | None,
    ) -> None:
        """Save the first passes immediately, each with the check identity it passed
        under. Merge quick batches in one write on exit, checkpointing long checks at
        batch boundaries."""
        self._pending.update(
            {
                keys[entry["file"]]: {
                    **entry,
                    "operation_id": operation_id,
                    "check_identity": identity,
                }
                for entry in entries
                if entry["status"] == "ok"
                and "unchecked_packages" not in entry
                and entry["file"] in keys
            }
        )

        if self._pending and (self._checkpoint is None or monotonic() >= self._checkpoint):
            self.record(self._pending)
            self._pending.clear()
            self._checkpoint = monotonic() + CHECKPOINT_SECONDS

    def record(self, rows: Mapping[str, dict[str, Any]]) -> None:
        """Add ``rows`` by key, beside what other commands recorded meanwhile. A record
        that cannot be written is left as it was: the files are checked again."""
        rows = {
            key: row
            for key, row in rows.items()
            if len(json.dumps(row, ensure_ascii=False).encode()) <= MAX_ROW_BYTES
        }
        if not rows:
            return
        directory = self._directory
        if directory is None:
            return
        with suppress(OSError):
            flags = os.O_RDWR | os.O_NOFOLLOW
            try:
                fd = os.open(LOCK_NAME, flags | os.O_CREAT, 0o600, dir_fd=directory)
            except FileNotFoundError:
                # On macOS a concurrent first creation can return ENOENT to the
                # other writer. Open the winning writer's lock if it exists.
                fd = os.open(LOCK_NAME, flags, dir_fd=directory)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                entries = self._read(directory)
                for key, row in rows.items():
                    # Newest last, so the oldest go first.
                    entries.pop(key, None)
                    entries[key] = row
                kept = list(entries.items())[-MAX_ENTRIES:]
                while True:
                    raw = json.dumps({"format": FORMAT, "entries": dict(kept)}).encode()
                    if len(raw) <= MAX_CACHE_BYTES or len(kept) <= 1:
                        break
                    # Too large to read back: the older half goes.
                    kept = kept[len(kept) // 2 :]
                self._replace(directory, raw)
            finally:
                os.close(fd)

    @staticmethod
    def _replace(directory: int, raw: bytes) -> None:
        name = f"check-cache-{uuid4().hex}.tmp"
        fd = os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, CACHE_NAME, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=directory)
