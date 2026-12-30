"""Lakefile options, the dependency fingerprint and what discovery leaves out.

`sources` reads the project's own Lean files. The project's environment, built from
its toolchain, lakefile and lockfile, supplies Lean and every dependency.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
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
        "doc.verso",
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
    r"⟨\s*`([A-Za-z_][A-Za-z0-9_.]*)\s*,\s*(?:\(?\s*(?:\.of(?:Nat|Bool|String)\s+)?"
    r"(true|false|[0-9]+|\"[0-9]+\")\s*\)?"
    # Or with its type written, as `(2000 : Nat)`.
    r"|\(\s*(true|false|[0-9]+|\"[0-9]+\")\s*:\s*(Nat|Bool|String)\s*\))\s*⟩"
)
# A `lakefile.lean`'s package declaration, and a name Lake writes in its manifest as it is.
_PACKAGE_DECLARATION = re.compile(
    r"^(?:@\[[^\]]*\]\s*)*package\s+(?:«([^»]*)»|([^\s«]+))", re.MULTILINE
)
_PACKAGE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_LAKEFILE_TARGET = re.compile(r"(?:@\[[^\]]*\]\s*)*(package|lean_lib|lean_exe)\b")
# A definition without parameters, whose name a field can refer to.
_LAKEFILE_DEFINITION = re.compile(
    r"(?:@\[[^\]]*\]\s*)*(?:(?:private|protected|noncomputable)\s+)*(?:abbrev|def)\s+"
    r"([A-Za-z_][A-Za-z0-9_']*)\s*(?::([^\n]*?))?:=(.*)",
    re.DOTALL,
)
_LAKEFILE_FIELD = re.compile(
    r"^([ \t]+)(leanOptions|moreLeanArgs|weakLeanArgs|srcDir|roots|globs|root)\s*:=(.*)$",
    re.MULTILINE,
)
# A literal list of string placeholders, the only Lean arguments read.
_LAKEFILE_STRINGS = re.compile(r'#\[\s*(?:"[0-9]+"\s*(?:,\s*"[0-9]+"\s*)*)?\]')
# Lean's arguments, in the order Lake passes them.
_LEAN_ARGUMENTS = ("weakLeanArgs", "moreLeanArgs")
# An argument that sets one option, as Lean reads it.
_OPTION_ARGUMENT = re.compile(r"-D([^=]+)=(.*)", re.DOTALL)
# The fields that say which modules a target holds.
_HOLDING_FIELDS = ("srcDir", "roots", "globs", "root")
# A quoted name with a dot in it names no file this reader can tell.
_LAKEFILE_NAME = re.compile(r"\s+(?:«([^».]+)»|([^\W\d][\w.'!?]*))(?=\s|$)")
# A module, or a glob of them, as a `lakefile.toml` writes it: `A.B`, `A.+` (the modules
# below `A`) or `A.*` (`A` too). One whose name is no identifier has no dots.
_MODULE_GLOB = re.compile(r"((?:[^\W\d][\w'!?]*\.)*[^\W\d][\w'!?]*|[^.«»]+)(\.[+*])?")
# The same as a `lakefile.lean` writes it.
_LAKEFILE_GLOB = re.compile(
    r"(?:(?:Glob)?\.(one|submodules|andSubmodules)\s+)?"
    r"`((?:[^\W\d][\w'!?]*\.)*[^\W\d][\w'!?]*)(\.[+*])?"
)
_GLOB_SUFFIX = {"one": "", "submodules": ".+", "andSubmodules": ".*"}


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
class _Glob:
    """Modules by name: the one named, those below it, or both."""

    name: tuple[str, ...]
    itself: bool
    below: bool

    def selects(self, module: tuple[str, ...]) -> bool:
        if module == self.name:
            return self.itself
        return self.below and module[: len(self.name)] == self.name


@dataclass(frozen=True)
class _Target:
    """A library or executable, which Lake builds with its own options."""

    name: str
    options: ProjectLeanOptions
    # Its source directory, as a prefix of its files' paths, and the modules it holds
    # below it; None when the lakefile does not say plainly, so it may hold any file.
    modules: tuple[str, tuple[_Glob, ...]] | None
    executable: bool = False

    def may_hold(self, path: str) -> bool:
        if self.modules is None:
            return True
        directory, globs = self.modules
        if not path.startswith(directory):
            return False
        module = tuple(path[len(directory) :].removesuffix(".lean").split("/"))
        return any(glob.selects(module) for glob in globs)


@dataclass(frozen=True)
class ProjectLeanOptions:
    """The Lean options a lakefile sets: those LeanWarp applies, and the names it does not.

    They are those every library and executable builds with, for a file that none of
    them holds; ``of`` gives a file's own."""

    applied: dict[str, bool | int | str]
    ignored: tuple[str, ...]
    # The libraries and executables, where they build with different options.
    targets: tuple[_Target, ...] = ()
    # Whether `warningAsError` is set, which is never sent to Lean: a draft's `sorry`
    # must stay a warning. A check's result applies it instead (`outcome.warnings_as_errors`).
    warning_as_error: bool = False

    def of(self, path: object) -> ProjectLeanOptions:
        """The options to check the file at ``path`` with: those of the library that
        holds it, as Lake builds it. These, for a file in none, or that several might hold
        which build with different options, and for a proof in no file."""
        if not isinstance(path, str):
            return self
        held = [target for target in self.targets if target.may_hold(path)]
        known = any(target.modules is not None for target in held)
        alike = len({target.options.identity for target in held}) == 1
        return held[0].options if known and alike else self

    def check_names(self) -> None:
        """Refuse an atomic dotted key before a check can pass without Lake's option."""
        for name in self.ignored:
            if (
                re.search(r"«[^»]*\.[^»]*»", name)
                and not name.startswith("weak.")
                # For a file in no target, ignored also lists other libraries'
                # own options. Only their shared options apply here.
                and all(name in target.options.ignored for target in self.targets)
            ):
                raise ProjectError(
                    f"lakefile.toml sets the unknown Lean option {name}. "
                    "Leave dotted option names unquoted in leanOptions."
                )

    def of_libraries(self) -> ProjectLeanOptions:
        """The options every library builds with at the same value, whatever an
        executable does: those for work on modules of several."""
        own = [target.options for target in self.targets if not target.executable]
        if not own:
            return self
        first, *others = own
        applied = {
            name: value
            for name, value in first.applied.items()
            if all(json.dumps(value) == json.dumps(it.applied.get(name)) for it in others)
        }
        named = {name for it in own for name in (*it.applied, *it.ignored)}
        return ProjectLeanOptions(applied, tuple(sorted(named - applied.keys())))

    def groups(self, paths: Sequence[str]) -> list[list[str]]:
        """``paths`` by the options each is checked with, in order: one operation
        checks files with one set."""
        groups: dict[str, list[str]] = {}
        for path in paths:
            groups.setdefault(json.dumps(self.of(path).applied, sort_keys=True), []).append(path)
        return list(groups.values())

    @property
    def identity(self) -> str:
        """Equal only for the same options: as JSON, where `1` is not `true`."""
        return json.dumps([self.applied, self.ignored, self.warning_as_error], sort_keys=True)

    def public(self) -> dict[str, Any]:
        return {
            "lean_options": self.applied,
            "lean_options_ignored": list(self.ignored),
            **(
                {"library_lean_options": {t.name: t.options.public() for t in self.targets}}
                if self.targets
                else {}
            ),
        }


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
        # TOML has already nested unquoted dots. A dot still in a key belongs
        # to one Lake Name component, even in the middle of a longer name.
        if "." in name:
            name = f"«{name}»"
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
# which Lake builds with its own), and whether all could be read. Each comes with the
# fields that name it, its modules and its Lean arguments, as a `lakefile.toml` gives them.
_Declared = tuple[list[tuple[str, Any]], Mapping[str, Any]]
_LakefileOptions = tuple[_Declared, list[_Declared], bool]


