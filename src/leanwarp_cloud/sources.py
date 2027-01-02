"""A project's Lean files: the base one build reads, and what a workspace changes over it.

A Lake project's `.lean` files are listed once, as its base. A workspace
then holds only the files that differ from its base; a file equal to the base is
never sent. Plain Lean files outside a Lake project have no base, so every one of
them is the workspace's own.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, fields
from functools import cache, cached_property
from pathlib import Path
from typing import Any

from .environment import (
    _FILE,
    PACKAGES_DIRECTORY,
    Identity,
    _canonical,
    _effective,
    _git,
    _identity,
    _open_path,
    _optional,
    _package_name,
    _path_trees,
    _private_name,
    _refuse_lakefile_secret,
    _sha256,
    _snapshot,
)
from .errors import LeanWarpError, ProjectError, SessionError, UsageError
from .lean_text import block_comment_end, names_in_code
from .project import (
    _EXCLUDED,
    _IGNORE_FILE_BYTES,
    IGNORE_FILES,
    LAKEFILES,
    RESERVED_MODULE_ROOTS,
    _ignore_matcher,
    data_libraries,
)

LISTING_SCHEMA = 1
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_BASE_FILES = 4096
MAX_BASE_BYTES = 128 * 1024 * 1024
MAX_LISTING_BYTES = 1536 * 1024
MAX_PATH_LENGTH = 1024
# Each name in a path, in UTF-8 bytes, and a checked file's whole path, in characters.
MAX_PATH_PART_BYTES = 255
MAX_MODULE_PATH = 240


@dataclass(frozen=True)
class ChangeLimits:
    """What one workspace may hold over its base, or as plain files: paths, deleted ones
    included, and bytes as it stores them. The defaults are this release's; a
    workspace's read names the service's own (`change_limits`)."""

    paths: int = 1024
    bytes: int = 4 * 1024 * 1024

    @classmethod
    def served(cls, value: object) -> ChangeLimits:
        """The limits a workspace's read names: this release's for any it names no
        positive whole number for."""
        named = value if isinstance(value, dict) else {}
        return cls(
            **{
                limit.name: given
                for limit in fields(cls)
                if type(given := named.get(limit.name)) is int and given > 0
            }
        )


#: This release's limits, for a service that names none.
DEFAULT_CHANGE_LIMITS = ChangeLimits()


#: The base a connect uses unless it names another.
DEFAULT_BASE = "default"
BASE_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")


#: What a refused base names as changed when nothing of the project changed, only what
#: LeanWarp builds it with.
LEANWARP_UPDATE = "LeanWarp"


def rebuild_after_update(base: str | None = None) -> str:
    """What to run when only an update of LeanWarp made the base out of date. ``base``
    is the name the connect gave, if known."""
    named = "" if base in (None, DEFAULT_BASE) else f" --base {base}"
    unknown = ", with its --base NAME unless it is `default`" if base is None else ""
    return (
        f"LeanWarp was updated; this project needs rebuilding: `leanwarp connect --new-base"
        f"{named}` (`new_base` in MCP and Python){unknown}, with every original --library flag"
    )


def new_base_choices(base: str | None = None) -> str:
    """The two ways to a base built from the files as they are, and what each costs.
    ``base`` is the name the connect gave, if known."""
    if base is None:
        which = "the current base"
        command = "`leanwarp connect --new-base`, with its --base NAME unless it is `default`,"
    else:
        which = f"base `{base}`"
        named = "" if base == DEFAULT_BASE else f" --base {base}"
        command = f"`leanwarp connect --new-base{named}`"
    return (
        f"`leanwarp connect --base NAME` builds a separate base and leaves {which} as it "
        f"is; {command} replaces it for every folder that uses it, other projects of "
        "the same name included. Both are charged from prepaid "
        "credit, separately from --max-spend, which limits workspace use, so build one only "
        "by choice. Repeat your --max-spend and every original --library flag. Neither "
        "builds with --no-build; an --ephemeral connect builds a separate base with "
        "`--ephemeral --base NAME` and a name not yet used"
    )


def too_large(code: str, measure: str, value: int, limit: int, *, plain: bool = False) -> str:
    """What a base or a workspace's changes are over, and what to do about it: for
    ``plain`` files, which have no base, only what they can do."""
    shown = f"{measure}: {value:,}, and the limit is {limit:,}"
    if code == "base.too_large":
        return (
            f"the project is larger than a base may be ({shown}). Leave files it does not "
            "need out in .leanwarpignore, or contact contact@isagoge.in"
        )
    if measure == "bytes of changes":
        shown += "; files are stored as JSON text, where a line break or a quote takes two bytes"
    if plain:
        return (
            f"these plain files are more than one workspace holds ({shown}). Leave those "
            "you do not need out in .leanwarpignore, or move some to another folder, which "
            "connects to a workspace of its own. For a larger limit, contact "
            "contact@isagoge.in"
        )
    return (
        f"too many changes for one workspace ({shown}). In a Lake project, a base built "
        "from the files as they are can resolve it if the project fits a base's limits: "
        "`leanwarp stop` and `leanwarp disconnect` if connected (`leanwarp stop --delete` "
        f"for an --ephemeral workspace), then {new_base_choices()}. Plain files can be "
        "left out in .leanwarpignore. "
        "For a larger limit, contact contact@isagoge.in"
    )


def _listed(document: Any, sha256: str) -> dict[str, tuple[str, int]] | None:
    """The files of a listing document whose canonical bytes have ``sha256``, each
    exactly a digest and a size; None for any other document. Nothing is decoded
    before the digest holds."""
    try:
        # Re-encoded: only the document this digest names encodes to it.
        if _sha256(_canonical(document)) != sha256 or document.get("schema") != LISTING_SCHEMA:
            return None
        listed = document["files"]
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        return None
    if not isinstance(listed, dict):
        return None
    files: dict[str, tuple[str, int]] = {}
    for path, entry in listed.items():
        if not (
            isinstance(path, str)
            and isinstance(entry, list)
            and len(entry) == 2
            and isinstance(entry[0], str)
            and type(entry[1]) is int
            and entry[1] >= 0
        ):
            return None
        files[path] = (entry[0], entry[1])
    return files


@dataclass(frozen=True)
class Listing:
    """A base: every Lean file's SHA-256 and size, by path."""

    files: Mapping[str, tuple[str, int]]

    @cached_property
    def document(self) -> bytes:
        return _canonical(
            {
                "schema": LISTING_SCHEMA,
                "files": {path: list(entry) for path, entry in self.files.items()},
            }
        )

    @cached_property
    def sha256(self) -> str:
        return _sha256(self.document)

    @property
    def digests(self) -> dict[str, str]:
        return {path: digest for path, (digest, _) in self.files.items()}

    @classmethod
    def read(cls, document: Any, sha256: str) -> Listing:
        """A listing as served or cached, refused unless its canonical bytes have the
        digest the base is named by."""
        files = _listed(document, sha256)
        if files is None:
            raise SessionError(
                "the base's file list does not have the digest the base is named by; "
                "nothing was sent. Try again"
            )
        return cls(files)

    def refuse_oversize(self) -> None:
        for measure, value, limit in (
            ("files", len(self.files), MAX_BASE_FILES),
            ("bytes", sum(size for _, size in self.files.values()), MAX_BASE_BYTES),
            ("listing bytes", len(self.document), MAX_LISTING_BYTES),
        ):
            if value > limit:
                raise ProjectError(
                    too_large("base.too_large", measure, value, limit), code="base.too_large"
                )


