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
import sys
import weakref
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import suppress
from itertools import compress
from json.encoder import encode_basestring_ascii as _quoted  # json.dumps of a str
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

from . import lean_text, sources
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
# Each Lean file's header facts by its digest (see `_header_fact`), as this SDK's code
# reads them: several versions of a project's files, newest last.
FACTS_NAME = "header-facts.json"
FACTS_FORMAT = 1
MAX_FACTS = 16_384
MAX_FACTS_BYTES = 16 * 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")
# In a lakefile: documentation comments Lean elaborates (`doc.verso`), where text
# certain to be a comment could read a file.
_ELABORATES_COMMENTS = re.compile(rb"verso", re.IGNORECASE)
# For a closure's bits written in binary: "0" and "1" as false and true bytes, and back.
_BITS = bytes.maketrans(b"01", b"\x00\x01")
_DIGITS = bytes.maketrans(b"\x00\x01", b"01")
# A closure of at most this many files is kept as their indices: bits as wide as the
# tree cost more to make and read than so few hold.
_SMALL = 64


def cache_note(configuration: bytes) -> str | None:
    """Why this lakefile rules out recording or reusing any pass."""
    if _ELABORATES_COMMENTS.search(configuration):
        return (
            "The lakefile mentions Verso. Documentation comments can read files during "
            "checking, so this project records and reuses no passes."
        )
    return None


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


def _reader_code() -> str | None:
    """The digest of the code a header fact comes from, and of the Python it runs on
    (whose Unicode tables its patterns follow), which saved facts must match; None if
    it cannot be read, and then none are saved. Read as this module is imported, so a
    process running code since replaced on disk never names the new code's."""
    digest = hashlib.sha256(repr(sys.version_info[:2]).encode())
    try:
        for path in (lean_text.__file__, sources.__file__, __file__):
            digest.update(Path(path or "").read_bytes())
    except OSError:
        return None
    return digest.hexdigest()


_READER_CODE = _reader_code()


def _members(bits: int) -> Iterable[int]:
    """The index of each bit set in ``bits``, from the lowest: one at a time where few
    are set, otherwise from its binary digits, so neither a small closure high in the
    tree nor a large one costs more than it holds or spans."""
    if bits.bit_count() * 64 < bits.bit_length():
        found = []
        while bits:
            lowest = bits & -bits
            found.append(lowest.bit_length() - 1)
            bits ^= lowest
        return found
    return compress(range(bits.bit_length()), bin(bits)[:1:-1].encode().translate(_BITS))


def _bits(flags: bytes | bytearray) -> int:
    """The bits whose index ``i`` is set where ``flags[i]`` is 1, every byte 0 or 1."""
    return int(b"0" + flags[::-1].translate(_DIGITS), 2)


def _header_fact(raw: bytes) -> list[str] | None:
    """The modules a file's header imports, each as the path below a source directory
    names it without ``.lean``, if every import is named plainly and its code names no
    way to read other files (`READS_FILES`); otherwise None. A function of its bytes
    alone, so it is saved by their digest (`CheckCache.facts`)."""
    text = raw.decode("utf-8", "replace")
    modules, complete, body = read_header(text)
    if not complete or names_in_code(READS_FILES, text, body):
        return None
    return sorted({"/".join(parts) for parts in modules})