def _held_modules(
    package: Mapping[str, Any], target: Mapping[str, Any]
) -> tuple[str, tuple[_Glob, ...]] | None:
    """The modules Lake takes the ``target`` of ``package`` to hold, below its source
    directory; None if a field that says so cannot be read."""

    def listed(value: Any) -> list[Any]:
        return value if isinstance(value, list) else [value]

    if target["executable"]:
        # An executable holds its root alone.
        roots, globs = [], listed(target.get("root", target.get("name")))
    else:
        roots = listed(target.get("roots", target.get("name")))
        globs = listed(target.get("globs", roots))
    directories = [package.get("srcDir", "."), target.get("srcDir", ".")]
    if not all(isinstance(value, str) for value in (*roots, *globs, *directories)):
        return None
    directory = posixpath.normpath(posixpath.join(*directories))
    named = [_MODULE_GLOB.fullmatch(value) for value in (*roots, *globs)]
    if directory.startswith("/") or None in named:
        return None
    parsed = [
        _Glob(tuple(match[1].split(".")), match[2] != ".+", match[2] is not None)
        for match in named
        if match is not None
    ]
    selected = parsed[len(roots) :]
    # A library also holds what is below a root its globs select.
    below = [
        _Glob(root.name, True, True)
        for root in parsed[: len(roots)]
        if any(glob.selects(root.name) for glob in selected)
    ]
    return "" if directory == "." else f"{directory}/", (*selected, *below)