@dataclass(frozen=True)
class ProjectBase:
    """A project's files as they are now, to make a base of: the listing, and each
    file read again only when it is sent, refused if it has changed since."""

    root: Path
    name: str
    listing: Listing
    # What its build cannot do (see `data_file_note`).
    note: str | None = None

    def sizes(self) -> dict[str, int]:
        """Every blob a build of this base needs; the listing after the files it names."""
        return {
            **dict(self.listing.files.values()),
            self.listing.sha256: len(self.listing.document),
        }

    def names(self) -> dict[str, frozenset[str]]:
        return {self.listing.sha256: frozenset(self.listing.digests.values())}

    @cached_property
    def _paths(self) -> dict[str, str]:
        return {digest: path for path, digest in self.listing.digests.items()}

    def read(self, digest: str) -> bytes:
        if digest == self.listing.sha256:
            return self.listing.document
        path = self._paths[digest]
        data = read_file(self.root, path)
        if data is None or _sha256(data) != digest:
            raise _changed(path)
        return data


def _changed(path: str) -> ProjectError:
    return ProjectError(f"{path} changed while it was read; run the command again")


def read_file(root: Path, relative: str) -> bytes | None:
    """One project file's bytes now, reached without following a link; None if it
    cannot be read so or is too large."""
    *above, name = relative.split("/")
    try:
        directory = _open_path([*root.parts[1:], *above], relative)
        try:
            handle = os.open(name, _FILE, dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(handle, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return None
            data = source.read(MAX_FILE_BYTES + 1)
    except (OSError, ProjectError):
        return None
    return data if len(data) <= MAX_FILE_BYTES else None


@dataclass
class Sources:
    """A project's Lean files at one moment, and those that differ from a base."""

    root: Path
    # A Lake project, rather than plain files.
    whole: bool
    files: dict[str, tuple[str, int]] = field(default_factory=dict)
    # Each changed or added file's text, kept while one workspace could hold them.
    texts: dict[str, str] = field(default_factory=dict)
    # What the workspace holds over its base: each path's SHA-256, or None where the
    # base has a file the project does not.
    changes: dict[str, str | None] = field(default_factory=dict)
    # The changes' size as a workspace stores them.
    stored_bytes: int = 2
    ignored: int = 0
    # The directories an ignore rule leaves out, never entered: their files are not
    # in ``ignored``.
    ignored_directories: list[str] = field(default_factory=list)
    # The path dependencies' directories, never a source of the project's own.
    skipped: Collection[str] = frozenset()
    ignore_files: tuple[str, ...] = ()
    problems: list[str] = field(default_factory=list)
    # A problem's code, where it is not a local one.
    codes: dict[str, str] = field(default_factory=dict)
    # Each import an ignore rule may leave out: the importer, the module and the file
    # left out, among ``ignorable``, every import read whose file a rule leaves out.
    left_out: list[tuple[str, str, str]] = field(default_factory=list)
    ignorable: list[tuple[str, str, str]] = field(default_factory=list)
    # The files that read a data file while they compile (see `data_file_note`).
    data_readers: set[str] = field(default_factory=set)
    # Each file read, as its status was then, and when the read that last found it so
    # began (by default, ``started``, this read's), and the ignore files it followed:
    # what a later read of an unchanged project reuses.
    identities: dict[str, Identity] = field(default_factory=dict)
    verified: dict[str, int] = field(default_factory=dict)
    started: int = 0
    ignore_texts: dict[str, bytes] = field(default_factory=dict)
    change_limits: ChangeLimits = DEFAULT_CHANGE_LIMITS

    def oversize(self) -> tuple[str, int, int] | None:
        """The measure the changes are over a workspace's limit in, if any."""
        if len(self.changes) > self.change_limits.paths:
            return "changed paths", len(self.changes), self.change_limits.paths
        if self.stored_bytes > self.change_limits.bytes:
            return "bytes of changes", self.stored_bytes, self.change_limits.bytes
        return None

    def refuse_problems(self) -> None:
        if self.problems:
            raise ProjectError(self.problems[0], code=self.codes.get(self.problems[0]))

    def refuse_oversize(self) -> None:
        if (over := self.oversize()) is not None:
            raise ProjectError(
                too_large("changes.too_large", *over, plain=not self.whole),
                code="changes.too_large",
            )


def read_sources(
    root: str | Path,
    *,
    base: Mapping[str, str] | None = None,
    supplied: Collection[str] = (),
    directories: Collection[str] | None = None,
    confirm: bool = True,
    lake: bool | None = None,
    previous: Sources | None = None,
    capture: dict[str, bytes] | None = None,
    change_limits: ChangeLimits = DEFAULT_CHANGE_LIMITS,
) -> Sources:
    """The project's Lean files, as one snapshot: a second pass over them finds each
    as the first read it, or the one that changed is refused by name (``confirm``
    false leaves that out, for a preview).

    ``base`` is the base's digest of each path; a changed file's text is kept. Without
    one, a Lake project's files are only listed, and plain files are all changes. An
    empty ``base`` without ``directories`` is a workspace connected without a base.
    ``supplied`` names the files the environment holds as its build read them: they
    are never a change. Links, hidden and ignored paths stay out as before. ``lake``
    says whether it is a Lake project, as its inputs were read; by default, whether it
    has a lakefile now. ``previous`` is an earlier read with the same arguments: it is
    returned as it is while every file is as it was then (see `_unchanged`), and
    otherwise each file still as it was keeps its record, unread (see `_kept`).
    ``change_limits`` bound the changes, and the texts kept of them."""
    project = Path(root).resolve(strict=True)
    if not project.is_dir():
        raise ProjectError(f"{project} is not a directory")
    started = time.time_ns()
    # As connect finds a Lake project, and Lake itself: a lakefile a link leads nowhere
    # from is none.
    whole = any((project / name).is_file() for name in LAKEFILES) if lake is None else lake
    # A Lake project's own configuration and its path dependencies are in its
    # environment: a change to one needs another base, never a workspace change.
    # A connected project's are its base's, as its connect sent them; otherwise they
    # are read from its manifest.
    if directories is not None:
        skipped = frozenset(directories)
    else:
        skipped = _dependency_directories(project) if whole else frozenset()
    ignore = _ignore_texts(project)
    # Each path's answer is asked again by both passes and by imports: kept for this read.
    ignored_by = cache(_ignore_matcher(ignore))
    if previous is not None and not _comparable(
        previous, project, whole, skipped, ignore, change_limits
    ):
        previous = None
    if previous is not None and _unchanged(
        previous, project, whole, skipped, ignore, ignored_by, supplied
    ):
        return previous
    # Otherwise each file still as ``previous`` read it keeps its record, unread.
    imported: dict[str, list[tuple[str, str, str]]] = {}
    for entry in previous.ignorable if previous is not None else ():
        imported.setdefault(entry[0], []).append(entry)
    sources = Sources(
        project,
        whole,
        ignore_files=tuple(ignore),
        skipped=skipped,
        ignore_texts=ignore,
        change_limits=change_limits,
    )
    # A base is made of these files (none given) or they change one (its files or its
    # directories given); a workspace connected without one (an empty base, no
    # directories) keeps the rules it had.
    based = whole and (base is None or bool(base) or directories is not None)
    if base is None and not whole:
        base = {}
    seen: dict[str, Identity] = {}
    # Let check_all parse imports from the scan itself. Keep at most one
    # workspace of bytes, even over a much larger base.
    room = change_limits.bytes
    # An unchanged file is not read for imports, unless a rule leaves out one of the
    # base's files: an unchanged file may import it.
    every_import = any(_omitted(path, ignored_by) for path in base or ())
    for relative, name, directory in _walk(project, whole, skipped, ignored_by, sources):
        if relative in supplied:
            continue
        if previous is not None and _kept(
            sources, previous, imported.get(relative, []), relative, name, directory, seen
        ):
            continue
        raw, problem = _read(relative, name, directory, seen)
        if whole and problem == _too_big(relative):
            # As the base's other limits say.
            problem += " of a base. Leave it out in .leanwarpignore, or contact contact@isagoge.in"
            sources.codes[problem] = "base.too_large"
        if problem is None and (problem := _path_problem(relative, whole, based, skipped)) is None:
            problem = _add(sources, relative, raw, base, ignored_by, every_import=every_import)
            if b"include_" in raw and names_in_code(
                _READS_DATA, raw.decode("utf-8", "replace"), doubt=False
            ):
                sources.data_readers.add(relative)
            if capture is not None and len(raw) <= room:
                capture[relative] = raw
                room -= len(raw)
        if problem is not None:
            sources.problems.append(problem)
    for path in sorted(set(base or ()) - sources.files.keys() - set(supplied)):
        _change(sources, path, None, None)
    sources.problems.extend(_left_out(sources, skipped, supplied))
    if confirm and not sources.problems:
        again = Sources(project, whole)
        found: dict[str, Identity] = {}
        for relative, name, directory in _walk(project, whole, skipped, ignored_by, again):
            if relative in supplied:
                continue
            with suppress(FileNotFoundError):
                found[relative] = _identity(os.stat(name, dir_fd=directory, follow_symlinks=False))
            identity = found.get(relative)
            if identity is not None and identity == seen.get(relative) and _racy(identity, started):
                raw, problem = _read(relative, name, directory, {})
                if (
                    problem is not None
                    or hashlib.sha256(raw).hexdigest() != (sources.files.get(relative, ("",))[0])
                ):
                    raise _changed(relative)
        differs = sorted(
            path for path in seen.keys() | found.keys() if seen.get(path) != found.get(path)
        )
        if differs:
            raise _changed(differs[0])
        # What the second pass could not take, such as a link put there meanwhile.
        sources.problems.extend(again.problems)
        if _ignore_texts(project) != ignore:
            raise _changed(" or ".join(IGNORE_FILES))
    sources.identities, sources.started = seen, started
    return sources


def _unchanged(
    previous: Sources,
    project: Path,
    whole: bool,
    skipped: Collection[str],
    ignore: Mapping[str, bytes],
    ignored_by: Callable[[str], bool],
    supplied: Collection[str],
) -> bool:
    """Whether the project's files are still those ``previous`` read, as one snapshot
    over two passes, as a full read takes it: the same paths, each with the status it
    had when last found so, older than a write its timestamps could hide, and then
    again; the same ignore files; and no import an ignore rule leaves out that no
    file uploaded or supplied may be. Only a file whose status says otherwise is read again,
    and only its bytes decide: a match is noted, so it is not read again for that
    status."""
    started = time.time_ns()
    first: dict[str, Identity] = {}
    confirmed: dict[str, Identity] = {}

    def scan(expected: Mapping[str, Identity], *, second: bool) -> bool:
        walked = Sources(project, whole)
        found = set()
        for relative, name, directory in _walk(project, whole, skipped, ignored_by, walked):
            if relative in supplied:
                continue
            old = expected.get(relative)
            if old is None:
                return False
            found.add(relative)
            since = started if second else previous.verified.get(relative, previous.started)
            # If even an identical status requires checking the bytes, go
            # straight to the bounded read. It checks status on both sides.
            if not _racy(old, since):
                try:
                    current = _identity(os.stat(name, dir_fd=directory, follow_symlinks=False))
                except OSError:
                    return False
                if current == old:
                    if not second:
                        first[relative] = old
                    continue
                if second:
                    return False
            seen = {} if second else confirmed
            raw, problem = _read(relative, name, directory, seen)
            if (
                problem is not None
                or hashlib.sha256(raw).hexdigest() != previous.files[relative][0]
            ):
                return False
            if second:
                if seen[relative] != old:
                    return False
            else:
                first[relative] = seen[relative]
        return not walked.problems and found == expected.keys()

    if not scan(previous.identities, second=False) or not scan(first, second=True):
        return False
    # Each import an ignore rule leaves out, judged again as a full read judges it:
    # whether one is a problem turns on files no pass here reads, a dependency's or a
    # locked package's commit.
    left_out = [entry for entry in previous.ignorable if (project / entry[2]).is_file()]
    judged = Sources(project, whole, files=previous.files, left_out=left_out)
    if (
        _left_out(judged, skipped, supplied)
        # As a full read does last: rules changed meanwhile could leave out another file.
        or _ignore_texts(project) != ignore
    ):
        return False
    previous.left_out = left_out
    previous.identities.update(confirmed)
    previous.verified.update(dict.fromkeys(confirmed, started))
    return True


def _comparable(
    previous: Sources,
    project: Path,
    whole: bool,
    skipped: Collection[str],
    ignore: Mapping[str, bytes],
    change_limits: ChangeLimits,
) -> bool:
    """Whether ``previous`` is a whole read of this project under the same rules."""
    return (
        not previous.problems
        and bool(previous.started)
        and (previous.root, previous.whole, previous.skipped, previous.change_limits)
        == (project, whole, skipped, change_limits)
        and previous.ignore_texts == ignore
    )


def _kept(
    sources: Sources,
    previous: Sources,
    imported: list[tuple[str, str, str]],
    relative: str,
    name: str,
    directory: int,
    seen: dict[str, Identity],
) -> bool:
    """Whether the file is as ``previous`` read it, by a status older than a write its
    timestamps could hide: then its record, its text and its imports are copied."""
    entry = previous.files.get(relative)
    digest = previous.changes.get(relative)
    if entry is None or (digest is not None and relative not in previous.texts):
        return False
    try:
        identity = _identity(os.stat(name, dir_fd=directory, follow_symlinks=False))
    except OSError:
        # A read says, by the file's whole path, what went wrong.
        return False
    if identity != previous.identities.get(relative) or _racy(
        identity, previous.verified.get(relative, previous.started)
    ):
        return False
    seen[relative] = identity
    sources.files[relative] = entry
    sources.ignorable.extend(imported)
    if relative in previous.data_readers:
        sources.data_readers.add(relative)
    sources.left_out.extend(item for item in imported if (sources.root / item[2]).is_file())
    if relative in previous.changes:
        _change(sources, relative, digest, previous.texts.get(relative))
    return True


def project_base(
    project: Path, name: str, directories: Collection[str] | None = None
) -> ProjectBase:
    """The base the project's files make now, within every limit of one, less the
    path dependencies' ``directories`` (by default, those its lock names now). Only a
    Lake project has one."""
    sources = read_sources(project, directories=directories, lake=True)
    sources.refuse_problems()
    listing = Listing(sources.files)
    listing.refuse_oversize()
    return ProjectBase(sources.root, name, listing, project_data_note(sources))


# An `include_str` or `include_bytes` of anything but a .lean file, which is uploaded:
# its literal path's last part says which.
_READS_DATA = re.compile(
    r"(?<![\w.'«])include_(?:str|bytes)(?![\w.'!?»])"
    r"(?!\s*(?:\(\s*)?(?:\"[^\"\n]*\"\s*/\s*)*\"[^\"\n]*\.lean\")"
)
_NAMED_READERS = 3


def project_data_note(sources: Sources) -> str | None:
    """An imported module builds with its library's Lake needs. Checking that
    module itself builds only its imports. Count callers, including indirect ones."""
    libraries = data_libraries(sources.root, sources.files) if sources.whole else {}
    if not libraries:
        return data_file_note(sources.data_readers)
    # Module names are relative to their library's source directory.
    modules: dict[tuple[str, ...], str] = {}
    needed: set[str] = set()
    for path in sources.files:
        parts = tuple(path.removesuffix(".lean").split("/"))
        modules[parts] = path
        for directory, globs in libraries.items():
            if path.startswith(directory):
                module = tuple(path[len(directory) :].removesuffix(".lean").split("/"))
                modules[module] = path
                if any(glob.selects(module) for glob in globs):
                    needed.add(path)
    importers: dict[str, set[str]] = {}
    for path in sources.files:
        text = sources.texts.get(path)
        if text is None:
            raw = read_file(sources.root, path)
            if raw is None:
                continue
            text = raw.decode("utf-8", "replace")
        for module in _header_imports(text):
            if module in modules:
                importers.setdefault(modules[module], set()).add(path)
    affected: set[str] = set()
    while needed:
        callers = importers.get(needed.pop(), set()) - affected
        needed.update(callers)
        affected.update(callers)
    if not affected:
        return data_file_note(sources.data_readers)
    note = (
        f"{len(affected)} file(s) import modules whose Lake `needs` include project data "
        "that LeanWarp does not upload. Their imports may fail to build"
    )
    if readers := sources.data_readers & affected:
        named = ", ".join(sorted(readers)[:_NAMED_READERS])
        note += f". Of these, {len(readers)} also read data directly, including {named}"
    other = data_file_note(sources.data_readers - affected)
    return f"{note}. {other}" if other else note


def data_file_note(readers: Collection[str]) -> str | None:
    """A warning that names the first few of these files, which read data files LeanWarp
    does not upload; None for none."""
    if not readers:
        return None
    named = ", ".join(sorted(readers)[:_NAMED_READERS])
    more = len(readers) - _NAMED_READERS
    return (
        f"{len(readers)} file(s) read a data file with include_str or include_bytes ({named}"
        f"{f' and {more} more' if more > 0 else ''}). Data files are not supported yet: "
        "LeanWarp uploads only .lean files, so checking these fails. Put the data in a "
        ".lean file instead"
    )


def _dependency_directories(project: Path) -> frozenset[str]:
    """Each path dependency's directory inside the project: its files are in the
    environment as that dependency's."""
    return inside_project(_path_dependencies(project))


def _path_dependencies(project: Path) -> list[str]:
    """Each path dependency's directory, relative to the project, inside it or not."""
    manifest = _optional(project / "lake-manifest.json")
    if manifest is None:
        return []
    trees = _path_trees(manifest, _optional(project / ".lake" / "package-overrides.json"))
    return [tree for tree, _ in trees]


def _locked_commits(project: Path) -> list[tuple[str, str]]:
    """The directory of each Git package the lock names, with its locked commit."""
    manifest = _optional(project / "lake-manifest.json")
    if manifest is None:
        return []
    packages = _effective(manifest, _optional(project / ".lake" / "package-overrides.json"))
    return [
        (f"{PACKAGES_DIRECTORY}/{_package_name(package['name'])}", str(package.get("rev")))
        for package in packages
        if package.get("type") == "git"
    ]


def _committed_files(checkout: Path, commit: str) -> list[str] | None:
    """The files a package's ``commit`` holds, from its checkout's git objects, as Lake
    fetches them; none when the checkout cannot say."""
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None or not (checkout / ".git").exists():
        return None
    listed = _git(
        str(checkout), "ls-tree", "-r", "-z", "--full-tree", "--name-only", commit, verbatim=True
    )
    return None if listed is None else [name for name in listed.split("\0") if name]


def inside_project(directories: Iterable[str]) -> frozenset[str]:
    """The path dependencies' directories that are inside the project."""
    return frozenset(name for name in directories if name.split("/")[0] not in ("..", ".", ""))


def _ignore_texts(project: Path) -> dict[str, bytes]:
    """The top-level ignore files present, by name."""
    texts: dict[str, bytes] = {}
    for name in IGNORE_FILES:
        path = project / name
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as stream:
            texts[name] = stream.read(_IGNORE_FILE_BYTES + 1)
    return texts


def _walk(
    project: Path,
    whole: bool,
    skipped: Collection[str],
    ignored_by: Callable[[str], bool],
    sources: Sources,
) -> Iterator[tuple[str, str, int]]:
    """Each Lean file's path, its name and its directory's descriptor."""

    def unreadable(error: OSError) -> None:
        sources.problems.append(
            f"{error.filename} cannot be read: {error.strerror or 'unknown error'}"
        )

    top = os.fspath(project)
    for directory, directories, names, descriptor in os.fwalk(
        top, follow_symlinks=False, onerror=unreadable
    ):
        # The walk names each directory as the top joined with its path below it.
        relative_directory = directory[len(top) :].lstrip("/")
        prefix = f"{relative_directory}/" if relative_directory else ""
        directories[:] = sorted(
            name
            for name in directories
            if _entered(prefix, name, whole, skipped)
            and not _ignored_directory(f"{prefix}{name}", ignored_by, sources)
        )
        sources.problems.extend(
            f"{prefix}{name} is a symlinked directory; LeanWarp uploads only regular files "
            "inside the project. Exclude it in .leanwarpignore if it is not needed"
            for name in directories
            if _is_link(name, descriptor)
        )
        for name in sorted(names):
            if not _taken(prefix, name, whole):
                continue
            if ignored_by(f"{prefix}{name}"):
                sources.ignored += 1
                continue
            yield f"{prefix}{name}", name, descriptor


def _is_link(name: str, directory: int) -> bool:
    """Whether the name in this directory's descriptor is a symbolic link: not if it is
    gone or cannot be looked at, as the walk then finds."""
    try:
        return stat.S_ISLNK(os.lstat(name, dir_fd=directory).st_mode)
    except OSError:
        return False


def _entered(prefix: str, name: str, whole: bool, skipped: Collection[str]) -> bool:
    """Whether the walk enters this directory, whatever the ignore rules say."""
    excluded = _EXCLUDED - {"vendor"} if whole else _EXCLUDED
    return (
        name not in excluded
        and not name.startswith(".")
        and not _private_name(name)
        and f"{prefix}{name}" not in skipped
    )


def _taken(prefix: str, name: str, whole: bool) -> bool:
    """Whether the walk takes this file, whatever the ignore rules say."""
    if not name.endswith(".lean") or name.startswith("."):
        return False
    # A Lake project's own lakefile, and any among plain files.
    return not (name == "lakefile.lean" and not (whole and prefix))


def _ignored_directory(relative: str, ignored_by: Callable[[str], bool], sources: Sources) -> bool:
    """Whether an ignore rule leaves out this directory, noting it if so."""
    if not ignored_by(f"{relative}/"):
        return False
    sources.ignored_directories.append(relative)
    return True


def _ignored_lean_files(sources: Sources) -> tuple[int, list[str]]:
    """The Lean files below the ignored directories that the walk would otherwise
    take, and a note for each of those directories with a folder that can't be read."""
    count, unreadable = 0, []
    for top in sources.ignored_directories:
        failed: list[OSError] = []
        try:
            for directory, names, files, _ in os.fwalk(
                sources.root / top, follow_symlinks=False, onerror=failed.append
            ):
                prefix = f"{Path(directory).relative_to(sources.root).as_posix()}/"
                names[:] = [
                    name for name in names if _entered(prefix, name, sources.whole, sources.skipped)
                ]
                count += sum(1 for name in files if _taken(prefix, name, sources.whole))
        except OSError as error:
            failed.append(error)
        if failed:
            unreadable.append(
                f"{top} holds a folder that cannot be read, so ignored_lean_files leaves out "
                "its files"
            )
    return count, unreadable


# The files a project's environment holds at its top: no source of a base is below one.
CONFIGURATION_FILES = frozenset((*LAKEFILES, "lean-toolchain", "lake-manifest.json"))


# How far a file's timestamps may trail a write to it: a file system's coarsest
# timestamp step (FAT's two seconds), with a second more for the kernel clock it
# samples, which trails the system's.
_TIMESTAMP_STEP_NS = 3 * 10**9


def _racy(identity: Identity, started: int) -> bool:
    """Whether a write to the file since ``started`` may have left its status as it
    was: an edit of the same size, in place, within one timestamp step of its last."""
    return max(identity.modified_ns, identity.changed_ns) >= started - _TIMESTAMP_STEP_NS


def _too_big(relative: str) -> str:
    return f"{relative} is larger than the 8 MiB limit for one file"


def _read(
    relative: str, name: str, directory: int, seen: dict[str, Identity]
) -> tuple[bytes, str | None]:
    """One bounded file, or why it cannot be uploaded; ``seen`` records what it was."""
    # O_NOFOLLOW rejects a file replaced by a symlink during discovery.
    try:
        descriptor = os.open(name, _FILE, dir_fd=directory)
    except OSError as error:
        if error.errno == errno.ELOOP:
            return b"", f"{relative} cannot be read; symlinked Lean files are not uploaded"
        return b"", f"{relative} cannot be read: {error.strerror or 'unknown error'}"
    try:
        before = _identity(os.fstat(descriptor))
        if not stat.S_ISREG(before.mode):
            return b"", f"{relative} must be a regular file"
        # Most reads are small proofs, confirmed twice between batches. Read
        # their known size plus one byte directly, still bounded for a large file.
        limit = min(before.size, MAX_FILE_BYTES) + 1
        raw = os.read(descriptor, limit)
        if len(raw) < limit - 1:
            # A short read need not be EOF.
            with os.fdopen(descriptor, "rb", closefd=False) as source:
                raw += source.read(limit - len(raw))
        after = _identity(os.fstat(descriptor))
    finally:
        os.close(descriptor)
    if len(raw) > MAX_FILE_BYTES:
        return b"", _too_big(relative)
    if before != after or len(raw) != after.size:
        raise _changed(relative)
    seen[relative] = after
    return raw, None


def _path_problem(
    relative: str, whole: bool, based: bool = False, directories: Collection[str] = ()
) -> str | None:
    """Why the service would refuse this path, or None: in a Lake project, the rule of
    uploaded trees, and over a base none below a name its configuration files take nor
    at or above a path dependency's ``directories``; outside one, a file is a module
    LeanWarp can check."""
    try:
        size = len(relative.encode("utf-8"))
    except UnicodeEncodeError:
        size = 0
    if (
        not 0 < size <= MAX_PATH_LENGTH
        or re.search(r"[\x00-\x1f\x7f\\]", relative)
        # Each name as a file system holds it.
        or any(len(part.encode("utf-8")) > MAX_PATH_PART_BYTES for part in relative.split("/"))
    ):
        return (
            f"{relative!r} cannot be uploaded: a path is UTF-8 without control characters "
            f"or backslashes, at most {MAX_PATH_LENGTH} bytes, each name in it at most "
            f"{MAX_PATH_PART_BYTES}. "
            "Rename it, or exclude it in .leanwarpignore"
        )
    top, _, rest = relative.partition("/")
    if based and rest and top in CONFIGURATION_FILES:
        return (
            f"{relative} cannot be uploaded: {top} at the top of a Lake project is its "
            "configuration, never a folder of sources. Rename the folder, or exclude it "
            "in .leanwarpignore"
        )
    if based and (
        dependency := next(
            (d for d in sorted(directories) if d == relative or d.startswith(f"{relative}/")),
            None,
        )
    ):
        return (
            f"{relative} cannot be uploaded: the path dependency at {dependency} is there. "
            "Put the dependency's folder back, or exclude the file in .leanwarpignore"
        )
    if not whole and module_path_problem(relative) is not None:
        return (
            f"{relative} cannot be uploaded: outside a Lake project, each file is a Lean "
            f"module path of ASCII letters, digits and underscores, at most {MAX_MODULE_PATH} "
            "characters, "
            "under no module root reserved for Lean and its libraries. Rename it, or exclude "
            "it in .leanwarpignore"
        )
    return None


def _add(
    sources: Sources,
    relative: str,
    raw: bytes,
    base: Mapping[str, str] | None,
    ignored_by: Callable[[str], bool],
    *,
    every_import: bool = False,
) -> str | None:
    """Record one file, and its text if it differs from the base; or why it cannot be.
    ``every_import`` checks an unchanged file's imports too."""
    digest = hashlib.sha256(raw).hexdigest()
    if sources.whole and relative.endswith("/lakefile.lean"):
        try:
            _refuse_lakefile_secret(relative, raw)
        except ProjectError as error:
            return str(error)
    if base is not None and base.get(relative) == digest:
        sources.files[relative] = (digest, len(raw))
        if every_import:
            with suppress(UnicodeDecodeError):
                text = raw.decode("utf-8")
                _note_imports(sources, relative, text, ignored_by)
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        if base is not None:
            return (
                f"{relative} is not UTF-8 text; save it as UTF-8, or exclude it in .leanwarpignore"
            )
        text = ""
    sources.files[relative] = (digest, len(raw))
    _note_imports(sources, relative, text, ignored_by)
    if base is not None:
        _change(sources, relative, digest, text)
    return None


def _change(sources: Sources, path: str, digest: str | None, text: str | None) -> None:
    sources.changes[path] = digest
    # As one JSON object holds it, with Python's and SQL's usual separators.
    entry = f"{json.dumps(path, ensure_ascii=False)}: {json.dumps(text, ensure_ascii=False)}"
    sources.stored_bytes += len(entry.encode("utf-8")) + (2 if len(sources.changes) > 1 else 0)
    if text is not None and sources.oversize() is None:
        sources.texts[path] = text


def collect_lean_sources(
    root: str | Path,
    *,
    max_file_bytes: int | None = None,
    max_total_bytes: int | None = None,
    environment_files: Collection[str] = (),
) -> dict[str, str]:
    """The Lean files below a directory of plain files, as a workspace would hold them.

    The selected environment supplies the toolchain and dependencies, and the
    ``environment_files``, the files its build read: those are neither read nor
    counted. ``max_file_bytes`` and ``max_total_bytes`` bound the files more tightly
    than the service does. Symlinks are errors rather than silently dereferenced
    outside the project.
    """
    sources = read_sources(root, base={}, supplied=environment_files)
    sources.refuse_problems()
    sources.refuse_oversize()
    sizes = {path: size for path, (_, size) in sources.files.items()}
    if (problem := _local_bound(sizes, max_file_bytes, max_total_bytes)) is not None:
        raise ProjectError(problem)
    return sources.texts


def _local_bound(
    sizes: Mapping[str, int], max_file_bytes: int | None, max_total_bytes: int | None
) -> str | None:
    """Why the files exceed a caller's own bounds, or None."""
    if (max_file_bytes is not None and max_file_bytes <= 0) or (
        max_total_bytes is not None and max_total_bytes <= 0
    ):
        raise UsageError("source size limits must be positive")
    for path, size in sizes.items():
        if max_file_bytes is not None and size > max_file_bytes:
            return f"{path} is {size} bytes, over the {max_file_bytes} asked for"
    # Each file's path counts with its text, as a workspace stores both.
    total = sum(size + len(path.encode("utf-8")) for path, size in sizes.items())
    if max_total_bytes is not None and total > max_total_bytes:
        return f"the files and their paths are {total} bytes, over the {max_total_bytes} asked for"
    return None


@dataclass(frozen=True)
class UploadPlan:
    """The files a connect or sync would upload, and why any cannot be."""

    sizes: dict[str, int]
    # The base's files the project does not have.
    deleted: tuple[str, ...]
    # Every Lean file of the project, whether or not it differs from the base, and
    # their bytes.
    project_files: int
    project_bytes: int
    total_bytes: int
    limits: dict[str, int]
    # Which upload those limits are for.
    limits_for: str
    ignored: int
    ignore_files: tuple[str, ...]
    problems: tuple[str, ...]
    # What the plan could not know, though nothing stops the upload.
    notes: tuple[str, ...] = ()
    # What the files leave checks reading: base-read files changed since their commit.
    notices: tuple[str, ...] = ()
    # The caller's own bounds, if any: on all the files' bytes and their UTF-8 paths
    # together, and on each file's bytes.
    max_total_bytes: int | None = None
    max_file_bytes: int | None = None

    def public(self) -> dict[str, Any]:
        return {
            "files": [{"path": path, "bytes": size} for path, size in self.sizes.items()],
            "deleted": list(self.deleted),
            "file_count": len(self.sizes),
            "project_files": self.project_files,
            "total_bytes": self.total_bytes,
            "limits": {
                "for": self.limits_for,
                **self.limits,
                **({} if self.max_total_bytes is None else {"asked_bytes": self.max_total_bytes}),
                **(
                    {} if self.max_file_bytes is None else {"asked_file_bytes": self.max_file_bytes}
                ),
            },
            "ignored_lean_files": self.ignored,
            "ignore_files": list(self.ignore_files),
            "problems": list(self.problems),
            "notes": list(self.notes),
            **({"notices": list(self.notices)} if self.notices else {}),
        }


def plan_upload(
    root: str | Path,
    *,
    max_file_bytes: int | None = None,
    max_total_bytes: int | None = None,
    environment_files: Collection[str] = (),
    base: Mapping[str, str] | None = None,
    directories: Collection[str] | None = None,
    lake: bool | None = None,
    change_limits: ChangeLimits = DEFAULT_CHANGE_LIMITS,
) -> UploadPlan:
    """Preview every selected file and problem, without retaining file contents.

    With a connection's ``base``, the files that differ from it; without one, every
    file. Paths matching the project's top-level ``.gitignore`` or ``.leanwarpignore``
    are skipped, as git would skip them, and so are the ``environment_files`` and the
    files of path dependencies in ``directories`` (by default, those the lock names).
    ``max_file_bytes`` and ``max_total_bytes`` bound the files more tightly than the
    service does. ``lake`` says whether it is a Lake project; by default, whether it
    has a lakefile now. ``change_limits`` are the service's, if known.
    """
    sources = read_sources(
        root,
        base=base,
        supplied=environment_files,
        confirm=False,
        directories=directories,
        lake=lake,
        change_limits=change_limits,
    )
    problems = list(sources.problems)
    changed = [path for path, digest in sources.changes.items() if digest is not None]
    if sources.whole and base is None:
        listing = Listing(sources.files)
        changed = list(sources.files)
        total = sum(size for _, size in sources.files.values())
        limits = {"files": MAX_BASE_FILES, "bytes": MAX_BASE_BYTES, "file_bytes": MAX_FILE_BYTES}
        limits_for = "every file of the project, which the first connect sends for its base"
        check: Callable[[], None] = listing.refuse_oversize
    else:
        total = sources.stored_bytes
        limits = {"files": change_limits.paths, "bytes": change_limits.bytes}
        limits_for = (
            "the project's files" if base is None else "the files that differ from the base"
        )
        check = sources.refuse_oversize
    try:
        check()
    except LeanWarpError as error:
        problems.append(str(error))
    sizes = {path: sources.files[path][1] for path in changed}
    if (bound := _local_bound(sizes, max_file_bytes, max_total_bytes)) is not None:
        problems.append(bound)
    # A file in a left-out directory is ignored too.
    ignored_below, unreadable = _ignored_lean_files(sources)
    return UploadPlan(
        sizes=sizes,
        deleted=tuple(path for path, digest in sources.changes.items() if digest is None),
        project_files=len(sources.files),
        project_bytes=sum(size for _, size in sources.files.values()),
        total_bytes=total,
        limits=limits,
        limits_for=limits_for,
        ignored=sources.ignored + ignored_below,
        ignore_files=sources.ignore_files,
        problems=tuple(problems),
        notes=tuple(unreadable),
        max_total_bytes=max_total_bytes,
        max_file_bytes=max_file_bytes,
    )


_MODULE_PATH = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z_][A-Za-z0-9_]*)*\.lean")


