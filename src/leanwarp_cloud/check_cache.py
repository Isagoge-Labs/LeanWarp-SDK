"""A folder's record of the files a strict `check --all` accepted.

A recorded ``ok`` answers again only while the file and every project file it
imports, directly or not, are byte for byte what was checked, under the same check
identity (the service's name for its image, toolchain, libraries and policy) and
the same options. It never stands for anything more: ``verify`` never reads it, and
a draft result is never recorded.

What a check reads besides those files is not in a key, so a file is never recorded
when it, or a project file it imports, could read one while it is checked: when its
text names a way to (``include_str``, file paths, file and process IO, ``unsafe``) or
to run its own code with IO then (``#eval`` and its kin, ``initialize``, its own
elaborators, macros, tactics or simprocs). Any mention counts, in a comment too. Pure
code evaluated while checking (``#guard``, ``native_decide``) reads only what its
key holds. A library's
macro or command that reads project files, written in none of these words, still
goes unseen.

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
from typing import Any
from uuid import uuid4

from .sources import read_header

# Raise it whenever a key's parts or an entry's shape change.
FORMAT = 1
CACHE_NAME = "check-cache.json"
LOCK_NAME = "check-cache.lock"
# Old entries go first; a project's files several times over.
MAX_ENTRIES = 16_384
MAX_CACHE_BYTES = 64 * 1024 * 1024
# A row with more diagnostics than this is checked again rather than recorded.
MAX_ROW_BYTES = 64 * 1024
# What in a source could read a file other than its imports while it is checked,
# or run the source's own code with IO then, which could: read anywhere in the text,
# strings and comments included, so that none can hide one.
READS_FILES = re.compile(
    # Within longer names too: unsafeIO, mkFilePath, CommandElabM, command_elab,
    # macro_rules; not the English elaborate or Macros.
    r"unsafe|include_str|include_bytes|FilePath"
    r"|(?<![a-z])(?:elab|macro)(?![a-z])|(?:Elab|Macro)(?![a-z])"
    # Whole words: file and process IO, and code run while checking.
    r"|(?<![\w'])(?:IO|FS|System|Process|Handle|readFile|readBinFile|pathExists|isDir|readDir"
    r"|walkDir|metadata|#eval|run_cmd|run_meta|run_tac|initialize|builtin_initialize"
    r"|implemented_by|extern|simproc|dsimproc|Tactic|TacticM|MetaM|CoreM)(?![\w'])"
)


def file_keys(
    identity: str,
    options: Mapping[str, Any],
    files: Collection[str],
    tree: Mapping[str, str],
    read: Callable[[str], bytes | None],
) -> dict[str, str]:
    """Each of ``files`` that can be keyed, with its key.

    ``tree`` is every file of the checked revision, with its digest there, whether
    or not this folder has it. Imports are read from the copy here, only where it
    has that digest, its header names every import plainly and no word of it could
    read other files (`READS_FILES`): a file whose closure holds one not so read has
    no key. An import no file of the tree can be is the toolchain's or a library's,
    which the identity names."""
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
            modules, complete = (
                ([], False) if text is None or READS_FILES.search(text) else read_header(text)
            )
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
                if complete
                else None
            )
        return imports[path]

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
            named = [FORMAT, identity, dict(options), path, sorted((p, tree[p]) for p in closure)]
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
            and isinstance(row.get("file"), str)
            and isinstance(row.get("operation_id"), str)
            and _printable(row)
        }

    def answers(self, keys: Mapping[str, str]) -> dict[str, dict[str, Any]]:
        """Each keyed file that passed before, as ``ok`` with ``cached`` set and the
        operation that checked it."""
        recorded = self.read() if keys else {}
        return {
            path: {**recorded[key], "file": path, "cached": True}
            for path, key in keys.items()
            if key in recorded
        }

    def record_passes(
        self, keys: Mapping[str, str], entries: list[dict[str, Any]], operation_id: str
    ) -> None:
        """Record the keyed files of an accepted strict batch that passed."""
        self.record(
            {
                keys[entry["file"]]: {**entry, "operation_id": operation_id}
                for entry in entries
                if entry["status"] == "ok" and entry["file"] in keys
            }
        )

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
            fd = os.open(LOCK_NAME, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory)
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