def _argument_options(target: Mapping[str, Any], field: str) -> list[tuple[str, Any]] | None:
    """The options a target's Lean arguments in ``field`` set, each written
    `-Dname=value`; None if one may set an option otherwise, such as `-D` alone or among
    clustered short options."""
    found: list[tuple[str, Any]] = []
    arguments = target.get(field)
    for argument in arguments if isinstance(arguments, list) else ():
        if not isinstance(argument, str) or re.match(r"-[^-=]*D", argument) is None:
            continue
        if (option := _OPTION_ARGUMENT.fullmatch(argument)) is None:
            return None
        # Lean reads the text by the option's type: these are a `Bool` or a `Nat`.
        text = option[2]
        value: Any = (
            text == "true"
            if text in {"true", "false"}
            else int(text)
            if re.fullmatch(r"[0-9]+", text)
            else text
        )
        found.append((option[1], value))
    return found


def _toml_options(text: str) -> _LakefileOptions:
    try:
        lakefile = _toml.loads(text)
    except _toml.TOMLDecodeError:
        # Lake accepts some files this parser refuses, so their options go unread.
        return ([], {}), [], False
    libraries = [
        {**target, "executable": kind == "lean_exe"}
        for kind in ("lean_lib", "lean_exe")
        if isinstance(listed := lakefile.get(kind), list)
        for target in listed
        if isinstance(target, dict)
    ]
    return (
        (list(_option_assignments(lakefile.get("leanOptions"))), lakefile),
        [(list(_option_assignments(library.get("leanOptions"))), library) for library in libraries],
        True,
    )


def data_libraries(project: Path, files: Collection[str]) -> dict[str, list[_Glob]]:
    """With data dependencies, each source directory and the globs there that
    need project inputs. Keep other directories too, to resolve indirect imports."""
    if (project / "lakefile.lean").is_file():
        return {}
    text = _lakefile_text(_lakefile_bytes(project, "lakefile.toml"))
    if not text or "needs" not in text:
        return {}
    (_, package), targets, _ = _toml_options(text)
    inputs: set[str] = set()
    for kind in ("input_file", "input_dir"):
        entries = package.get(kind)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(name := entry.get("name"), str):
                continue
            path = entry.get("path", name)
            if isinstance(path, str):
                relative = posixpath.normpath(path)
                if relative not in files and relative not in (
                    *LAKEFILES,
                    "lean-toolchain",
                    "lake-manifest.json",
                ):
                    inputs.add(name)
    libraries: dict[str, list[_Glob]] = {}
    for _, target in targets:
        if target["executable"] or (modules := _held_modules(package, target)) is None:
            continue
        directory, globs = modules
        selected = libraries.setdefault(directory, [])
        needs = target.get("needs")
        if isinstance(needs, list) and any(
            isinstance(name, str) and name in inputs for name in needs
        ):
            selected.extend(globs)
    return libraries if any(libraries.values()) else {}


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
                    value = match[2] or match[3]
                    if match[4] is not None and match[4] != _literal_type(value):
                        return None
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


def _literal_type(value: str) -> str:
    """The type of a literal option value as `_LAKEFILE_OPTION` reads it."""
    return "Bool" if value in {"true", "false"} else "String" if value[0] == '"' else "Nat"