def module_path_problem(relative: str, source_dirs: Collection[str] = ()) -> str | None:
    """Why a check cannot name this file, or None. ``source_dirs`` are the directories
    below the project that its build says its libraries name modules from (Lake's
    `srcDir`): a file below one is checked by its path from there."""
    if relative == "lakefile.lean":
        return "lakefile.lean is a Lake configuration file, not a Lean module"
    module_root = relative.split("/", 1)[0].removesuffix(".lean")
    if module_root in RESERVED_MODULE_ROOTS:
        return (
            f"{relative} cannot be checked: it is under {module_root}, a module root reserved "
            "for Lean and its libraries"
        )
    for directory in source_dirs:
        if relative.startswith(f"{directory}/") and (
            module_path_problem(relative[len(directory) + 1 :]) is None
        ):
            return None
    if len(relative) <= MAX_MODULE_PATH and _MODULE_PATH.fullmatch(relative) is not None:
        return None
    return (
        f"{relative} cannot be checked: a checked file is a Lean module path of ASCII letters, "
        f"digits and underscores, at most {MAX_MODULE_PATH} characters, from the project's "
        "folder or from "
        "a library's source directory (its `srcDir`) as the project's build reported it"
    )


# Lean headers contain whitespace-separated imports, including nested comments.
# Match tokens without consuming the declaration body or text inside strings.
_HEADER_COMPONENT = re.compile(r"[^\W\d]\w*|«[^»]+»")
_HEADER_IDENTIFIER = re.compile(
    rf"(?:{_HEADER_COMPONENT.pattern})(?:\.(?:{_HEADER_COMPONENT.pattern}))*"
)
_HEADER_TOKEN = re.compile(rf"{_HEADER_IDENTIFIER.pattern}|\S")
_HEADER_WORDS = {"module", "prelude", "public", "private", "meta", "import", "all"}
# An import named plainly: ASCII components, or quoted ones. Lean's identifiers take
# more (subscripts, `!`, `?`, letterlike symbols), where where one ends is not read here.
_PLAIN_IMPORT = re.compile(
    r"(?:[A-Za-z_][A-Za-z0-9_]*|«[^»]+»)(?:\.(?:[A-Za-z_][A-Za-z0-9_]*|«[^»]+»))*"
)


