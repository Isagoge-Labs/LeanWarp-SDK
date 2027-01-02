"""Agent-friendly JSON CLI; stdin/stdout credentials never pass through the model."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import shlex
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, get_args

from . import __version__, agents, analysis
from .agents import AGENTS, setup
from .amounts import usd_spending_cap
from .budget import money_stop
from .client import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    MAX_BATCH_PROOFS,
    FeedbackKind,
    FeedbackSeverity,
    LeanWarpCloud,
)
from .config import (
    credentials_path,
    early_start_enabled,
    feedback_enabled,
    load_client,
    save_credentials,
    signed_in,
)
from .environment import dependency_files
from .errors import (
    ConnectTimeout,
    LeanWarpCloudError,
    LeanWarpError,
    LeanWarpTransportError,
    OperationTimeout,
    SessionError,
    UsageError,
    reworded,
)
from .outcome import (
    BATCH_COUNTERS,
    MAX_FILE_TIMEOUT_SECONDS,
    Judgement,
    OperationOutcome,
    SplitBatch,
    progress,
    progress_words,
    reported,
    simplification_note,
    startup_in_queue,
    trusted_libraries,
)
from .resources import published_worker_resources
from .session import (
    DRAFT_CHECK_SECONDS,
    MAX_INLINE_WAIT_SECONDS,
    MAX_OPERATION_LIMIT_SECONDS,
    STRICT_CHECK_SECONDS,
    CheckAllInterrupted,
    ProjectSession,
    block_seconds,
    check_project,
    execution_timeout,
    is_pinned_note,
    left_out_note,
    project_upload_plan,
)
from .terminal import render
from .updates import noted, update

_JSON = ContextVar("leanwarp_json", default=False)
# The pinned-file notices this command has written on stderr: each once, though
# several of the session's calls say it (a blocking check's submission and its wait).
# Other notes, such as a second rebuild's, are written each time.
_SAID: ContextVar[set[str] | None] = ContextVar("leanwarp_said", default=None)

DEFAULT_WAIT_SECONDS = 30.0
# Comfortably above the service's 256 KiB of proofs, even with escaped text.
_MAX_JSONL_BYTES = 2 * 1024 * 1024
#: Where an account creates API keys.
KEYS_URL = "https://isagoge.in/dashboard?section=keys"


def _spending_cap(value: str) -> int:
    try:
        return usd_spending_cap(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


_DESCRIPTION = """\
Check and verify Lean proofs on LeanWarp's hosted workers.
Results are text on a terminal. Use --json for JSON, the default in a pipe."""

_EPILOG = f"""\
a typical session:
  leanwarp doctor            show which environment this project runs on
  leanwarp files             list the Lean files that would upload
  leanwarp connect           connect the project (a new environment build uses credit)
  leanwarp check Main.lean   compile a file and report Lean errors
  leanwarp verify Main.lean --declaration NAME --target 'STATEMENT'
  leanwarp stop              stop the worker when you are done