def _lean_modules(field: str, expression: str, strings: Sequence[str]) -> Any:
    """A field that says which modules a target holds, as a `lakefile.toml` writes it;
    None if it is not written plainly."""
    if field == "srcDir":
        literal = re.fullmatch(r'"([0-9]+)"', expression)
        return None if literal is None else strings[int(literal[1])]
    listed = expression.startswith("#[") and expression.endswith("]")
    items = _top_level_parts(expression[2:-1], ",") if listed else [expression]
    globs = [_LAKEFILE_GLOB.fullmatch(item.strip()) for item in items if item.strip()]
    if None in globs:
        return None
    return [
        match[2] + (_GLOB_SUFFIX[match[1]] if match[1] else match[3] or "")
        for match in globs
        if match is not None
    ]


def _lean_options(text: str) -> _LakefileOptions:
    """The options a Lean lakefile's package and targets set, read without running it.

    Only a narrow form is read: top-level `package`, `lean_lib` and `lean_exe` declarations
    whose indented `leanOptions` fields are literal lists, `++` and earlier in-file
    `Array LeanOption` definitions without parameters, and whose Lean arguments are
    literal strings (`_argument_options` reads them). Anything else that could set an
    option, such as an unresolved or namespaced name, a computed argument or a
    declaration this reader does not find, makes the whole file unreadable: no option's
    value could then be certain.
    """
    skeleton = _lean_skeleton(text.replace("\r\n", "\n"))
    if skeleton is None:
        return ([], {}), [], False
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

    package: _Declared = [], {}
    libraries: list[_Declared] = []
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
        named_as = _LAKEFILE_NAME.match(declaration, target.end())
        held: dict[str, Any] = {
            "name": None if named_as is None else named_as[1] or named_as[2],
            "executable": target[1] == "lean_exe",
        }
        lines = declaration.splitlines()
        for field in _LAKEFILE_FIELD.finditer(declaration):
            indent = len(field[1])
            value, depth = [field[3]], _bracket_depth(field[3])
            for line in lines[declaration[: field.start()].count("\n") + 1 :]:
                if depth <= 0 and line.strip() and len(line) - len(line.lstrip()) <= indent:
                    break
                value.append(line)
                depth += _bracket_depth(line)
            expression = " ".join(value).strip()
            if field[2] in _HOLDING_FIELDS:
                held[field[2]] = _lean_modules(field[2], expression, strings)
                continue
            fields += 1
            if field[2] != "leanOptions":
                readable = readable and _LAKEFILE_STRINGS.fullmatch(expression) is not None
                held[field[2]] = [strings[int(i)] for i in re.findall(r'"([0-9]+)"', expression)]
                continue
            listed = _lean_option_list(expression, before(index), strings)
            readable = readable and listed is not None
            options += listed or []
        # One written otherwise than as an indented field was not read above.
        for name in _HOLDING_FIELDS:
            if len(re.findall(rf"\b{name}\b", declaration)) != (name in held):
                held[name] = None
        if target[1] == "package":
            package = [*package[0], *options], {**package[1], **held}
        else:
            libraries.append((options, held))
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
        (bare != "doc.verso" or type(value) is bool)
        and (bare in LEAN_OPTION_NAMES or bare.startswith(LEAN_OPTION_PREFIXES))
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
    its own, the later value of an option winning, and those of `leanOptions` over those
    of `-D` arguments, so a file in one is checked with those (`ProjectLeanOptions.of`).
    Any other file is checked only with the options every target builds with at the same
    value; the rest are reported. If any option the lakefile sets cannot be read, none is
    applied: an unread override could change any of them.
    """
    project = Path(root)
    # The lakefile Lake selects: a link that leads nowhere is none.
    name = next((name for name in LAKEFILES if (project / name).is_file()), None)
    if name is None:
        return ProjectLeanOptions({}, ())
    return lakefile_lean_options(name, _lakefile_bytes(project, name))


def manifest_without_requires(name: str, raw: bytes | None) -> bytes | None:
    """The `lake-manifest.json` Lake writes for the lakefile ``name`` holding ``raw``
    when it surely requires no package: its package's name and no packages. None when
    that is not certain, such as for a `require`, a package name Lake might write
    otherwise, or a lakefile this cannot read."""
    text = _lakefile_text(raw)
    if text is None:
        return None
    if name == "lakefile.toml":
        try:
            lakefile = _toml.loads(text)
        except _toml.TOMLDecodeError:
            return None
        # Lake writes a packagesDir set here into the lock.
        certain = "require" not in lakefile and "packagesDir" not in lakefile
        package = lakefile.get("name") if certain else None
    else:
        skeleton = _lean_skeleton(text.replace("\r\n", "\n"))
        if skeleton is None or re.search(r"\b(?:require|packagesDir)\b", skeleton[0]):
            return None
        declared = _PACKAGE_DECLARATION.findall(skeleton[0])
        named = len(declared) == len(re.findall(r"\bpackage\b", skeleton[0])) == 1
        package = (declared[0][0] or declared[0][1]) if named else None
    if not isinstance(package, str) or not _PACKAGE_NAME.fullmatch(package):
        return None
    return (
        f'{{"version": "1.1.0",\n "packagesDir": ".lake/packages",\n "packages": [],\n'
        f' "name": "{package}",\n "lakeDir": ".lake"}}\n'
    ).encode()


def unread_options_note(root: str | Path) -> str:
    """One line for whoever checks in the project at ``root`` when its lakefile sets
    options the SDK cannot read, so that no check applies any (`lean_options_ignored`
    then names `leanOptions`): which lakefile, and how to write them."""
    name = next((name for name in LAKEFILES if (Path(root) / name).is_file()), "the lakefile")
    how = (
        "write each under [leanOptions] as `name = value`, or as one `-Dname=value` argument"
        if name == "lakefile.toml"
        else "write `leanOptions` as a literal list, such as "
        "#[⟨`autoImplicit, false⟩, ⟨`maxRecDepth, 2000⟩], or as an earlier "
        "`Array LeanOption` definition of one, and each `-D` argument as one literal "
        '"-Dname=value"'
    )
    return (
        f"LeanWarp could not read the Lean options {name} sets, so this ran with none of "
        f"them and may pass a file `lake build` rejects: {how}"
    )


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
    # Lake passes the package's weak arguments, the target's, then the package's other
    # arguments and the target's; `leanOptions` win over all of them.
    arguments = [
        [_argument_options(held, field) for field in _LEAN_ARGUMENTS]
        for _, held in (package, *libraries)
    ]
    complete = complete and all(found is not None for both in arguments for found in both)
    (weak, more), *own = [[found or [] for found in both] for both in arguments]
    scopes = [
        dict(weak + its_weak + more + its_more + package[0] + options)
        for (options, _), (its_weak, its_more) in zip(libraries, own, strict=True)
    ] or [dict(weak + more + package[0])]

    def reported(applied: Collection[str], scope: Mapping[str, Any]) -> ProjectLeanOptions:
        kept = {
            name: scope[name]
            for name in applied
            if complete and _supported_lean_option(name, scope[name])
        }
        ignored = scope.keys() - kept.keys() | (set() if complete else {"leanOptions"})
        strict = complete and "warningAsError" in applied and scope["warningAsError"] is True
        return ProjectLeanOptions(kept, tuple(sorted(ignored)), warning_as_error=strict)

    shared = reported(
        [
            name
            for name in scopes[0]
            if all(name in scope for scope in scopes)
            and len({json.dumps(scope[name]) for scope in scopes}) == 1
        ],
        {name: value for scope in reversed(scopes) for name, value in scope.items()},
    )
    targets = [
        _Target(
            str(held.get("name")),
            reported(scope, scope),
            _held_modules(package[1], held),
            held["executable"],
        )
        for scope, (_, held) in zip(scopes, libraries, strict=False)
    ]
    if not complete or len({target.options.identity for target in targets}) <= 1:
        return shared
    return replace(shared, targets=tuple(targets))


def missing_v_note(toolchain: str) -> str | None:
    """How to name a Lean release written without its `v`, such as
    `leanprover/lean4:4.37.0`; None for any other toolchain."""
    found = re.fullmatch(r"(leanprover/lean4:)([0-9]+\.[0-9]+\.[0-9]+\S*)", toolchain)
    if found is None:
        return None
    return f"Lean's releases are named with a `v`: write {found[1]}v{found[2]} in lean-toolchain"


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
            raise ProjectError(f"{name} is not UTF-8 text; save it as UTF-8") from error
    return GitIgnoreSpec.from_lines(lines).match_file