def _header_imports(source: str) -> list[tuple[str, ...]]:
    """Read only Lean's header, skipping line and nested block comments: each import's
    components, as the path below a source directory names them."""
    return read_header(source)[0]


def read_header(source: str) -> tuple[list[tuple[str, ...]], bool, int]:
    """The imports `_header_imports` reads, whether those are all the header's (false
    when an import was skipped, as one this cannot name), and where the last one's
    name ends."""
    modules: list[tuple[str, ...]] = []
    imports_end = 0
    complete = True
    importing = False
    position = 0
    while position < len(source):
        if source[position].isspace():
            position += 1
            continue
        if source.startswith("--", position):
            end = source.find("\n", position + 2)
            position = len(source) if end < 0 else end + 1
            continue
        if source.startswith("/-", position):
            end = block_comment_end(source, position)
            position = len(source) if end < 0 else end
            continue
        token = _HEADER_TOKEN.match(source, position)
        if token is None:
            complete = complete and not importing
            break
        word = token.group()
        position = token.end()
        # `all` follows `import`; anywhere else it is a library's command.
        if word in _HEADER_WORDS and (importing or word != "all"):
            importing = word in {"import", "all"}
        elif importing and _HEADER_IDENTIFIER.fullmatch(word):
            importing = False
            imports_end = position
            if position < len(source) and not (
                source[position].isspace() or source.startswith(("--", "/-"), position)
            ):
                # Lean's identifier goes on past what this reads (`Foo'`, `x₁`): which
                # module it names is not known here, and Lake names a bad import.
                while position < len(source) and not source[position].isspace():
                    position += 1
                complete = False
                continue
            # Each Lean import consumes one identifier, including quoted
            # components such as Foo.«Bar»; one no path can hold is consumed too.
            parts = tuple(
                part[1:-1] if part.startswith("«") else part
                for part in _HEADER_COMPONENT.findall(word)
            )
            if all(part not in (".", "..") and "/" not in part for part in parts):
                modules.append(parts)
            else:
                complete = False
            if _PLAIN_IMPORT.fullmatch(word) is None:
                complete = False
        else:
            complete = complete and not importing
            break
    return modules, complete and not importing, imports_end