def _closures(
    count: int, imported: Callable[[int], list[int] | None], starts: Iterable[int]
) -> list[int | tuple[int, ...] | None]:
    """The closure of each of ``count`` files reached from ``starts``: itself and every
    file it imports, directly or not, as bits of their indices, or the indices in order
    where at most `_SMALL`; None where one in it has
    no imports known (``imported`` gives None), and for files not reached. A cycle's
    files share one closure (Tarjan's strongly connected components, without
    recursion). A file found to import one without a closure follows no more imports,
    as it has none either: the components are then those of the imports followed, and
    every file in one with such a file reaches it, so has none too."""
    unseen = -1
    order = [unseen] * count
    low = [0] * count
    closures: list[int | tuple[int, ...] | None] = [None] * count
    below: dict[int, list[int] | None] = {}
    lost = [False] * count
    component: list[int] = []
    on_component = [False] * count
    # Each file entered and not left, with the next of its imports to follow.
    work: list[tuple[int, int]] = []
    counter = 0

    def enter(index: int) -> None:
        nonlocal counter
        order[index] = low[index] = counter
        counter += 1
        component.append(index)
        on_component[index] = True
        below[index] = edges = imported(index)
        lost[index] = edges is None
        work.append((index, 0))

    def closure_of(members: list[int]) -> int | tuple[int, ...] | None:
        """A component's closure: its files and the closures of those they import."""
        bits = 0
        held = set(members)
        for member in members:
            if lost[member]:
                return None
            for target in below[member] or ():
                if not on_component[target]:
                    if (done := closures[target]) is None:
                        return None
                    if isinstance(done, int):
                        bits |= done
                    else:
                        held.update(done)
        if not bits and len(held) <= _SMALL:
            return tuple(sorted(held))
        flags = bytearray(max(held) + 1)
        for index in held:
            flags[index] = 1
        return bits | _bits(flags)

    for start in starts:
        if order[start] != unseen:
            continue
        enter(start)
        while work:
            index, position = work[-1]
            edges = below[index] or ()
            while not lost[index] and position < len(edges):
                target = edges[position]
                position += 1
                if order[target] == unseen:
                    work[-1] = (index, position)
                    enter(target)
                    break
                if on_component[target]:
                    low[index] = min(low[index], order[target])
                elif closures[target] is None:
                    lost[index] = True
            else:
                work.pop()
                if low[index] == order[index]:
                    # A component's imports leave it only for components done before.
                    members: list[int] = []
                    while not members or members[-1] != index:
                        members.append(component.pop())
                    bits = closure_of(members)
                    for member in members:
                        on_component[member] = False
                        closures[member] = bits
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[index])
                    if not on_component[index] and closures[index] is None:
                        lost[parent] = True
    return closures