results:
  After Lake inputs change, the next command tries a matching base. A separate
  build starts by default on a lasting, build-enabled connection within credit
  and any shared limit. A workspace limit prevents an automatic switch.
  The command announces when a rebuild starts. An automatic switch deletes the
  replaced workspace, if this folder created it with builds enabled and no other
  checkout has used it since, once the new one exists.
  Operations wait up to {DEFAULT_WAIT_SECONDS:g} seconds for their result. "success" is true
  when the operation did its job (a check passed, a proof was verified, a
  suggestion closed its hole, a trial or listing ran), false when it did not,
  and null while the work is still running. "decided" is false when there was no
  verdict: the check timed out (timeout), it could not finish, including when Lean
  hit a resource limit (infrastructure_failure), it was not checked (not_checked),
  or the operation failed. Retry when "retryable" is true. A
  check's timeout that is not retryable used the file's whole time (60 seconds of
  Lean's work by default, up to 300 with --file-timeout); a verify's used its 300
  seconds, which only an --execution-timeout over 331 raises. If it times out at
  the longest, the proof most likely never ends. For lean_crash, inspect
  the latest edits before checking again. For missing_lake_input, build locally
  or move the data into a Lean module. Other failures that need a change
  include incomplete_reading (Lean stopped reading at an #exit or an
  import after the header, so remove it) and resource_limit (its message says what
  to change), except a resource_limit whose imports did not fit the worker's disk:
  check the file alone when "retryable" is true, otherwise run `leanwarp stop` and
  check it again on a new worker. A strict check takes libraries your
  environment built as built, as `lake build` does; a pass whose imports reach
  them names them (trusted_packages, and one trusted_libraries line with the
  command that re-checks them, --recheck-libraries). unchecked_packages names
  packages a check could not re-check and exits 1. A trial or listing that ran is
  not a proof: run a strict check before calling a file done.

exit codes:
  0  success
  1  the check or proof did not pass (Lean's errors, a rejection, or
     unchecked_packages), the project has no environment, or `files` found a
     file that cannot upload
  2  the command could not run (see "message")
  3  wait expired. For connect_timeout repeat the command to rejoin the build.
     For a submitted operation run `leanwarp wait`, never submit it again
  4  no verdict: the work timed out or could not be completed; retry it when
     "retryable" is true (failure kind incomplete_reading: remove the #exit or
     the import after the header; resource_limit: do what its message says;
     lean_crash: inspect the latest edits before checking again)

in CI:
  leanwarp connect --ephemeral     a workspace for this job alone
  leanwarp check --all --no-cache  the project, reusing no pass; waits for the result
  leanwarp stop --delete           always, last: leaves nothing behind

AI agents: run `leanwarp skill` for the full workflow."""


def _build_progress(root: Path) -> Callable[[Mapping[str, Any]], None]:
    """One line on stderr before a possible charge, one as uploads start, and one for each
    thing its build may fail on that it notes then, then one per change
    in the build connect waits on, and every minute while it lasts, with the
    environment's ID, the time waited and the files of the project at ``root`` it
    reads; stdout keeps the one JSON result. A line the same as the last is left out:
    Lake also asks after paths that are not here, which the line does not name."""
    began = time.monotonic()
    last: str | None = None

    def report(environment: Mapping[str, Any]) -> None:
        nonlocal last
        phase = environment.get("phase") or "queued"
        if phase == "build_cost":
            _warn(environment["build_example"])
            return
        if phase == "uploading":
            line = (
                f"checking this project's {environment.get('files')} files "
                f"({int(environment.get('bytes') or 0) / 1e6:.1f} MB) and uploading those "
                "LeanWarp lacks"
            )
        else:
            # The paths the configuration reads that are here, in the project or outside
            # it: Lake also asks after paths that are not, such as `lakefile.lean` beside
            # a `lakefile.toml`, which send nothing.
            asked = [
                str(path)
                for path in environment.get("input_requests") or ()
                if os.path.exists(root / str(path))
            ]
            reads = (
                f"; sending what its configuration reads from this machine: {', '.join(asked)}"
                if asked
                else ""
            )
            waited = int(time.monotonic() - began) // 60
            line = (
                f"building this project's environment {environment.get('environment_id')} "
                f"({phase}, {waited} min waited){reads}"
            )
        if line == last:
            return
        last = line
        lines = [line, *(environment.get("notes") or ())]
        # A note for whoever watches: a stream that cannot take it changes nothing.
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.writelines(f"leanwarp: {each}\n" for each in lines)
            sys.stderr.flush()

    return report


def _warn(note: str) -> None:
    """One line on stderr: a note for whoever watches, so a stream that cannot take it
    changes nothing. A command writes each pinned-file notice once."""
    said = _SAID.get()
    if said is not None and is_pinned_note(note):
        if note in said:
            return
        said.add(note)
    with contextlib.suppress(OSError, ValueError):
        sys.stderr.write(f"leanwarp: {note}\n")
        sys.stderr.flush()


def _warn_notes(project: ProjectSession) -> Callable[[], None]:
    """One line on stderr during a long check when what new work can spend is less than
    the worker's next hold (see `ProjectSession.spending_note`), read on its own
    thread beside the check, which it never holds up, and written once read. Returns
    what ends it once the command's result is ready, waiting for nothing: a note
    still being read then is dropped."""
    settled = threading.Event()

    def warn() -> None:
        try:
            note = project.spending_note()
            if note is None or settled.is_set() or not project._spending_note_due(settled):
                return
        except RuntimeError:
            # A read begun once the finished command closed its client.
            return
        if not settled.is_set():
            _warn(note)

    threading.Thread(target=warn, name="leanwarp-note", daemon=True).start()
    return settled.set


_STARTUP_NOTE = "leanwarp: queue time includes worker startup from connect\n"


def _check_progress(counts: Mapping[str, Any]) -> None:
    """One line on stderr after each operation of `check --all`, and every few minutes
    while one runs; stdout keeps the one JSON result."""
    done = sum(counts[name] for name in BATCH_COUNTERS)
    unchecked = counts["unchecked_packages"]
    skipped = counts["skipped"]
    incomplete = done - counts["passed"] - counts["failed"] - unchecked - skipped
    over = f"{unchecked} over unchecked packages, " if unchecked else ""
    line = (
        f"leanwarp: {done} of {counts['files']} files done: {counts['passed']} passed, "
        f"{counts['failed']} failed, {over}"
        f"{skipped} skipped, {incomplete} incomplete\n"
    )
    running = counts.get("running")
    if isinstance(running, Mapping):
        # A batch still going, as last read: how long, whether it started again, and
        # how much of its time limit it used, where the service says.
        state = running.get("state")
        seen = f"still {state}" if state != "unknown" else "not read yet"
        line = (
            f"leanwarp: batch {running.get('operation_id')} {seen} after "
            f"{running.get('waited_seconds', 0):,} s{progress_words(running)}; "
            f"{done} of {counts['files']} files done through the last completed batch\n"
        )
    retry = counts.get("retrying")
    if isinstance(retry, Mapping):
        line = f"leanwarp: retrying {', '.join(retry['files'])} ({retry['reason']})\n"
    # A note for whoever watches: a stream that cannot take it changes nothing.
    with contextlib.suppress(OSError, ValueError):
        if counts.get("startup_in_queue"):
            sys.stderr.write(_STARTUP_NOTE)
        sys.stderr.write(line)
        sys.stderr.flush()


def _analysis_progress() -> Callable[[Mapping[str, int]], None]:
    """One line on stderr each time more modules are finished; stdout keeps the one JSON
    result."""
    last = -1

    def told(counts: Mapping[str, int]) -> None:
        nonlocal last
        if counts["total"] and counts["finished"] != last:
            last = counts["finished"]
            failed = f", {counts['failed']} failed" if counts["failed"] else ""
            _warn(f"{last} of {counts['total']} modules finished{failed}")

    return told


def _warn_not_started(connected: Mapping[str, Any]) -> None:
    """One line on stderr when connect asked for the worker and it is still stopped: when
    few workers can start at once, LeanWarp leaves the start to the first command."""
    if not early_start_enabled() or connected.get("state") != "stopped":
        return
    with contextlib.suppress(OSError, ValueError):
        sys.stderr.write("leanwarp: the worker did not start yet; your first command starts it\n")
        sys.stderr.flush()


def _warn_workspaces_left(connected: Mapping[str, Any]) -> None:
    """One line on stderr when the account can hold fewer than five more workspaces, as
    connect's `workspaces_note` says."""
    note = connected.get("workspaces_note")
    if not isinstance(note, str):
        return
    # A note for whoever watches: a stream that cannot take it changes nothing.
    with contextlib.suppress(OSError, ValueError):
        sys.stderr.write(f"leanwarp: {note}\n")
        sys.stderr.flush()


_MULTILINE_TACTIC = (
    "Write a tactic of several lines as if its first line began at column 1, each later "
    "line indented only relative to the first: LeanWarp adds the hole's indentation to "
    "every later line"
)

_BLOCK_HELP = (
    "wait until the operation finishes, at most its execution timeout plus five "
    "minutes to start a worker (for CI)"
)


def _wait_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number of seconds") from None
    if not 0 <= seconds <= MAX_INLINE_WAIT_SECONDS:
        raise argparse.ArgumentTypeError(
            f"must be between 0 and {MAX_INLINE_WAIT_SECONDS} seconds; "
            "run `leanwarp wait` to wait longer"
        )
    return seconds


def _through(value: str) -> str | int:
    if value == "edit":
        return value
    if value.isdecimal() and int(value) >= 1:
        return int(value)
    raise argparse.ArgumentTypeError("must be `edit` or a line number, from 1")


def _position(value: str) -> dict[str, int]:
    line, _, column = value.partition(":")
    if not (line.isdecimal() and column.isdecimal() and int(line) and int(column)):
        raise argparse.ArgumentTypeError("must be LINE:COLUMN, both from 1")
    return {"line": int(line), "column": int(column)}


def _entry_seconds(value: str) -> int:
    """A file's or proof's own time, refused here at the service's bound."""
    try:
        seconds = int(value)
    except ValueError:
        seconds = 0
    if not 1 <= seconds <= MAX_FILE_TIMEOUT_SECONDS:
        raise argparse.ArgumentTypeError(
            f"must be a whole number of seconds from 1 to {MAX_FILE_TIMEOUT_SECONDS}"
        )
    return seconds


if TYPE_CHECKING:
    _SubParsers = argparse._SubParsersAction[argparse.ArgumentParser]
else:
    _SubParsers = argparse._SubParsersAction


class _Commands(_SubParsers):
    """Commands whose own ``--help`` says what each does, as the list of them does."""

    def add_parser(self, name: str, **kwargs: Any) -> argparse.ArgumentParser:
        kwargs.setdefault("description", kwargs.get("help"))
        return super().add_parser(name, **kwargs)


class _Parser(argparse.ArgumentParser):
    """Report argument mistakes on stdout like every other result."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.register("action", "parsers", _Commands)
        # Accepted before or after a subcommand. Keep usage in JSON errors unchanged.
        self.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    def error(self, message: str) -> NoReturn:
        _emit({"error": "invalid_arguments", "message": message, "usage": self.format_usage()})
        raise SystemExit(2)


def parser() -> argparse.ArgumentParser:
    root = _Parser(
        prog="leanwarp",
        description=_DESCRIPTION,
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    root.add_argument("--version", action="version", version=f"leanwarp {__version__}")
    root.add_argument(
        "--project",
        default=".",
        metavar="DIR",
        help="the Lean project's main folder (default: the current directory)",
    )
    commands = root.add_subparsers(dest="command", required=True, metavar="COMMAND")

    auth = commands.add_parser("auth", help="sign in with an API key, or sign out")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True, metavar="ACTION")
    login = auth_commands.add_parser(
        "login",
        help="open the dashboard's API keys, then paste a key at a hidden prompt "
        "(in automation, set LEANWARP_API_KEY instead)",
    )
    login.add_argument(
        "--no-browser", action="store_true", help="print the dashboard link without opening it"
    )
    auth_commands.add_parser(
        "logout", help="forget the saved key on this machine (revoke it in the dashboard)"
    )

    doctor = commands.add_parser(
        "doctor",
        help="show the project's toolchain, environment and whether it runs (no compute)",
    )
    doctor.add_argument(
        "--show-url", action="store_true", help="also show the LeanWarp service URL (base_url)"
    )
    files_command = commands.add_parser(
        "files",
        help=(
            "list the Lean files that would upload (once connected, those that differ from the "
            "project's base), with sizes and problems; .gitignore and "
            ".leanwarpignore exclude files (no key needed)"
        ),
    )
    files_command.add_argument(
        "--dependencies",
        action="store_true",
        help="also list the path-dependency files connect sends, with sizes",
    )

    connect = commands.add_parser(
        "connect", help="connect this project; a first or new base's build uses credit"
    )
    connect.add_argument(
        "--retry",
        action="store_true",
        help="build the project's environment again after a failure you have fixed",
    )
    connect.add_argument(
        "--timeout",
        metavar="SECONDS",
        type=int,
        default=DEFAULT_CONNECT_TIMEOUT_SECONDS,
        help="local wait in seconds (default: %(default)s); expiry leaves a build running",
    )
    connect.add_argument(
        "--workspace",
        metavar="ID",
        help="connect to an existing workspace from `leanwarp workspaces` instead of creating one",
    )
    connect.add_argument(
        "--ephemeral",
        action="store_true",
        help="a new workspace for this run alone, deleted by `leanwarp stop --delete` (for CI)",
    )
    connect.add_argument(
        "--base",
        metavar="NAME",
        help="use the project's base of this name, built from the files as they are if there "
        "is none, instead of its default one (such as for a pull request's code)",
    )
    connect.add_argument(
        "--new-base",
        action="store_true",
        help="refresh the shared base with current files and the current build recipe, "
        "or reuse a matching build. With changed inputs, replace the connected workspace "
        "with a separate limit of at most the old remainder. The old limit stays in place",
    )
    connect.add_argument(
        "--no-build",
        dest="build",
        action="store_false",
        help="build nothing: use the base there is, or fail (--ephemeral implies it, unless "
        "--base names a separate base)",
    )
    connect.add_argument(
        "--no-mathlib",
        dest="mathlib",
        action="store_false",
        help="plain Lean files only: core Lean alone, which starts faster and builds nothing",
    )
    connect.add_argument(
        "--max-spend",
        metavar="USD",
        type=_spending_cap,
        help="a limit the user gave on the new workspace's total spending, in USD (up "
        "to six decimals): only the account owner changes it; no limit by default (see "
        "`leanwarp budget set` for a task limit)",
    )
    connect.add_argument(
        "--library",
        metavar="PACKAGE/TARGET",
        action="append",
        dest="libraries",
        help="also build this library of a dependency, such as mathlib/Archive "
        "(repeatable; a new environment)",
    )

    check = commands.add_parser("check", help="compile a file and report Lean errors and warnings")
    check.add_argument("file", metavar="FILE", nargs="?", help="a .lean file in the project")
    check.add_argument(
        "--all",
        action="store_true",
        help="check the project's files, as one result, with a line on stderr after each "
        "batch of up to 64; waits until it is done. Over a base: the files of the modules "
        "its build built or tried (its libraries, as `lake build` builds them) and those "
        "changed or added since, the rest counted in outside_build; otherwise every Lean file the "
        "project uploads. To check fewer, list folders to leave out in .leanwarpignore "
        "(git's syntax)",
    )
    check.add_argument(
        "--every-file",
        action="store_true",
        help="with --all: check every Lean file the project uploads, not only its libraries'",
    )
    check.add_argument(
        "--draft",
        action="store_true",
        help=(
            "a faster check while you edit: Lean reuses its work on the unchanged part of "
            "the file where it can, and `sorry` is only a warning"
        ),
    )
    check.add_argument(
        "--file-timeout",
        type=_entry_seconds,
        metavar="SECONDS",
        help=(
            "seconds of Lean's own work per file, not LeanWarp's re-check, 1 to 300 (default 60)"
        ),
    )
    check.add_argument(
        "--through",
        type=_through,
        metavar="edit|LINE",
        help=(
            "with --draft: stop after the command (theorem, def, ...) you changed, or the one "
            "LINE is in, for the soonest answer. Unless that is the end of the file, the result "
            "is `partial`, never a pass: exit 1 means an error up to there, exit 4 none, and "
            "`coverage` says what was checked"
        ),
    )
    check.add_argument(
        "--no-cache",
        action="store_true",
        help=(
            "with --all: reuse no strict pass. Eligible passes are still recorded for the "
            "next run. The reuse is a local speed-up only, from a "
            "record anyone who can write this folder can change: gate CI on the project "
            "with this flag, and certify a proof of a fixed statement with `verify`"
        ),
    )

    inspect = commands.add_parser(
        "inspect",
        help="show goals at a tactic or proof hole",
        description="Show goals at a tactic or proof hole. no_goals means a known empty state. "
        "omitted means the complete goal list did not fit.",
    )
    inspect.add_argument("file", metavar="FILE", help="a .lean file in the project")

    tactics = commands.add_parser(
        "try-tactics",
        help="try tactics at a sorry or ?_ without editing the file",
        description="Try tactics at a sorry or ?_ without editing the file. With --goals, see "
        "the hole's goals and those each tactic leaves. The default limit uses the sum of the "
        "tactic budgets plus overhead. A shorter explicit limit scales budgets down.",
    )
    tactics.add_argument("file", metavar="FILE", help="a .lean file in the project")

    for command in (inspect, tactics):
        command.add_argument("--line", type=int, required=True, help="line number, from 1")
        command.add_argument(
            "--column", type=int, required=True, help="column in characters, from 1"
        )
    tactics.add_argument(
        "--tactic",
        action="append",
        required=True,
        metavar="TACTIC",
        help="a tactic to try; repeat for several. " + _MULTILINE_TACTIC,
    )
    tactics.add_argument(
        "--tactic-timeout",
        type=int,
        metavar="MS",
        help="milliseconds per tactic (default 30000; above 60000 counts as 60000)",
    )
    tactics.add_argument(
        "--goals",
        action="store_true",
        help="show the hole's goals and those each tactic leaves, without waiting for the file "
        "after the hole's declaration",
    )

    verify = commands.add_parser(
        "verify",
        help="check that a declaration proves exactly the statement you give, or that a "
        "file proves every theorem a challenge file states",
    )
    verify.add_argument("file", metavar="FILE", help="the .lean file that contains the proof")
    verify.add_argument("--declaration", metavar="NAME", help="the theorem's name in FILE")
    verify.add_argument(
        "--target",
        metavar="STATEMENT",
        help="the statement the proof must establish, e.g. '∀ n : Nat, n + 0 = n'",
    )
    verify.add_argument(
        "--against",
        metavar="CHALLENGE",
        help="instead of --declaration and --target: a .lean file in the project that states "
        "each theorem with `sorry` for its proof. FILE must prove them all",
    )
    verify.add_argument(
        "--theorem",
        action="append",
        metavar="NAME",
        help="with --against, check only this theorem of the challenge; repeat for several",
    )
    verify.add_argument(
        "--stop-at-first-rejection",
        action="store_true",
        help="with --against, leave the theorems after a rejected one unchecked",
    )
    verify.add_argument(
        "--context-file",
        type=Path,
        metavar="PATH",
        help=(
            "Lean imports and definitions the statement needs, e.g. `import Mathlib`; "
            "none for a statement in core Lean"
        ),
    )
    verify.add_argument(
        "--fresh", action="store_true", help="verify on a separate worker that stops afterwards"
    )

    suggest = commands.add_parser(
        "suggest",
        help="find a tactic that closes the hole at a position; `leanwarp apply` writes it",
    )
    suggest.add_argument("file", metavar="FILE", help="a .lean file in the project")
    suggest.add_argument("--line", type=int, required=True, help="line number, from 1")
    suggest.add_argument("--column", type=int, required=True, help="column in characters, from 1")
    suggest.add_argument(
        "--tactic",
        action="append",
        metavar="TACTIC",
        help="a tactic to try instead of LeanWarp's own list, which never searches the "
        "library: use 'exact?' for that; repeat for several. " + _MULTILINE_TACTIC,
    )
    suggest.add_argument(
        "--tactic-timeout",
        type=int,
        metavar="MS",
        help="milliseconds per tactic; by default 5000, and 30000 for exact?, apply? "
        "and rw?. Try the result's timed_out_tactics "
        "again with a longer one, at most 60000",
    )

    holes = commands.add_parser(
        "holes", help="list every sorry and ?_ in a file, with goals for the first 16"
    )
    holes.add_argument("file", metavar="FILE", help="a .lean file in the project")
    holes.add_argument("--no-goals", action="store_true", help="list positions only (faster)")
    holes.add_argument(
        "--at",
        action="append",
        type=_position,
        metavar="LINE:COLUMN",
        help="only the hole at this position, with its goals; repeat for up to 8",
    )

    states = commands.add_parser(
        "proof-states",
        help="list every tactic in a file with its goals before and after, one page at a time",
    )
    states.add_argument("file", metavar="FILE", help="a .lean file in the project")
    states.add_argument(
        "--cursor", type=int, default=0, help="the page's first tactic: a page's next_cursor"
    )
    states.add_argument(
        "--max-bytes", type=int, help="bound the page (4096 to 524288; default 262144)"
    )

    declarations = commands.add_parser(
        "declarations", help="list the declarations a file adds, with types and dependencies"
    )
    declarations.add_argument("file", metavar="FILE", help="a .lean file in the project")
    declarations.add_argument(
        "--name",
        action="append",
        metavar="NAME",
        help="list only this declaration, with how it uses each dependency, the module that "
        "provides it, and the axioms it depends on; repeat for up to 32",
    )

    obligations = commands.add_parser(
        "sorry2lemma",
        help="move each unfinished theorem's proof into a named lemma; "
        "`leanwarp apply` writes the new file",
    )
    obligations.add_argument("file", metavar="FILE", help="a .lean file in the project")
    obligations.add_argument(
        "--max", type=int, default=64, metavar="N", help="at most this many, 1 to 256"
    )
    obligations.add_argument("--prefix", metavar="NAME", help="prefix for the generated lemmas")
    obligations.add_argument(
        "--strict-final-check",
        action="store_true",
        help="also report whether the result passes a strict check (it keeps the sorrys)",
    )

    lifts = commands.add_parser(
        "have2lemma",
        help="move each named `have` in a theorem's proof into its own lemma; "
        "`leanwarp apply` writes the new file",
    )
    lifts.add_argument("file", metavar="FILE", help="a .lean file in the project")
    lifts.add_argument(
        "--max", type=int, default=64, metavar="N", help="at most this many, 1 to 256"
    )
    lifts.add_argument("--prefix", metavar="NAME", help="prefix for the generated lemmas")

    rewrites = []
    for name, noun, help_text in (
        (
            "simplify-proofs",
            "simplifications",
            "replace theorem proofs, a `sorry` included, with shorter ones that still "
            "check; `leanwarp apply` writes the new file",
        ),
        (
            "repair-proofs",
            "repairs",
            "try to repair sorry holes; use `leanwarp apply` when source_changed is true",
        ),
    ):
        rewrite = commands.add_parser(name, help=help_text)
        rewrite.add_argument("file", metavar="FILE", help="a .lean file in the project")
        rewrite.add_argument(
            "--tactic",
            action="append",
            metavar="TACTIC",
            help="a tactic to try instead of LeanWarp's default list; repeat for several",
        )
        rewrite.add_argument(
            "--tactic-timeout",
            type=int,
            metavar="MS",
            help="milliseconds per attempt, 1 to 60000; each tactic's own budget by default",
        )
        rewrite.add_argument(
            "--max", type=int, default=16, metavar="N", help=f"at most this many {noun}, 1 to 256"
        )
        rewrites.append(rewrite)
    simplify, repair = rewrites
    simplify.add_argument(
        "--min-saving",
        type=int,
        default=1,
        metavar="BYTES",
        help="keep a shorter proof only if it saves at least this many bytes (default 1)",
    )

    batch = commands.add_parser("check-files", help="check several files at once (up to 64)")
    batch.add_argument("files", nargs="+", metavar="FILE", help=".lean files in the project")
    batch.add_argument(
        "--draft",
        action="store_true",
        help="accept files that compile, even with sorry; strict by default",
    )
    batch.add_argument(
        "--file-timeout",
        type=_entry_seconds,
        metavar="SECONDS",
        help="seconds of Lean's own work per file, not LeanWarp's re-check, 1 to 300 (default 60)",
    )

    analyze = commands.add_parser(
        "analyze",
        help="run a Lean program over the built modules of the project or its packages, and "
        "keep its data as JSON Lines; the same command continues one that ended early",
    )
    analyze.add_argument(
        "analyzer",
        metavar="ANALYZER",
        help="a .lean file in the project that defines `analyze : Name → MetaM (Array a)`, "
        "or `exports`: each declaration a module offers",
    )
    analyze.add_argument(
        "modules",
        metavar="MODULE",
        nargs="*",
        help="a module, or every one below a name, such as 'Mathlib.Order.*'",
    )
    analyze.add_argument(
        "--import",
        action="append",
        default=[],
        dest="imports",
        metavar="MODULE",
        help="modules the program can look at too, but is not run on (repeatable)",
    )
    analyze.add_argument(
        "--timeout",
        type=_entry_seconds,
        metavar="SECONDS",
        help="seconds each module has, 1 to 300 (default 60)",
    )
    analyze.add_argument(
        "--retry-failed", action="store_true", help="run the modules that failed again"
    )
    analyze.add_argument(
        "--output",
        type=Path,
        metavar="DIR",
        help="keep the data in this folder (default: one below .leanwarp/analyses)",
    )
    analyze.add_argument(
        "--source",
        action="store_true",
        help="print LeanWarp's own analyzer instead, to copy and change (no key needed)",
    )

    proofs = commands.add_parser(
        "verify-batch",
        help="check inline proofs in the workspace's environment in one operation (up to 64)",
    )
    proofs.add_argument(
        "codes",
        metavar="FILE.jsonl",
        help='one {"custom_id": ..., "proof": ...} object per line, with an optional "target" '
        "to check the exact statement; - reads standard input",
    )
    proofs.add_argument(
        "--draft",
        action="store_true",
        help="accept proofs that compile, even with sorry; strict by default",
    )
    proofs.add_argument(
        "--proof-timeout",
        type=_entry_seconds,
        metavar="SECONDS",
        help="seconds of Lean's own work per proof, 1 to 300 (default 60); LeanWarp's re-check "
        "counts too for a proof with a target",
    )

    for strict_check in (check, batch, proofs):
        strict_check.add_argument(
            "--recheck-libraries",
            action="store_true",
            help=(
                "re-check with Lean's kernel what the check uses of the libraries your "
                "environment's build compiled, instead of trusting them (strict only). It "
                "takes as long as that use is deep: seconds for most proofs, over a minute "
                "for very deep ones over your own Mathlib"
            ),
        )

    commands.add_parser(
        "apply",
        help="write the latest suggest, sorry2lemma, have2lemma, simplify-proofs or "
        "repair-proofs result into its file and upload it",
    )

    for operation in (
        check,
        inspect,
        tactics,
        verify,
        suggest,
        holes,
        states,
        declarations,
        obligations,
        lifts,
        simplify,
        repair,
        batch,
        proofs,
    ):
        waiting = operation.add_mutually_exclusive_group()
        waiting.add_argument(
            "--wait",
            type=_wait_seconds,
            metavar="SECONDS",
            help=(
                "wait for changed dependencies, a busy workspace and the result, "
                f"0 to {MAX_INLINE_WAIT_SECONDS} "
                f"(default: {DEFAULT_WAIT_SECONDS:g}, excluding waits for a worker to stop). "
                "Retry if never submitted, "
                "otherwise use `leanwarp wait`"
            ),
        )
        waiting.add_argument("--block", action="store_true", help=_BLOCK_HELP)
        operation.add_argument(
            "--execution-timeout",
            type=int,
            metavar="SECONDS",
            help=(
                "stop the operation on the server after this long, 1 to "
                f"{MAX_OPERATION_LIMIT_SECONDS} (default: {STRICT_CHECK_SECONDS} for a strict "
                f"check, {DRAFT_CHECK_SECONDS} for a draft check, otherwise the operation's own; "
                "see the reference)"
            ),
        )

    for operation in (check, inspect, tactics):
        operation.add_argument(
            "--retention",
            choices=("standard", "short"),
            help="short: the result may be removed about a minute after it finishes, "
            "so a search loop need not delete each one (default: standard)",
        )

    wait = commands.add_parser("wait", help="wait for the latest operation's result")
    waiting = wait.add_mutually_exclusive_group()
    waiting.add_argument(
        "--timeout",
        type=float,
        default=300,
        metavar="SECONDS",
        help="give up waiting after this long (default: 300); the operation keeps running",
    )
    waiting.add_argument("--block", action="store_true", help=_BLOCK_HELP)
    wait.add_argument(
        "--execution-timeout",
        type=int,
        metavar="SECONDS",
        help=(
            "with --block, the operation's execution timeout, if it was given one "
            f"(default: {STRICT_CHECK_SECONDS}, the longest)"
        ),
    )
    commands.add_parser("status", help="show the workspace and the latest operation")
    commands.add_parser("sync", help="upload changed files (operations also sync automatically)")
    commands.add_parser(
        "cancel", help="cancel the latest operation, or this project's base build while it runs"
    )
    stop = commands.add_parser("stop", help="stop the worker; saved files are kept")
    stop_options = stop.add_mutually_exclusive_group()
    stop_options.add_argument("--generation", type=int, help="retry the close for this generation")
    stop_options.add_argument(
        "--delete",
        action="store_true",
        help="also delete a workspace made by `connect --ephemeral`, and disconnect",
    )
    commands.add_parser("recover", help="resend a request whose response was lost")
    commands.add_parser(
        "reconcile",
        help="after another client changed the workspace, adopt its revision; the "
        "next sync then uploads this project's files over it",
    )
    commands.add_parser(
        "disconnect",
        help="forget this project's stopped workspace so it can connect to another "
        "environment (run stop first)",
    )
    commands.add_parser(
        "workspaces", help="list your account's workspaces and which one this project uses"
    )
    export = commands.add_parser(
        "export", help="save a workspace's stored operations and results as JSON Lines"
    )
    export.add_argument(
        "--output", required=True, type=Path, metavar="FILE", help="a new file to write"
    )
    export.add_argument(
        "--workspace", metavar="ID", help="another workspace (default: this project's)"
    )
    prune = commands.add_parser(
        "prune",
        help="list files only the workspace has; with --confirm, delete them (cannot be undone)",
    )
    prune.add_argument(
        "--confirm",
        metavar="TOKEN",
        help="delete the files in the list `leanwarp prune` showed, using the token it returned",
    )
    delete = commands.add_parser(
        "delete",
        help="delete a workspace with its files and results; credit is kept (cannot be undone)",
    )
    delete.add_argument(
        "--confirm",
        required=True,
        metavar="ID",
        help="the ID of the workspace to delete, from `leanwarp status` or `leanwarp workspaces`",
    )
    commands.add_parser("account", help="show your credit balance")
    budget = commands.add_parser(
        "budget",
        help="show what new work can spend: under the account's shared limit, this "
        "project's workspace limit and prepaid credit, and who can change each",
    )
    budget_commands = budget.add_subparsers(dest="budget_command", metavar="ACTION")
    budget_set = budget_commands.add_parser(
        "set",
        help="set a task limit on the workspace: its total in USD, what it has charged "
        "included (a limit the account owner set cannot be changed here)",
    )
    budget_set.add_argument("amount", type=_spending_cap, metavar="USD")
    budget_clear = budget_commands.add_parser(
        "clear", help="remove a task limit an agent set on the workspace"
    )
    # After the action too; the action's own copy must not reset the one before it.
    suppressed = argparse.SUPPRESS
    for command, default in ((budget, None), (budget_set, suppressed), (budget_clear, suppressed)):
        command.add_argument(
            "--workspace",
            metavar="ID",
            default=default,
            help="another workspace of this account (default: this project's)",
        )
    commands.add_parser(
        "environments", help="list this account's environments and their build status"
    )
    delete_environment = commands.add_parser(
        "delete-environment",
        help="show what deleting an environment (its built libraries and base) takes with "
        "it: every workspace that uses it; with --confirm-workspaces, delete them (cannot be "
        "undone)",
    )
    delete_environment.add_argument(
        "environment_id", metavar="ID", help="the environment, from `leanwarp environments`"
    )
    delete_environment.add_argument(
        "--confirm-workspaces",
        type=int,
        metavar="N",
        help="delete it and its workspaces, if they are still the N it showed",
    )
    commands.add_parser(
        "versions", help="list the Lean toolchains LeanWarp supports (no key needed)"
    )
    commands.add_parser("resources", help="show worker resources and pricing")
    report = commands.add_parser(
        "feedback",
        help="report a confirmed problem with LeanWarp itself to the LeanWarp team "
        "(free; names this project's latest operation)",
    )
    report.add_argument("--kind", required=True, choices=get_args(FeedbackKind))
    report.add_argument(
        "--summary", required=True, metavar="TEXT", help="one line, 8 to 200 characters"
    )
    report.add_argument(
        "--details",
        default="",
        metavar="TEXT",
        help="what you did, expected and got, up to 4000 characters; never the user's source",
    )
    report.add_argument(
        "--severity", choices=get_args(FeedbackSeverity), default="minor", help="default: minor"
    )
    report.add_argument(
        "--operation", metavar="ID", help="the operation it is about (default: the latest)"
    )
    install = commands.add_parser(
        "setup",
        help="install the LeanWarp skill and MCP server for the agents installed here: "
        "Claude Code, Codex, Cursor, Antigravity and ~/.agents (no key needed)",
    )
    install.add_argument(
        "--agent",
        action="append",
        choices=AGENTS,
        default=[],
        help="set up only this agent, even if it is not found (repeatable)",
    )
    install.add_argument("--no-mcp", action="store_true", help="install the skill only")
    install.add_argument(
        "--refresh",
        action="store_true",
        help="only replace skills setup already installed; leave MCP configuration alone",
    )
    install.add_argument(
        "--remove",
        action="store_true",
        help="undo setup: remove its skills and the MCP entries it added, and nothing else",
    )
    commands.add_parser(
        "update", help="upgrade leanwarp to the latest release and refresh its skills"
    )
    skill = commands.add_parser("skill", help="print the instructions for AI agents")
    skill.add_argument("--reference", action="store_true", help="print the full reference instead")
    commands.add_parser("mcp", help="run the MCP server for this project over stdio")
    return root


def _open_keys_page(*, browser: bool) -> None:
    """Point the user at the page that creates keys. The prompt and messages go to
    the terminal's stderr, keeping stdout for the one JSON result."""
    opened = False
    if browser:
        import webbrowser

        try:
            opened = webbrowser.open(KEYS_URL, new=2)
        except webbrowser.Error:
            opened = False
    action = "Opened" if opened else "Open"
    sys.stderr.write(f"{action} {KEYS_URL} to create an API key, then paste it below.\n")


def _emit(value: object) -> None:
    # Every result, refusals included, says when the service names a newer SDK.
    if isinstance(value, dict):
        with contextlib.suppress(OSError, ValueError):
            if startup_in_queue(value):
                sys.stderr.write(_STARTUP_NOTE)
            if note := simplification_note(value):
                sys.stderr.write(f"leanwarp: {note}\n")
            if isinstance(note := value.get("lean_options_note"), str):
                sys.stderr.write(f"leanwarp: {note}\n")
        value = noted(value)
        if not _JSON.get() and sys.stdout.isatty():
            sys.stdout.write(render(value) + "\n")
            return
    # CLI reports are JSON trees. Avoid rechecking every declaration and its
    # dependencies for cycles, and copying the whole listing to add a newline.
    sys.stdout.write(json.dumps(value, ensure_ascii=False, allow_nan=False, check_circular=False))
    sys.stdout.write("\n")


def _recheck(argv: list[str], command: str) -> str:
    """What re-checks the libraries a strict check trusted: this command again with
    `--recheck-libraries`, written out where it is a check."""
    if command not in {"check", "check-files", "verify-batch"}:
        return "A check with `--recheck-libraries`"
    # The first such word that is not the value of --project, the one global option.
    at = 1 + next(
        index
        for index, word in enumerate(argv)
        if word == command and argv[index - 1 : index] != ["--project"]
    )
    return f"`{shlex.join(['leanwarp', *argv[:at], '--recheck-libraries', *argv[at:]])}`"


def _priced(project: ProjectSession, shown: dict[str, Any]) -> dict[str, Any]:
    """``shown`` with its money stop, if any, priced as of now (`ProjectSession.priced`)."""
    if isinstance(shown.get("money_stop"), dict):
        shown["money_stop"] = project.priced(shown["money_stop"], shown.get("workspace_id"))
    return shown


def _stopped(root: Path, code: str, scope: object) -> dict[str, Any]:
    """The `money_stop` field for a refusal with ``code`` and ``scope``, with what is
    available now when that can be read; none for any other refusal."""
    stop = money_stop(code, scope)
    if stop is None:
        return {}
    try:
        # The command's own client has closed with the error: one more read, only now.
        with load_client(interface="cli") as cloud:
            return {"money_stop": ProjectSession(cloud, root).priced(stop)}
    except (LeanWarpError, OSError):
        return {"money_stop": stop}


# What Ctrl-C during `connect` says: like `stop` while a build runs.
_CONNECT_INTERRUPTED = (
    "interrupted: the build this connect waited for, if any, keeps running; the same "
    "`leanwarp connect` rejoins it, and `leanwarp cancel` ends it"
)


def _error(code: str, message: str, **details: object) -> int:
    _emit({"error": code, "message": message, **details})
    return 2


def _delete_environment(
    cloud: LeanWarpCloud, environment_id: str, confirmed: int | None
) -> dict[str, Any]:
    """What deleting an environment takes with it, deleting nothing; with ``confirmed``,
    the deletion, only while that is still the number of its workspaces."""
    if confirmed is not None:
        try:
            return cloud.delete_environment(environment_id, expected_workspaces=confirmed)
        except LeanWarpCloudError as error:
            if error.code != "preview_changed":
                raise
            # Most often a mistyped number, not a change since the preview.
            now = error.details.get("affected_workspaces")
            raise reworded(
                error,
                f"the number you gave ({confirmed}) is not the number of workspaces this "
                f"would delete now{f' ({now})' if now is not None else ''}, so nothing was "
                f"deleted. `leanwarp delete-environment {environment_id}` shows what it "
                "takes with it",
            ) from None
    environment = cloud.environment(environment_id)
    count = environment.get("affected_workspaces")
    return {
        "deleted": False,
        "environment_id": environment_id,
        "state": environment.get("state"),
        "base": environment.get("base"),
        "affected_workspaces": count,
        "next": f"`leanwarp delete-environment {environment_id} --confirm-workspaces {count}` "
        f"deletes this environment and the {count} workspace(s) that use it, with their "
        "files and results. This cannot be undone",
    }


def _exit_code(operation: dict[str, Any]) -> int:
    return OperationOutcome(operation).judgement.exit_code


def _doctor_code(report: dict[str, Any]) -> int:
    return 1 if report["compatible"] is False else 0


def _doctor(cloud: LeanWarpCloud, root: str, *, show_url: bool) -> int:
    report = ProjectSession(cloud, root).doctor()
    _emit({**report, "base_url": cloud.base_url} if show_url else report)
    return _doctor_code(report)


def _check_before_sign_in(root: str, *, show_url: bool) -> int:
    """Check a project against the public toolchains, so it is known to run before signing up."""
    with LeanWarpCloud(None, interface="cli") as cloud:
        versions = cloud.versions()
        base_url = cloud.base_url
    report = check_project(root, versions)
    _emit(
        {
            **report,
            **({"base_url": base_url} if show_url else {}),
            "signed_in": False,
            "next": "run `leanwarp auth login` in your terminal (it opens the page that "
            "creates an API key), then `leanwarp connect`",
        }
    )
    return _doctor_code(report)


def _codes(source: str) -> list[dict[str, Any]]:
    """Read verify-batch's JSONL: one custom_id and proof per line, and optionally the
    target it must prove; blank lines are skipped."""
    if source == "-":
        raw = sys.stdin.buffer.read(_MAX_JSONL_BYTES + 1)
    else:
        with Path(source).open("rb") as stream:
            raw = stream.read(_MAX_JSONL_BYTES + 1)
    if len(raw) > _MAX_JSONL_BYTES:
        raise UsageError(f"{source} is larger than 2 MiB")
    codes: list[dict[str, Any]] = []
    # Only LF ends a line: a JSON string may hold U+2028 or U+0085 unescaped.
    for number, line in enumerate(raw.decode("utf-8").split("\n"), start=1):
        if not line.strip():
            continue
        try:
            code = json.loads(line)
        except ValueError:
            raise UsageError(f"line {number} of {source} is not JSON") from None
        if (
            not isinstance(code, dict)
            or not {"custom_id", "proof"} <= set(code) <= {"custom_id", "proof", "target"}
            or not isinstance(code["custom_id"], str)
            or not isinstance(code["proof"], str)
            or not isinstance(code.get("target", {}), dict)
        ):
            raise UsageError(
                f'line {number} of {source} must be {{"custom_id": "...", "proof": "..."}}, '
                'with an optional "target": {"context", "statement", "declaration"}'
            )
        codes.append(code)
    if not 1 <= len(codes) <= MAX_BATCH_PROOFS:
        raise UsageError(
            f"verify-batch takes 1 to {MAX_BATCH_PROOFS} proofs; {source} has {len(codes)}"
        )
    return codes


def _operation(project: ProjectSession, args: argparse.Namespace) -> dict[str, Any]:
    """Submit the command's operation and wait as it asks: briefly, or with --block, to the end."""
    inline = DEFAULT_WAIT_SECONDS if args.wait is None else args.wait
    kind, payload = _request(args)
    # The limit it asks for, which a blocking wait outlasts.
    limit = execution_timeout(kind, payload, args.execution_timeout)
    # A strict check, which can outlast what is left to spend.
    strict = execution_timeout(kind, payload, None) == STRICT_CHECK_SECONDS
    notes = _warn_notes(project) if strict else None
    try:
        operation = project.submit_and_wait(
            kind,
            payload,
            wait_seconds=inline,
            # As asked: the session names the same default, and knows it for a resend.
            timeout_seconds=args.execution_timeout,
            retention=getattr(args, "retention", None),
            _to_end=args.block,
            _exclude_stop=args.wait is None and not args.block,
        )
        # A split batch has waited for each of its operations.
        waited = not args.block or isinstance(operation, SplitBatch)
        if not waited and not OperationOutcome(operation).terminal:
            return project.wait(
                timeout=block_seconds(limit), operation_id=operation["operation_id"]
            )
        return operation
    finally:
        if notes is not None:
            notes()


def _request(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    """The kind and payload an operation command asks for."""
    kind = {"declarations": "extract_decls"}.get(args.command, args.command.replace("-", "_"))
    payload: dict[str, Any] = {} if kind in {"check_files", "verify_batch"} else {"file": args.file}
    if kind == "suggest":
        payload.update(line=args.line, column=args.column)
        if args.tactic:
            payload["tactics"] = args.tactic
        if args.tactic_timeout is not None:
            payload["timeout_ms"] = args.tactic_timeout
    elif kind == "holes":
        payload["goals"] = not args.no_goals
        if args.at:
            payload["at"] = args.at
    elif kind == "proof_states":
        payload["cursor"] = args.cursor
        if args.max_bytes is not None:
            if not 4096 <= args.max_bytes <= 524288:
                raise UsageError("--max-bytes must be from 4096 to 524288")
            payload["max_bytes"] = args.max_bytes
    elif kind == "extract_decls":
        if args.name:
            payload["names"] = args.name
    elif kind == "sorry2lemma":
        payload.update(max_extractions=args.max, strict_final_check=args.strict_final_check)
        if args.prefix is not None:
            payload["name_prefix"] = args.prefix
    elif kind == "have2lemma":
        payload["max_extractions"] = args.max
        if args.prefix is not None:
            payload["name_prefix"] = args.prefix
    elif kind in {"simplify_proofs", "repair_proofs"}:
        if args.tactic_timeout is not None:
            payload["timeout_ms"] = args.tactic_timeout
        if kind == "simplify_proofs":
            payload.update(max_simplifications=args.max, min_reduction_bytes=args.min_saving)
        else:
            payload["max_repairs"] = args.max
        if args.tactic:
            payload["tactics"] = args.tactic
    elif kind == "check_files":
        payload.update(files=args.files, strict=not args.draft)
        if args.file_timeout is not None:
            payload["timeout"] = args.file_timeout
    elif kind == "verify_batch":
        payload.update(codes=_codes(args.codes), strict=not args.draft)
        if args.proof_timeout is not None:
            payload["timeout"] = args.proof_timeout
    elif kind == "check":
        payload["strict"] = not args.draft
        if args.through is not None:
            payload["through"] = args.through
        if args.file_timeout is not None:
            payload["timeout"] = args.file_timeout
    elif kind in {"inspect", "try_tactics"}:
        payload.update(line=args.line, column=args.column)
        if kind == "try_tactics":
            payload["tactics"] = args.tactic
            if args.goals:
                payload["goals"] = True
            if args.tactic_timeout is not None:
                payload["timeout_ms"] = args.tactic_timeout
    elif args.against is not None:
        kind = "verify_target"
        payload.update(against=args.against, execution_mode="fresh" if args.fresh else "reusable")
        if args.theorem:
            payload["theorems"] = args.theorem
        if args.stop_at_first_rejection:
            payload["stop_at_first_rejection"] = True
    else:
        kind = "verify_target"
        context = ""
        if args.context_file:
            with args.context_file.open("rb") as stream:
                raw = stream.read(128 * 1024 + 1)
            if len(raw) > 128 * 1024:
                raise UsageError(f"{args.context_file} is larger than 128 KiB")
            context = raw.decode("utf-8")
        payload.update(
            candidate_declaration=args.declaration,
            target_statement=args.target,
            target_context=context,
            execution_mode="fresh" if args.fresh else "reusable",
        )
    if getattr(args, "recheck_libraries", False):
        payload["recheck_libraries"] = True
    return kind, payload


def _export(project: ProjectSession, output: Path, workspace_id: str | None) -> dict[str, Any]:
    """Write one operation per line, newest first; never replaces an existing file."""
    count = 0
    with output.open("x", encoding="utf-8") as stream:
        try:
            for operation in project.history(workspace_id):
                stream.write(json.dumps(operation, ensure_ascii=False, allow_nan=False) + "\n")
                count += 1
        except BaseException:
            # A partial export must not pass for a complete one.
            stream.close()
            output.unlink(missing_ok=True)
            raise
    return {"status": "exported", "operations": count, "output": str(output)}


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    # Argument errors use the same mode, even before parsing has finished.
    token = _JSON.set("--json" in arguments[: arguments.index("--") if "--" in arguments else None])
    said = _SAID.set(set())
    try:
        return _main(arguments)
    finally:
        _SAID.reset(said)
        _JSON.reset(token)


def _main(argv: list[str]) -> int:
    root = parser()
    args = root.parse_args(argv)
    if args.command == "connect" and args.timeout < 0:
        root.error("connect --timeout must be zero or more seconds")
    if args.command == "check" and args.all == bool(args.file):
        root.error("check takes a FILE or --all")
    if args.command == "check" and args.all and args.wait is not None:
        root.error("check --all always waits until it is done; drop --wait")
    if args.command == "check" and args.all and args.retention is not None:
        root.error("--retention applies to one file's check; drop it with --all")
    if args.command == "check" and args.through is not None and (args.all or not args.draft):
        root.error("check --through stops one file's check early, so it needs FILE and --draft")
    if args.command == "check" and not args.all and args.every_file:
        root.error("check --every-file applies with --all")
    if args.command == "check" and not args.all and args.no_cache:
        root.error("check --no-cache applies with --all; one file's check never reuses a result")
    if getattr(args, "recheck_libraries", False) and args.draft:
        root.error("--recheck-libraries re-checks for a strict check's verdict; drop --draft")
    if args.command == "analyze":
        if args.source != (not args.modules):
            root.error("analyze takes the modules to run on, or --source to print an analyzer")
        if args.source and args.analyzer not in analysis.BUILTINS:
            root.error(f"--source prints one of LeanWarp's own: {', '.join(analysis.BUILTINS)}")
    if args.command == "verify":
        if args.against is None and (args.declaration is None or args.target is None):
            root.error("verify takes --declaration with --target, or --against CHALLENGE")
        if args.against is None and (args.theorem or args.stop_at_first_rejection):
            root.error("--theorem and --stop-at-first-rejection apply with --against")
        if args.against is not None and (args.declaration or args.target or args.context_file):
            root.error(
                "--against states every theorem itself; drop --declaration, --target and "
                "--context-file"
            )
    if args.command == "wait" and args.execution_timeout is not None and not args.block:
        root.error("--execution-timeout on wait needs --block")
    if args.command == "setup" and args.remove and (args.refresh or args.no_mcp):
        root.error("setup --remove takes only --agent")
    if args.command == "connect":
        agents.refresh_skills()
    try:
        if args.command == "skill":
            document = "references/usage.md" if args.reference else "SKILL.md"
            sys.stdout.write(
                files("leanwarp_cloud")
                .joinpath(f"skills/leanwarp/{document}")
                .read_text(encoding="utf-8")
            )
            return 0
        if args.command == "analyze" and args.source:
            sys.stdout.write(analysis.source(args.analyzer))
            return 0
        if args.command == "files":
            plan = project_upload_plan(args.project)
            report = plan.public()
            if args.dependencies:
                report["dependencies"] = dependency_files(args.project)
            _emit(report)
            return 1 if plan.problems else 0
        if args.command == "setup":
            report = setup(
                agents=args.agent, mcp=not args.no_mcp, refresh=args.refresh, remove=args.remove
            )
            if not args.refresh and not args.remove:
                report["next"] = (
                    "restart your agent so it loads LeanWarp"
                    if signed_in()
                    else "run `leanwarp auth login` in your terminal, then restart your agent"
                )
            _emit(report)
            unfinished = {"failed", "unreadable_config"}
            return 2 if any(entry.get("mcp") in unfinished for entry in report["agents"]) else 0
        if args.command == "update":
            report = update()
            _emit(report)
            return 0 if report["status"] in {"updated", "current"} else 2
        if args.command == "mcp":
            from .mcp_server import serve

            serve(args.project)
            return 0
        if args.command == "auth":
            if args.auth_command == "logout":
                credentials_path().unlink(missing_ok=True)
                _emit({"status": "local_credentials_removed", "key_revoked": False})
            else:
                if not sys.stdin.isatty():
                    raise SessionError(
                        "auth login needs an interactive terminal; in automation, set "
                        "LEANWARP_API_KEY instead"
                    )
                _open_keys_page(browser=not args.no_browser)
                save_credentials(getpass.getpass("LeanWarp API key (hidden): "))
                _emit({"status": "authenticated"})
            return 0
        if args.command == "feedback" and not feedback_enabled():
            _emit({"recorded": False, "reason": "feedback_disabled"})
            return 0
        if args.command == "doctor" and not signed_in():
            return _check_before_sign_in(args.project, show_url=args.show_url)
        if args.command == "versions" and not signed_in():
            # The catalog is public, as `doctor` reads it before sign-in.
            with LeanWarpCloud(None, interface="cli") as cloud:
                _emit(cloud.versions())
            return 0
        with load_client(interface="cli") as cloud:
            if args.command == "doctor":
                return _doctor(cloud, args.project, show_url=args.show_url)
            if args.command == "versions":
                _emit(cloud.versions())
                return 0
            if args.command == "environments":
                listed = cloud.environments()
                # Newest first: the build in progress leads.
                _emit({**listed, "environments": listed["environments"][::-1]})
                return 0
            if args.command == "delete-environment":
                _emit(_delete_environment(cloud, args.environment_id, args.confirm_workspaces))
                return 0
            if args.command == "budget":
                # Reads the journal only: outside a project, and during a build, too.
                project = ProjectSession(cloud, args.project)
                _emit(
                    project.budget(workspace_id=args.workspace)
                    if args.budget_command is None
                    else project.set_budget(
                        args.amount if args.budget_command == "set" else None,
                        workspace_id=args.workspace,
                    )
                )
                return 0
            if args.command in {"account", "resources"}:
                _emit(
                    published_worker_resources(cloud.resources())
                    if args.command == "resources"
                    else cloud.account()
                )
                return 0
            project = ProjectSession(cloud, args.project, warn=_warn)
            if args.command == "connect":
                try:
                    connected = project.connect(
                        max_spend_microusd=args.max_spend,
                        workspace_id=args.workspace,
                        ephemeral=args.ephemeral,
                        timeout=args.timeout,
                        retry=args.retry,
                        mathlib=args.mathlib,
                        libraries=args.libraries,
                        base=args.base,
                        new_base=args.new_base,
                        build=args.build,
                        # A build can take hours: say where it is, to an agent's shell too.
                        progress=_build_progress(project.root),
                    )
                except KeyboardInterrupt:
                    # Only the waiting stops: the build runs on LeanWarp.
                    _error("interrupted", _CONNECT_INTERRUPTED)
                    return 130
                if (left_out := left_out_note(connected.get("environment"))) is not None:
                    _warn(left_out)
                _warn_not_started(connected)
                _warn_workspaces_left(connected)
                _emit(connected)
                return 0
            if args.command == "workspaces":
                _emit(project.workspaces())
                return 0
            if args.command == "delete":
                _emit(project.delete(args.confirm))
                return 0
            if args.command == "prune":
                _emit(project.prune(args.confirm))
                return 0
            if args.command == "feedback":
                _emit(
                    project.feedback(
                        args.kind,
                        args.summary,
                        details=args.details,
                        severity=args.severity,
                        operation_id=args.operation,
                    )
                )
                return 0
            if args.command == "export":
                _emit(_export(project, args.output, args.workspace))
                return 0
            if args.command == "stop":
                stopped = project.stop(delete=args.delete, generation=args.generation)
                _emit(stopped)
                # Tearing down that left the workspace in place did not finish its job.
                return 2 if args.delete and not stopped["deleted"] else 0
            if args.command == "analyze":
                # It can outlast what is left to spend.
                notes = _warn_notes(project)
                try:
                    analyzed = project.analyze(
                        args.analyzer,
                        args.modules,
                        imports=args.imports,
                        timeout=args.timeout,
                        retry_failed=args.retry_failed,
                        output=args.output,
                        on_progress=_analysis_progress(),
                    )
                finally:
                    notes()
                _emit(analyzed.public())
                return analyzed.exit_code
            if args.command == "check" and args.all:
                # A whole project's run, draft or strict, can outlast what is left to spend.
                notes = _warn_notes(project)
                try:
                    report = project.check_all(
                        strict=not args.draft,
                        timeout_seconds=args.execution_timeout,
                        file_timeout=args.file_timeout,
                        cache=not args.no_cache,
                        every_file=args.every_file,
                        recheck_libraries=args.recheck_libraries,
                        progress=_check_progress,
                    )
                except CheckAllInterrupted as interrupted:
                    report = interrupted.report
                except KeyboardInterrupt:
                    # Not while a batch was sent or waited for: its report says that.
                    return _error(
                        "interrupted",
                        "interrupted before this run had a report: `leanwarp status` says "
                        "whether a batch still runs, and `leanwarp cancel` stops it",
                    )
                finally:
                    notes()
                if trusted := trusted_libraries(report, _recheck(argv, args.command)):
                    report["trusted_libraries"] = trusted
                _emit(report)
                return Judgement(success=report["success"], decided=report["decided"]).exit_code
            if args.command in {
                "status",
                "recover",
                "reconcile",
                "cancel",
                "disconnect",
                "sync",
                "apply",
            }:
                result = getattr(project, args.command)()
                if args.command in {"recover", "cancel"} and "operation_id" in result:
                    _emit(_priced(project, reported(result, recheck=_recheck(argv, ""))))
                    return _exit_code(result)
                if isinstance(operation := result.get("operation"), dict):
                    result["operation"] = OperationOutcome(operation).in_source_order()
                _emit(result)
                return 0
            # Without a named limit, blocking outlasts the longest one: a strict check's.
            result = (
                project.wait(
                    timeout=block_seconds(
                        STRICT_CHECK_SECONDS
                        if args.execution_timeout is None
                        else args.execution_timeout
                    )
                    if args.block
                    else args.timeout
                )
                if args.command == "wait"
                else _operation(project, args)
            )
            _emit(_priced(project, reported(result, recheck=_recheck(argv, args.command))))
            return _exit_code(result)
    except ConnectTimeout as error:
        _emit({"error": error.code, "message": str(error), "retryable": error.retryable})
        return 3
    except OperationTimeout as error:
        # As last read, never as submitted: unknown when no read succeeded.
        seen = error.operation or {}
        ran = progress(seen)
        _emit(
            {
                "error": "poll_timeout",
                "message": "the operation is still running"
                f"{progress_words(ran)}; run `leanwarp wait` again",
                "operation_id": error.operation_id,
                "running": True,
                "state": seen.get("state", "unknown"),
                **ran,
            }
        )
        return 3
    except LeanWarpCloudError as error:
        return _error(
            error.code,
            str(error),
            http_status=error.status,
            retryable=error.retryable,
            **error.details,
            **({"retry_after": error.retry_after} if error.retry_after is not None else {}),
            # A money stop says which limit stopped it, who changes that, what next and
            # what is available now.
            **_stopped(args.project, error.code, error.details.get("scope")),
        )
    except LeanWarpTransportError as error:
        if not error.retryable or error.pending_submission:
            return _error(error.code, str(error), retryable=error.retryable)
        return _error(
            error.code,
            "could not reach LeanWarp; check your connection and run the command again",
            retryable=True,
        )
    except LeanWarpError as error:
        # A build the shared limit or credit stopped says so too.
        return _error(
            error.code,
            str(error),
            retryable=error.retryable,
            **_stopped(args.project, error.code, getattr(error, "details", {}).get("scope")),
        )
    except UnicodeDecodeError:
        return _error("local_error", "the file is not UTF-8 text")
    except OSError as error:
        # The path and the system's reason only; never file contents or credentials.
        return _error("local_error", f"{error.strerror or 'cannot read'}: {error.filename}")
    except ValueError:
        return _error("local_error", "the request could not be prepared")


if __name__ == "__main__":
    raise SystemExit(main())