def _omitted(path: str, ignored_by: Callable[[str], bool]) -> bool:
    """Whether an ignore rule leaves out this path, or a directory above it."""
    if ignored_by(path):
        return True
    parts = path.split("/")
    if "" in parts or "." in parts:
        # Not a plain relative path: its directories as a path names them.
        parents = [parent.as_posix() for parent in Path(path).parents if parent != Path(".")]
    else:
        parents = ["/".join(parts[:end]) for end in range(len(parts) - 1, 0, -1)]
    return any(ignored_by(f"{parent}/") for parent in parents)


# The module roots the supported Lean toolchains supply.
_TOOLCHAIN_ROOTS = frozenset(
    {"Init", "Std", "Lean", "Lake", "LakeMain", "Leanc", "LeanChecker", "LeanExport", "LeanIR"}
)


def _note_imports(
    sources: Sources, relative: str, source: str, ignored_by: Callable[[str], bool]
) -> None:
    """Note the imports an ignore rule may leave out, read while one bounded file is in
    memory: each whose file at the project's top an ignore rule leaves out, unless the
    toolchain supplies it, and among those, each such file there is (`_left_out`
    settles them). A best-effort guard: a file elsewhere that ends like the import is
    no evidence Lake reads it (the import may be the toolchain's), and Lake names an
    import it cannot find itself."""
    for parts in dict.fromkeys(_header_imports(source)):
        module, name = ".".join(parts), "/".join(parts) + ".lean"
        if parts[0] not in _TOOLCHAIN_ROOTS and _omitted(name, ignored_by):
            sources.ignorable.append((relative, module, name))
            if (sources.root / name).is_file():
                sources.left_out.append((relative, module, name))