def file_keys(
    identity: str,
    options: Mapping[str, Any],
    files: Collection[str],
    tree: Mapping[str, str],
    read: Callable[[str], bytes | None],
    *,
    lean_options: Callable[[str], Mapping[str, Any]] = lambda _: {},
    reads: Mapping[str, list[str]] | None = None,
    base: Mapping[str, str] | None = None,
    built: frozenset[str] | None = None,
    facts: dict[str, list[str] | None] | None = None,
    local: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Each of ``files`` that can be keyed, with its key.

    ``tree`` is every file of the checked revision, with its digest there, whether
    or not this folder has it. Imports are read from the copy here, only where it
    has that digest, its header names every import plainly and its code names no
    way to read other files (`READS_FILES`): a file whose closure holds one not so
    read has no key. An import no file of the tree can be is the toolchain's or a
    library's, which the identity names. ``lean_options`` gives those each file is checked with.
    Plain folders pass ``reads=None``. Lake projects pass at least an empty map, even
    without a base. ``facts`` holds each header read before by its digest (see
    `_header_fact`); those read now are added to it. One saved before stands for
    reading a copy that ``local``, each file's digest as this command's read of the
    folder found it, says has its digest."""
    if facts is None:
        facts = {}
    # The tree in sorted order: a closure is a set of these indices, as bits.
    paths = sorted(tree)
    number = {path: index for index, path in enumerate(paths)}
    by_name: dict[str, list[str]] = {}
    for path in paths:
        if path.endswith(".lean"):
            by_name.setdefault(path.rpartition("/")[2], []).append(path)
    found: dict[str, list[int]] = {}

    def candidates(module: str) -> list[int]:
        """Every file of the tree a module of that name could be, below any source
        directory: more than Lake reads is only a key that changes more often."""
        if module not in found:
            name = f"{module}.lean"
            below = f"/{name}"
            found[module] = [
                number[path]
                for path in by_name.get(name.rpartition("/")[2], ())
                if path == name or path.endswith(below)
            ]
        return found[module]

    # Read before this run. One read now stands only for its own copy, so a key never
    # turns on the order files are read in.
    saved = set(facts)
    if local is None:
        local = {}

    def imported(index: int) -> list[int] | None:
        """The file's imports in the tree, from the facts of its digest there, where
        the copy here has that digest: saved, or read now."""
        path = paths[index]
        digest = tree[path]
        if digest not in saved or local.get(path) != digest:
            raw = read(path)
            if raw is None or hashlib.sha256(raw).hexdigest() != digest:
                return None
            if digest not in facts:
                facts[digest] = _header_fact(raw)
        modules = facts[digest]
        if modules is None:
            return None
        return [found for module in modules for found in candidates(module)]

    closures = _closures(len(paths), imported, (number[path] for path in files if path in number))

    # A missing X.lean can become a directory via X.lean/Y.lean. Never
    # confuse that with the absence the build observed.
    directories: set[str] = set()
    if reads:
        for source in tree:
            while ".lean/" in source:
                source = source.rpartition("/")[0]
                directories.add(source)
    # The tree's files that read others, and those that differ from the base or that
    # it did not build, by index and as bits.
    reading = bytearray(len(paths))
    differing = bytearray(len(paths))
    if reads is not None:
        for index, path in enumerate(paths):
            reading[index] = bool(reads.get(path))
            differing[index] = (
                built is None
                or path not in built
                or (base is not None and base.get(path) != tree[path])
                or path in directories
            )
    readers, differs = _bits(reading), _bits(differing)
    # The JSON of each (path, digest) pair, as json.dumps writes it in a list, and the
    # bits of those written.
    pairs = [""] * len(paths)
    written = 0

    def write(indices: Iterable[int]) -> None:
        for index in indices:
            if not pairs[index]:
                pairs[index] = f"[{_quoted(paths[index])}, {_quoted(tree[paths[index]])}]"

    # The JSON of [FORMAT, identity, checked] up to its end, by the options a library's
    # files share, kept with them so their id names only them.
    heads: dict[int, tuple[Any, str]] = {}
    revision: str | None = None
    keys: dict[str, str] = {}
    for path in files:
        closure = closures[number[path]] if path in number else None
        if closure is None:
            continue
        members: Iterable[int]
        if isinstance(closure, tuple):
            members = closure
            write(closure)
        else:
            if fresh := closure & ~written:
                write(_members(fresh))
                written |= fresh
            members = _members(closure)
        applied = lean_options(path)
        head = heads.get(id(applied))
        if head is None or head[0] is not applied:
            checked = {**options, "lean_options": applied}
            head = heads[id(applied)] = (
                applied,
                json.dumps([FORMAT, identity, checked], sort_keys=True)[:-1],
            )
        # json.dumps of [FORMAT, identity, checked, path, sorted pairs, ...] with
        # sort_keys: the same bytes as before, written in parts.
        named = f"{head[1]}, {_quoted(path)}, [{', '.join(map(pairs.__getitem__, members))}]"
        # Even a base with zero readers can acquire one through a package
        # command after an edit. Only plain files have no Lake packages.
        if reads is not None:
            # The files of its closure that read others, and what they read.
            hits: Iterable[int] = ()
            if readers:
                if isinstance(closure, tuple):
                    hits = [index for index in closure if reading[index]]
                elif closure & readers:
                    hits = _members(closure & readers)
            observed = {target for index in hits for target in reads[paths[index]]}
            named += ", " + (
                json.dumps(
                    sorted(
                        (p, tree.get(p, "directory" if p in directories else None))
                        for p in observed
                    ),
                    sort_keys=True,
                )
                if observed
                else "[]"
            )
            # The base didn't observe a recompiled module. A change in its
            # closure or an input can change what it reads next. Confine
            # *that* pass to an identical tree until its base inputs return.
            if (
                base is None
                or (
                    any(differing[index] for index in closure)
                    if isinstance(closure, tuple)
                    else closure & differs
                )
                or any(tree.get(p) != base.get(p) or p in directories for p in observed)
            ):
                if revision is None:
                    revision = _quoted(
                        hashlib.sha256(json.dumps(tree, sort_keys=True).encode()).hexdigest()
                    )
                named += ", " + revision
        keys[path] = hashlib.sha256(f"{named}]".encode()).hexdigest()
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
        self._facts: int | None = None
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

    def facts(self) -> dict[str, list[str] | None]:
        """The header facts saved here by this SDK's code, by digest (`_header_fact`);
        none when missing, unreadable or of other code. Anyone who can write the folder
        can change them, as they can its record."""
        self._facts = 0
        if self._directory is None or _READER_CODE is None:
            return {}
        try:
            fd = os.open(
                FACTS_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self._directory
            )
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return {}
                raw = stream.read(MAX_FACTS_BYTES + 1)
            document = json.loads(raw) if len(raw) <= MAX_FACTS_BYTES else None
        except (OSError, ValueError, RecursionError):
            return {}
        if (
            not isinstance(document, dict)
            or document.get("format") != FACTS_FORMAT
            or document.get("code") != _READER_CODE
            or not isinstance(facts := document.get("facts"), dict)
            or not all(
                type(digest) is str
                and _DIGEST.fullmatch(digest)
                and (
                    modules is None
                    or (type(modules) is list and all(type(module) is str for module in modules))
                )
                for digest, modules in facts.items()
            )
        ):
            return {}
        self._facts = len(facts)
        return facts

    def keep_facts(self, facts: Mapping[str, list[str] | None], current: Collection[str]) -> None:
        """Save ``facts``, read by `facts` and added to since, if any was added: those of
        ``current`` digests last, so kept longest. Not synced: one lost is read again."""
        if (
            self._directory is None
            or _READER_CODE is None
            or self._facts is None
            or len(facts) == self._facts
        ):
            return
        current = {digest: None for digest in current if digest in facts}
        kept = ([digest for digest in facts if digest not in current] + list(current))[-MAX_FACTS:]
        while True:
            raw = json.dumps(
                {
                    "format": FACTS_FORMAT,
                    "code": _READER_CODE,
                    "facts": {digest: facts[digest] for digest in kept},
                },
                separators=(",", ":"),
            ).encode()
            if len(raw) <= MAX_FACTS_BYTES or len(kept) <= 1:
                break
            # Too large to read back: the older half goes.
            kept = kept[len(kept) // 2 :]
        if len(raw) <= MAX_FACTS_BYTES:
            with suppress(OSError):
                self._replace(self._directory, raw, FACTS_NAME, sync=False)
        self._facts = len(facts)

    def answers(
        self, keys: Mapping[str, str], identity: str | None, *, recheck: bool = False
    ) -> tuple[dict[str, dict[str, Any]], int, int]:
        """Each keyed file that passed before, as ``ok`` with ``cached`` set and the
        operation that checked it (for a ``recheck`` of libraries, only a pass that
        trusted none, without ``trusted_packages``); how many other keyed files passed
        before only under a check identity other than ``identity``, so are checked
        again; and how many
        others passed before only in records without an identity, an SDK's before 0.2.20,
        so whether the file or the identity changed cannot be told."""
        recorded = self.read() if keys else {}
        if recheck:
            recorded = {key: row for key, row in recorded.items() if "trusted_packages" not in row}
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
    def _replace(
        directory: int, raw: bytes, target: str = CACHE_NAME, *, sync: bool = True
    ) -> None:
        name = f"{target.partition('.')[0]}-{uuid4().hex}.tmp"
        fd = os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                if sync:
                    stream.flush()
                    os.fsync(stream.fileno())
            os.replace(name, target, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=directory)
