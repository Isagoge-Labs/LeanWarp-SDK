"""Lakefile options, the dependency fingerprint and what discovery leaves out.

`sources` reads the project's own Lean files. The project's environment, built from
its toolchain, lakefile and lockfile, supplies Lean and every dependency.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pathspec import GitIgnoreSpec

from . import _toml
from ._dependencies import dependency_fingerprint as dependency_fingerprint
from .errors import ProjectError

_EXCLUDED = {".git", ".lake", ".env", ".ssh", ".aws", ".venv", "node_modules", "vendor"}
# Lake's configuration files, in the order it selects them: the first present is read.
LAKEFILES = ("lakefile.lean", "lakefile.toml")


# Lean options LeanWarp applies from a lakefile. Others can skip kernel checks, lift
# execution limits or hide the warnings proof checking relies on.
LEAN_OPTION_NAMES = frozenset(
    {
        "autoImplicit",
        "relaxedAutoImplicit",
        "maxSynthPendingDepth",
        "maxHeartbeats",
        "maxRecDepth",
        "synthInstance.maxHeartbeats",
        "synthInstance.maxSize",
        "structureDiamondWarning",
    }
)
LEAN_OPTION_PREFIXES = ("pp.", "linter.", "backward.")
# Module roots the service reserves for Lean and the libraries environments build.
RESERVED_MODULE_ROOTS = frozenset(
    {
        "Init",
        "Lean",
        "Lake",
        "Std",
        "Mathlib",
        "Aesop",
        "Batteries",
        "Qq",
        "ProofWidgets",
        "ImportGraph",
        "LeanSearchClient",
        "Plausible",
    }
)
# One literal `LeanOption`, such as ⟨`maxSynthPendingDepth, .ofNat 3⟩. A string value
# is the placeholder `_lean_skeleton` leaves for a string literal.
_LAKEFILE_OPTION = re.compile(
    r"⟨\s*`([A-Za-z_][A-Za-z0-9_.]*)\s*,\s*\(?\s*(?:\.of(?:Nat|Bool|String)\s+)?"
    r"(true|false|[0-9]+|\"[0-9]+\")\s*\)?\s*⟩"
)
_LAKEFILE_TARGET = re.compile(r"(?:@\[[^\]]*\]\s*)*(package|lean_lib|lean_exe)\b")
# A definition without parameters, whose name a field can refer to.
_LAKEFILE_DEFINITION = re.compile(
    r"(?:@\[[^\]]*\]\s*)*(?:(?:private|protected|noncomputable)\s+)*(?:abbrev|def)\s+"
    r"([A-Za-z_][A-Za-z0-9_']*)\s*(?::([^\n]*?))?:=(.*)",
    re.DOTALL,
)
_LAKEFILE_FIELD = re.compile(
    r"^([ \t]+)(leanOptions|moreLeanArgs|weakLeanArgs)\s*:=(.*)$", re.MULTILINE
)
# A literal list of string placeholders, the only Lean arguments read.
_LAKEFILE_STRINGS = re.compile(r'#\[\s*(?:"[0-9]+"\s*(?:,\s*"[0-9]+"\s*)*)?\]')
_LEAN_ARGUMENTS = ("moreLeanArgs", "weakLeanArgs")


def _has_lean_files(project: Path) -> bool:
    """Find a source below the root without following links or an unbounded tree."""
    visited = 0
    for directory, directories, files in os.walk(project, followlinks=False):
        visited += len(directories) + len(files) + 1
        if visited > 10_000:
            raise ProjectError("project discovery exceeds 10000 entries; pass a narrower --project")
        directories[:] = sorted(
            name
            for name in directories
            if name not in _EXCLUDED
            and not name.startswith(".")
            and not (Path(directory) / name).is_symlink()
        )
        if any(
            name.endswith(".lean")
            and not name.startswith(".")
            and name != "lakefile.lean"
            and (Path(directory) / name).is_file()
            and not (Path(directory) / name).is_symlink()
            for name in files
        ):
            return True
    return False


@dataclass(frozen=True)
class ProjectLeanOptions:
    """The Lean options a lakefile sets: those LeanWarp applies, and the names it does not."""

    applied: dict[str, bool | int | str]
    ignored: tuple[str, ...]

    def public(self) -> dict[str, Any]:
        return {"lean_options": self.applied, "lean_options_ignored": list(self.ignored)}


def _lakefile_bytes(project: Path, name: str) -> bytes | None:
    try:
        descriptor = os.open(project / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            return None
        return source.read(1024 * 1024 + 1)


def _lakefile_text(raw: bytes | None) -> str | None:
    if raw is None or len(raw) > 1024 * 1024:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _flattened(table: Mapping[str, Any], prefix: str = "") -> Iterator[tuple[str, Any]]:
    for name, value in table.items():
        if isinstance(value, dict):
            yield from _flattened(value, f"{prefix}{name}.")
        else:
            yield f"{prefix}{name}", value


def _option_assignments(value: Any) -> Iterator[tuple[str, Any]]:
    """The options in a ``leanOptions`` value: a table or an array, as Lake accepts."""
    if isinstance(value, dict):
        yield from _flattened(value)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                item = [item.get("name"), item.get("value")]
            if isinstance(item, list) and len(item) == 2 and isinstance(item[0], str):
                yield item[0], item[1]


# A lakefile's options: the package's, each Lean target's (a library or an executable,
# which Lake builds with its own), and whether all could be read.
_LakefileOptions = tuple[list[tuple[str, Any]], list[list[tuple[str, Any]]], bool]


def _sets_options_by_argument(arguments: object) -> bool:
    """Whether Lean arguments may set an option: `-D`, alone or among clustered short options."""
    return isinstance(arguments, list) and any(
        isinstance(argument, str) and re.match(r"-[^-=]*D", argument) is not None
        for argument in arguments
    )


def _toml_options(text: str) -> _LakefileOptions:
    try:
        lakefile = _toml.loads(text)
    except _toml.TOMLDecodeError:
        return [], [], True
    libraries = [
        target
        for kind in ("lean_lib", "lean_exe")
        if isinstance(listed := lakefile.get(kind), list)
        for target in listed
        if isinstance(target, dict)
    ]
    readable = not any(
        _sets_options_by_argument(table.get(key))
        for table in (lakefile, *libraries)
        for key in _LEAN_ARGUMENTS
    )
    return (
        list(_option_assignments(lakefile.get("leanOptions"))),
        [list(_option_assignments(library.get("leanOptions"))) for library in libraries],
        readable,
    )


def _lean_skeleton(text: str) -> tuple[str, list[str]] | None:
    """Lean source with comments as blanks, each string literal replaced by `"<index>"`.

    The strings come back in order. None for source this reader cannot follow
    confidently: an unterminated comment or string, a raw string or an escape.
    """
    kept: list[str] = []
    strings: list[str] = []
    index, depth = 0, 0
    while index < len(text):
        if depth:
            if text.startswith("/-", index):
                depth, index = depth + 1, index + 2
            elif text.startswith("-/", index):
                depth, index = depth - 1, index + 2
            else:
                kept.append("\n" if text[index] == "\n" else "")
                index += 1
        elif text.startswith("'\"'", index):
            kept.append("'\"'")
            index += 3
        elif text[index] == '"':
            end = text.find('"', index + 1)
            if end < 0 or "\\" in text[index + 1 : end] or text[index - 1 : index] in {"r", "#"}:
                return None
            strings.append(text[index + 1 : end])
            kept.append(f'"{len(strings) - 1}"')
            index = end + 1
        elif text.startswith("--", index):
            end = text.find("\n", index)
            index = len(text) if end < 0 else end
            kept.append(" ")
        elif text.startswith("/-", index):
            # A comment still separates tokens, as it does for Lean.
            depth, index = 1, index + 2
            kept.append(" ")
        else:
            kept.append(text[index])
            index += 1
    return None if depth else ("".join(kept), strings)


def _bracket_depth(text: str) -> int:
    return sum(text.count(c) for c in "([{⟨") - sum(text.count(c) for c in ")]}⟩")


def _top_level_parts(expression: str, separator: str) -> list[str]:
    """``expression`` split at each ``separator`` outside brackets."""
    parts, depth, start, index = [], 0, 0, 0
    while index < len(expression):
        if expression[index] in "([{⟨":
            depth += 1
        elif expression[index] in ")]}⟩":
            depth -= 1
        elif depth == 0 and expression.startswith(separator, index):
            parts.append(expression[start:index])
            start = index = index + len(separator)
            continue
        index += 1
    return [*parts, expression[start:]]


def _lean_option_list(
    expression: str,
    definition: Callable[[str], tuple[bool, list[tuple[str, Any]] | None]],
    strings: Sequence[str],
) -> list[tuple[str, Any]] | None:
    """The options an expression lists, or None if any part of it cannot be read.

    ``definition(name)`` says whether ``name`` is a definition the expression can
    use, and its options."""
    found: list[tuple[str, Any]] = []
    for part in (part.strip() for part in _top_level_parts(expression, "++")):
        known, listed = definition(part)
        if known:
            if listed is None:
                return None
            found += listed
        elif part.startswith("#[") and part.endswith("]"):
            for item in (item.strip() for item in _top_level_parts(part[2:-1], ",")):
                match = _LAKEFILE_OPTION.fullmatch(item) if item else None
                if item and match is None:
                    return None
                if match is not None:
                    value = match[2]
                    found.append(
                        (
                            match[1],
                            strings[int(value[1:-1])]
                            if value[0] == '"'
                            else value == "true"
                            if value in {"true", "false"}
                            else int(value),
                        )
                    )
        else:
            return None
    return found


def _lean_options(text: str) -> _LakefileOptions:
    """The options a Lean lakefile's package and targets set, read without running it.

    Only a narrow form is read: top-level `package`, `lean_lib` and `lean_exe` declarations
    whose indented `leanOptions` fields are literal lists, `++` and earlier in-file
    `Array LeanOption` definitions without parameters, and whose Lean arguments are
    literal strings without `-D`. Anything else that could set an option, such as an unresolved
    or namespaced name, a computed argument or a declaration this reader does not
    find, makes the whole file unreadable: no option's value could then be certain.
    """
    skeleton = _lean_skeleton(text.replace("\r\n", "\n"))
    if skeleton is None:
        return [], [], False
    source, strings = skeleton
    declarations: list[str] = []
    for line in source.splitlines(keepends=True):
        if line.strip() and not line[0].isspace():
            declarations.append(line)
        elif declarations:
            declarations[-1] += line
    named = [m for m in map(_LAKEFILE_DEFINITION.match, declarations) if m is not None]
    names = Counter(match[1] for match in named)
    # Lake's own header opens only Lake's namespaces, where a unique local definition
    # of the type a field takes is still the one Lean uses. Any other scope change
    # could make a name mean something else.
    unscoped = re.sub(r"^open Lake DSL[ \t]*$", "", source, flags=re.MULTILINE)
    scoped = re.search(r"\b(?:namespace|section|open|export)\b", unscoped) is not None
    # Each usable definition's declaration index and expression. One is read once,
    # only when an option field uses it, as its options (None if unreadable); a name
    # refers only to an earlier declaration, as in Lean.
    written: dict[str, tuple[int, str]] = {}
    read: dict[str, list[tuple[str, Any]] | None] = {}

    def before(index: int) -> Callable[[str], tuple[bool, list[tuple[str, Any]] | None]]:
        def definition(name: str) -> tuple[bool, list[tuple[str, Any]] | None]:
            entry = written.get(name)
            if entry is None or entry[0] >= index:
                return False, None
            if name not in read:
                read[name] = _lean_option_list(entry[1], before(entry[0]), strings)
            return True, read[name]

        return definition

    package: list[tuple[str, Any]] = []
    libraries: list[list[tuple[str, Any]]] = []
    fields = targets = 0
    readable = True
    for index, declaration in enumerate(declarations):
        target = _LAKEFILE_TARGET.match(declaration)
        if target is None:
            definition = _LAKEFILE_DEFINITION.match(declaration)
            if (
                definition is not None
                and not scoped
                and names[definition[1]] == 1
                and (definition[2] or "").strip() == "Array LeanOption"
            ):
                written[definition[1]] = index, definition[3].strip()
            continue
        targets += 1
        options: list[tuple[str, Any]] = []
        lines = declaration.splitlines()
        for field in _LAKEFILE_FIELD.finditer(declaration):
            fields += 1
            indent = len(field[1])
            value, depth = [field[3]], _bracket_depth(field[3])
            for line in lines[declaration[: field.start()].count("\n") + 1 :]:
                if depth <= 0 and line.strip() and len(line) - len(line.lstrip()) <= indent:
                    break
                value.append(line)
                depth += _bracket_depth(line)
            expression = " ".join(value).strip()
            if field[2] != "leanOptions":
                literal = _LAKEFILE_STRINGS.fullmatch(expression) is not None
                readable = (
                    readable
                    and literal
                    and not _sets_options_by_argument(
                        [strings[int(index)] for index in re.findall(r'"([0-9]+)"', expression)]
                    )
                )
                continue
            listed = _lean_option_list(expression, before(index), strings)
            readable = readable and listed is not None
            options += listed or []
        if target[1] == "package":
            package += options
        else:
            libraries.append(options)
    # Every target and every field that can set an option must be one read above:
    # an indented declaration or an inline field would otherwise go unseen.
    readable = (
        readable
        and targets == len(re.findall(r"\b(?:package|lean_lib|lean_exe)\b", source))
        and fields == len(re.findall(r"\b(?:leanOptions|moreLeanArgs|weakLeanArgs)\b", source))
    )
    return package, libraries, readable


def _supported_lean_option(name: str, value: Any) -> bool:
    bare = name.removeprefix("weak.")
    return (
        (bare in LEAN_OPTION_NAMES or bare.startswith(LEAN_OPTION_PREFIXES))
        and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*", bare) is not None
        and (
            type(value) is bool
            or (type(value) is int and 0 <= value < 2**63)
            or (type(value) is str and len(value.encode("utf-8")) <= 256 and value.isprintable())
        )
    )


def project_lean_options(root: str | Path) -> ProjectLeanOptions:
    """The Lean options the project's lakefile sets, read without executing it: the
    lakefile Lake selects, never through a link. One that cannot be read sets
    options this cannot see.

    Lake builds each library and executable with the package's options and then
    its own, the later value of an option winning. LeanWarp checks every file with
    one set of options, so it applies an option only where every target builds with the same
    value. Any other option is reported, and if any option the lakefile sets cannot
    be read, none is applied: an unread override could change any of them.
    """
    project = Path(root)
    # The lakefile Lake selects: a link that leads nowhere is none.
    name = next((name for name in LAKEFILES if (project / name).is_file()), None)
    if name is None:
        return ProjectLeanOptions({}, ())
    return lakefile_lean_options(name, _lakefile_bytes(project, name))


def lakefile_lean_options(name: str, raw: bytes | None) -> ProjectLeanOptions:
    """The Lean options of the lakefile ``name`` holding ``raw``, as
    ``project_lean_options`` reads them; None is a lakefile that cannot be read."""
    text = _lakefile_text(raw)
    if text is None:
        return ProjectLeanOptions({}, ("leanOptions",))
    read = _toml_options if name == "lakefile.toml" else _lean_options
    try:
        package, libraries, complete = read(text)
    except RecursionError:
        # Definitions nested deeper than this reader follows.
        return ProjectLeanOptions({}, ("leanOptions",))
    scopes = [dict(package + library) for library in libraries] or [dict(package)]
    named = set().union(*scopes)
    applied = {
        name: scopes[0][name]
        for name in named
        if complete
        and all(name in scope for scope in scopes)
        and len({json.dumps(scope[name]) for scope in scopes}) == 1
        and _supported_lean_option(name, scopes[0][name])
    }
    ignored = named - set(applied) | (set() if complete else {"leanOptions"})
    return ProjectLeanOptions(applied, tuple(sorted(ignored)))


def listed_toolchains(versions: Mapping[str, Any], *, require_mathlib: bool = False) -> list[str]:
    """Served Lean toolchains, optionally only those with ready-built Mathlib."""
    return sorted(
        row["lean_toolchain"]
        for row in versions.get("toolchains", [])
        if isinstance(row, Mapping)
        and isinstance(row.get("lean_toolchain"), str)
        and (not require_mathlib or bool(row.get("public_mathlib_commits")))
    )


def newest_toolchain(toolchains: Sequence[str]) -> str | None:
    """The newest stable Lean version among served toolchains, for plain files."""
    releases: list[tuple[tuple[int, int, int], str]] = []
    for toolchain in toolchains:
        match = re.fullmatch(
            r"leanprover/lean4:v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", toolchain
        )
        if match is not None:
            major, minor, patch = match.groups()
            releases.append(((int(major), int(minor), int(patch)), toolchain))
    return max(releases)[1] if releases else None


#: Ignore files read from the project's top level, in order; later patterns win.
IGNORE_FILES = (".gitignore", ".leanwarpignore")
_IGNORE_FILE_BYTES = 64 * 1024


def _ignore_matcher(texts: Mapping[str, bytes]) -> Callable[[str], bool]:
    """A matcher for paths relative to a directory, from its top-level ignore files
    in ``IGNORE_FILES`` order, each read to at most one byte past the limit."""
    lines: list[str] = []
    for name, raw in texts.items():
        if len(raw) > _IGNORE_FILE_BYTES:
            raise ProjectError(f"{name} is larger than 64 KiB")
        try:
            lines.extend(raw.decode("utf-8").splitlines())
        except UnicodeDecodeError as error:
            raise ProjectError(f"{name} is not UTF-8 text") from error
    return GitIgnoreSpec.from_lines(lines).match_file