def _left_out(
    sources: Sources, dependencies: Collection[str], supplied: Collection[str]
) -> list[str]:
    """The imports an ignore rule leaves out: those no uploaded file could be, below
    any directory (another library's `srcDir` among them), nor a file the
    environment supplies, a path dependency's or a fetched package's."""

    def held(files: Iterable[str], name: str) -> bool:
        return any(file == name or file.endswith(f"/{name}") for file in files)

    left = [entry for entry in sources.left_out if not held(sources.files, entry[2])]
    if left:
        # Read only when an import is in doubt: a package may be large.
        supplying = _dependency_files(sources.root, dependencies)
        if supplying is None:
            # A locked Git package whose commit cannot be read here may supply it.
            return []
        elsewhere = [*supplied, *supplying]
        left = [entry for entry in left if not held(elsewhere, entry[2])]
    return [
        f"{relative} imports {module}, but an ignore rule in .gitignore or "
        f".leanwarpignore leaves out {path}. Change the rule so it is uploaded; "
        "`leanwarp files` shows the result"
        for relative, module, path in left
    ]


def _dependency_files(project: Path, directories: Collection[str]) -> list[str] | None:
    """The files the project's dependencies supply, relative to the project: each
    path dependency's as its snapshot sends it (its own ignore rules apply), beside
    the project as well, and each Git package's as the lock's commit holds them.
    None when a Git package's commit cannot be read here."""
    files: list[str] = []
    trees = set(directories)
    with suppress(ProjectError):
        trees.update(_path_dependencies(project))
    for tree in sorted(trees):
        # A tree that cannot be sent supplies nothing.
        with suppress(ProjectError, OSError):
            _, _, captured = _snapshot(project.parts[1:], tree)
            files.extend(f"{tree}/{path}" for path in captured)
    # A package the lock no longer names is never fetched again.
    with suppress(ProjectError):
        for tree, commit in _locked_commits(project):
            if tree not in trees:
                committed = _committed_files(project / tree, commit)
                if committed is None:
                    return None
                files.extend(f"{tree}/{name}" for name in committed)
    return files
