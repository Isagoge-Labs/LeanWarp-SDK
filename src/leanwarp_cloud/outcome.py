"""Separate transport completion from Lean's mathematical result.

Every verification result (a check, each batch entry, a fixed-target verification)
has one status. Verdicts: ``ok``, ``error`` (Lean's errors), ``rejected``
(refused, with the reason in ``failure.kind``) and ``unchecked_packages``.
A strict check trusts the libraries your environment built as built: an accepted
file whose imports reach them is ``ok`` with ``trusted_packages`` naming them
(`trusted_libraries` says so in one line). ``unchecked_packages`` names packages a
check could not independently check. Only ``ok`` passes. No verdict: ``timeout``,
``infrastructure_failure`` and ``not_checked``; the proof was neither accepted
nor refuted, so retry it when ``failure.retryable`` is true rather than repair
it. One is the source's: ``incomplete_reading``, where Lean stopped reading the
source before its end (for example at ``#exit``, or an ``import`` after the
header), so the rest was never checked; not retryable: change the source.

A verification of many theorems (``targets``) is ``ok`` when each is ``verified``,
``rejected`` when one was, and ``incomplete``, no verdict, when none was but some were
``not_checked``.

A file rewrite that ran out of time before it reached any target (``failed``
with no targets or only ``skipped`` ones, and ``timed_out`` ``file`` or
``operation_timed_out``) found nothing: no answer either.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from operator import itemgetter
from typing import Any

from .budget import money_stop

# How far a suggestion's recheck reached: the whole file is proved (strict), or
# its declaration is, while others still have holes (declaration).
SUGGESTION_VERIFICATIONS = frozenset({"strict", "declaration"})
#: The statuses that decide nothing about the proof.
NON_VERDICTS = frozenset({"timeout", "infrastructure_failure", "not_checked"})
#: The receipt policies of a fixed-target verification the checker accepted: `_v3`
#: from engines whose strict checks pass over unused unfinished imports, `_v2` before.
#: A tuple, so a malformed (unhashable) policy is simply not one of them.
FIXED_TARGET_POLICIES = ("fixed_target_kernel_check_v2", "fixed_target_kernel_check_v3")
#: The policy of each receipt when one verification covers many theorems.
TARGET_LIST_POLICY = "fixed_target_kernel_check_v4"
_BATCHES = frozenset({"check_files", "verify_batch"})
#: A batch's counters and the entry statuses each counts; together they partition the batch.
BATCH_COUNTERS: Mapping[str, frozenset[str]] = {
    "passed": frozenset({"ok"}),
    "failed": frozenset({"error", "rejected"}),
    "unchecked_packages": frozenset({"unchecked_packages"}),
    "timed_out": frozenset({"timeout"}),
    "infrastructure_failures": frozenset({"infrastructure_failure"}),
    "not_checked": frozenset({"not_checked"}),
}
#: The list a listing tool returns, even for a file that does not compile.
_LISTINGS = {"holes": "holes", "extract_decls": "declarations", "proof_states": "rows"}
#: The `inspect` statuses that promise goals.
_INSPECTED = frozenset({"available", "proof_state", "metadata_only"})
# The statuses each source tool documents as its answer. Anything else, a
# missing status included, is no answer at all.
_ANSWERS: dict[str, frozenset[str]] = {
    # `partial` is a draft asked to stop at a command: no verdict, whatever it covered.
    "check": frozenset({"ok", "error", "rejected", "unchecked_packages", "partial"}),
    "verify_target": frozenset({"ok", "error", "rejected"}),
    "inspect": frozenset({"available", "proof_state", "metadata_only", "unavailable", "error"}),
    "suggest": frozenset({"closed", "not_closed", "error"}),
    "holes": frozenset({"ok", "error"}),
    "extract_decls": frozenset({"ok", "error"}),
    "proof_states": frozenset({"ok", "error"}),
    "sorry2lemma": frozenset(
        {"extracted", "partial", "unchanged", "no_targets", "failed", "error"}
    ),
    # A proof rewrite is `rejected` when LeanWarp's audit refused the rewritten file.
    "have2lemma": frozenset(
        {"extracted", "partial", "unchanged", "no_targets", "failed", "rejected", "error"}
    ),
    "simplify_proofs": frozenset(
        {"simplified", "partial", "unchanged", "no_targets", "failed", "rejected", "error"}
    ),
    "repair_proofs": frozenset(
        {"repaired", "partial", "no_targets", "failed", "rejected", "error"}
    ),
    # A page of a program's data, or why it cannot run: never a verdict.
    "analyze": frozenset({"complete", "partial", "failed"}),
}
# Each file rewrite's statuses that answered without a failure.
REWRITE_SUCCESSES: Mapping[str, frozenset[str]] = {
    "sorry2lemma": frozenset({"extracted", "partial", "unchanged", "no_targets"}),
    "have2lemma": frozenset({"extracted", "partial", "unchanged", "no_targets"}),
    "simplify_proofs": frozenset({"simplified", "partial", "unchanged", "no_targets"}),
    "repair_proofs": frozenset({"repaired", "partial", "no_targets"}),
}
# Error codes of a source tool's dependency preparation that stopped without
# Lean's answer: no answer either.
_STOPPED = frozenset({"timeout", "resource_exhausted", "cancelled"})


@dataclass(frozen=True)
class Judgement:
    """What an operation established: ``success`` and ``decided`` are None while it runs.

    ``decided`` is true only for an answer recognised positively: a verdict (or
    a tool's documented answer) with every field its status promises, of the
    right type. A missing, unknown or malformed result, a non-verdict, and an
    acceptance without its evidence are not decided.
    """

    success: bool | None
    decided: bool | None

    @property
    def exit_code(self) -> int:
        """0 success, 1 a decided failure, 3 running, 4 no verdict."""
        if self.success is None:
            return 3
        if self.success:
            return 0
        return 1 if self.decided else 4


# The service's limit on the time one file's own Lean work may take, 60 seconds unless
# asked for.
MAX_FILE_TIMEOUT_SECONDS = 300
# How a single check that used all its time can have longer.
_CHECK_TIMEOUT_HINT = (
    "the file used all of Lean's time this check had (60 seconds by default): give it more "
    f"with `leanwarp check FILE --file-timeout {MAX_FILE_TIMEOUT_SECONDS}` (adding "
    "`--draft` for a draft check)"
)
_PARTIAL_HINT = (
    "partial: only the commands in `coverage` were checked, so this is no verdict on the "
    "file. Check the whole file before you call it done"
)
_REWRITE_TIMEOUT_HINT = (
    "the time ran out before any target was tried, so this is no verdict: give the "
    "operation more time (`--execution-timeout` in the CLI, `timeout_seconds` in Python; "
    "the MCP tools use the default, so run it from the CLI)"
)
_REWRITE_FILE_HINT = (
    "one check of the whole file took longer than its limit, so no target was tried: split the file"
)
# The engine gives no goals in a file with CRLF line ends; it says only that.
_CRLF_GOALS_HINT = (
    "goals are not given for a file with CRLF line ends: leave `--goals` out (`goals` "
    "false in MCP and Python), or convert the file to LF line ends"
)
_SEARCH_TIMEOUT_HINT = (
    "every tactic tried ran out of its time, so this is no verdict on them: try "
    "`timed_out_tactics` again with a longer `--tactic-timeout` (`timeout_ms` in MCP and "
    "Python), at most 60000"
)


# What an operation fails with when a spending limit (the account's shared one or the
# workspace's, as its `error_scope` says) or the account's credit stops it. A batch
# keeps the entries it finished, the rest `not_checked`; another attempt is refused too
# until the limit or the credit changes.
FINANCIAL_STOP_CODES = frozenset({"leanwarp_budget_exceeded", "leanwarp_insufficient_credit"})


def financially_stopped(operation: Mapping[str, Any]) -> bool:
    """Whether a spending limit or the account's credit failed ``operation``."""
    return (
        operation.get("state") == "failed" and operation.get("error_code") in FINANCIAL_STOP_CODES
    )


RUNNING = Judgement(success=None, decided=None)
UNDECIDED = Judgement(success=False, decided=False)


# Why the service started an operation again (`execution.restarted.reason`), in words.
_RESTART_REASONS = {
    "release": "a LeanWarp update moved it",
    "worker_lost": "its worker stopped responding",
}


def startup_in_queue(operation: Mapping[str, Any]) -> bool:
    """A worker started by connect has no creation or readiness wait during dispatch."""
    execution, timing = operation.get("execution"), operation.get("timing")
    return (
        isinstance(execution, Mapping)
        and execution.get("worker") == "started"
        and isinstance(timing, Mapping)
        and timing.get("queued_ms") is not None
        and timing.get("create_ms") is None
        and timing.get("ready_ms") is None
    )


def progress(operation: Mapping[str, Any]) -> dict[str, Any]:
    """How far LeanWarp says ``operation`` has run, where it says so, while it runs or
    once it ended: ``restarts``, why each restart came, in order, and ``elapsed_ms``,
    the execution time it has used across every worker. Neither from a service that
    does not give them."""
    execution = operation.get("execution")
    if not isinstance(execution, Mapping):
        return {}
    restarts, elapsed = execution.get("restarts"), execution.get("elapsed_ms")
    named = isinstance(restarts, list) and all(isinstance(reason, str) for reason in restarts)
    return {
        **({"restarts": list(restarts)} if named and restarts else {}),
        **({"elapsed_ms": elapsed} if type(elapsed) is int and elapsed >= 0 else {}),
    }


def progress_words(progress: Mapping[str, Any]) -> str:
    """``progress`` (see `progress`) as words after a comma; nothing without any."""
    words = ""
    restarts = progress.get("restarts") or []
    if restarts:
        times = {1: "once", 2: "twice"}.get(len(restarts), f"{len(restarts)} times")
        why: list[str] = []
        for reason in restarts:
            said = _RESTART_REASONS.get(reason)
            if said is not None and (not why or why[-1] != said):
                why.append(said)
        words += f", started again {times}" + (f" ({', then '.join(why)})" if why else "")
    elapsed = progress.get("elapsed_ms")
    if elapsed is not None:
        words += f", {round(elapsed / 1000):,} s of its time limit used"
    return words


def retryable_failure(failure: object) -> bool:
    """Whether a result's or entry's ``failure`` says running it again can succeed."""
    return isinstance(failure, dict) and failure.get("retryable") is True


def accepted_receipt(receipt: object, policies: tuple[str, ...] = FIXED_TARGET_POLICIES) -> bool:
    """Whether a fixed-target receipt is the checker's acceptance of a named theorem."""
    return (
        isinstance(receipt, dict)
        and receipt.get("policy") in policies
        and isinstance(receipt.get("candidate_declaration"), str)
        and bool(receipt["candidate_declaration"])
    )


def judge_result(kind: object, result: object) -> Judgement:
    """The judgement of a completed operation of ``kind`` with this ``result``.

    The single rule every reader uses: reported results, the CLI's exit code and
    ``check --all``'s aggregate.
    """
    if not isinstance(result, dict):
        return UNDECIDED
    raw_status = result.get("status")
    status = raw_status if isinstance(raw_status, str) else None
    if kind in _BATCHES:
        return _judge_entries(result)
    if kind == "try_tactics":
        trials = result.get("results")
        if isinstance(trials, list):
            if not trials and result.get("skipped"):
                return UNDECIDED
            if trials and all(
                isinstance(trial, dict) and trial.get("state") == "unavailable" for trial in trials
            ):
                return UNDECIDED
            # A completed trial batch can contain unsuccessful candidate tactics.
            # This says nothing about whether the theorem has been proved.
            return Judgement(success=True, decided=True)
        return Judgement(success=False, decided=_actionable_error(result))
    if not isinstance(kind, str):
        return UNDECIDED
    answers = _ANSWERS.get(kind)
    if answers is None or status not in answers or not _well_formed(kind, status, result):
        return UNDECIDED
    if kind in REWRITE_SUCCESSES and _out_of_time_before_any_target(status, result):
        return UNDECIDED
    if kind == "suggest" and _inconclusive_search(status, result):
        return UNDECIDED
    if kind == "check" and status == "partial":
        # An error in what it covered refuses the file, as does a warning where
        # `warningAsError` is set; without either, the rest is unchecked.
        return Judgement(
            success=False,
            decided=(_named_failure(result) and result["failure"]["kind"] == WARNING_AS_ERROR)
            or any(
                isinstance(item, dict) and item.get("severity") == "error"
                for item in result["diagnostics"]
            ),
        )
    return Judgement(success=_succeeded(kind, result), decided=True)


def batch_status(counts: Mapping[str, int], *, entries: int) -> str:
    """The status of a batch of ``entries`` with these counters: ``ok`` when every
    entry passed, ``failed`` when Lean or the checker refused one, ``incomplete``
    when one has no verdict, and otherwise ``unchecked_packages``: every entry was
    accepted, some over packages that were not independently checked."""
    if counts["passed"] == entries:
        return "ok"
    if counts["failed"]:
        return "failed"
    if counts["passed"] + counts["unchecked_packages"] == entries:
        return "unchecked_packages"
    return "incomplete"


def judge_batch(result: Mapping[str, Any], *, entries: int) -> Judgement:
    """The judgement of a batch of ``entries`` from its status and counters.

    Decided only when the counters are non-negative integers that add up to
    the batch and its status follows from them (`batch_status`).
    """
    raw = [result.get(name) for name in BATCH_COUNTERS]
    counts = [count for count in raw if type(count) is int and count >= 0]
    if len(counts) != len(raw) or sum(counts) != entries:
        return UNDECIDED
    status = result.get("status")
    if status != batch_status(result, entries=entries) or status == "incomplete":
        return UNDECIDED
    return Judgement(success=status == "ok", decided=True)


#: The ``failure.kind`` of a file Lean accepted with a warning, where its library sets
#: `warningAsError`.
WARNING_AS_ERROR = "warning_as_error"
# The warning a draft's `sorry` gives, which the draft and hole tools rely on.
_SORRY_WARNING = re.compile(r"declaration uses ['`]sorry['`]\s*$")
# LeanWarp's checker's own warning, which Lean never gives, so `lake build` never fails
# on: its message has no position, as each of Lean's has.
_CHECKER_WARNING = re.compile(
    r"[0-9]+ imported declaration\(s\) are not proved; nothing checked here uses them: "
)


def warnings_as_errors(
    kind: object, result: dict[str, Any], files: Collection[str], *, draft: bool
) -> dict[str, Any]:
    """``result``, of a ``check`` of one of ``files`` or a ``check_files``, with each of
    ``files`` Lean accepted with a warning failed, as `lake build` fails it where its
    library sets `warningAsError`: ``rejected`` with ``failure.kind`` `WARNING_AS_ERROR`, or
    a ``partial`` one refused. A draft's ``sorry`` warning is not one, nor LeanWarp's
    checker's own about unused unproved imports. A batch's counters
    and status follow its rows. Nothing else changes: only a pass becomes a failure."""
    if not files:
        return result
    if kind == "check":
        return row_warnings_as_errors(result, draft=draft)
    rows = result.get("results")
    if kind != "check_files" or not isinstance(rows, list):
        return result
    judged = [
        row_warnings_as_errors(row, draft=draft)
        if isinstance(row, dict) and row.get("file") in files
        else row
        for row in rows
    ]
    passes = [
        before["status"] for before, after in zip(rows, judged, strict=True) if after is not before
    ]
    if not passes:
        return result
    counts = {name: result[name] for name in BATCH_COUNTERS if type(result.get(name)) is int}
    if len(counts) < len(BATCH_COUNTERS):
        # Malformed counters stay so: the batch is no verdict either way.
        return {**result, "results": judged}
    for status in passes:
        counts["passed" if status == "ok" else "unchecked_packages"] -= 1
        counts["failed"] += 1
    status = batch_status(counts, entries=len(rows))
    return {**result, **counts, "status": status, "results": judged}


def row_warnings_as_errors(row: dict[str, Any], *, draft: bool) -> dict[str, Any]:
    """One file's ``row``, failed if Lean accepted it with a warning or may have. A row
    that leaves diagnostics out may count all its warnings, as this judges them, before
    any were (``warning_count``): only one without that count may hide a warning."""
    diagnostics = row.get("diagnostics")
    if row.get("status") not in ("ok", "unchecked_packages", "partial") or not isinstance(
        diagnostics, list
    ):
        return row
    warnings = [
        item
        for item in diagnostics
        if isinstance(item, dict)
        and item.get("severity") == "warning"
        and not (draft and _SORRY_WARNING.search(str(item.get("message"))))
        and not _CHECKER_WARNING.match(str(item.get("message")))
    ]
    omitted, counted = row.get("diagnostics_omitted"), row.get("warning_count")
    found = max(counted, len(warnings)) if type(counted) is int else len(warnings)
    if found:
        why = f"Lean gave {found} warning(s)"
    elif type(counted) is not int and type(omitted) is int and omitted > 0:
        why = f"{omitted} diagnostic(s) left out of this result may hide a warning"
    else:
        return row
    failure = {
        "kind": WARNING_AS_ERROR,
        "retryable": False,
        "message": f"{why}, and this file's library sets `warningAsError`, under which "
        "`lake build` fails a file for any warning",
    }
    # A refused file passed nothing, so it trusted nothing either.
    kept = {key: value for key, value in row.items() if key != "trusted_packages"}
    return {
        **kept,
        "failure": failure,
        **({} if row["status"] == "partial" else {"status": "rejected"}),
    }


def _judge_entries(result: dict[str, Any]) -> Judgement:
    """A batch's judgement, whose counters must count exactly its entries."""
    entries = result.get("results")
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        return UNDECIDED
    tally = Counter(
        entry.get("status") for entry in entries if isinstance(entry.get("status"), str)
    )
    for name, statuses in BATCH_COUNTERS.items():
        if result.get(name) != sum(tally[status] for status in statuses):
            return UNDECIDED
    return judge_batch(result, entries=len(entries))


def _well_formed(kind: str, status: str, result: dict[str, Any]) -> bool:
    """Whether a tool's answer carries every field its status promises."""
    if status == "error":
        return _answered_error(kind, result)
    if kind in _LISTINGS:
        return isinstance(result.get(_LISTINGS[kind]), list)
    if kind == "analyze":
        return isinstance(result.get("error" if status == "failed" else "modules"), (dict, list))
    if kind == "inspect":
        return status not in _INSPECTED or isinstance(result.get("goal_contexts"), list)
    if kind == "suggest":
        if status == "closed":
            return result.get("verification") in SUGGESTION_VERIFICATIONS and isinstance(
                result.get("patch"), dict
            )
        return type(result.get("tried")) is int and isinstance(result.get("rejections"), list)
    if kind in REWRITE_SUCCESSES:
        return (
            isinstance(result.get("targets"), list)
            and type(result.get("source_changed")) is bool
            and (status != "rejected" or isinstance(result.get("reason"), str))
        )
    if kind == "verify_target" and "targets" in result:
        return _answered_targets(status, result)
    # A check or a fixed-target verification.
    if status == "ok" and kind == "verify_target":
        # Accepted only with the checker's receipt; without one, no verdict.
        return accepted_receipt(result.get("receipt"))
    if status == "rejected" and not _named_failure(result):
        return False
    if status == "unchecked_packages" and not _named_packages(result):
        return False
    if status == "partial" and not isinstance(result.get("coverage"), dict):
        return False
    return isinstance(result.get("diagnostics"), list)


def _answered_targets(status: str, result: dict[str, Any]) -> bool:
    """Whether a verification of many theorems has the evidence of its verdict: `ok`,
    the checker's receipt for every one of them; `rejected`, why one was refused, or what
    they share was."""
    targets = result["targets"]
    if not isinstance(targets, list) or not all(isinstance(target, dict) for target in targets):
        return False
    if status == "rejected":
        refused = [target for target in targets if target.get("status") == "rejected"]
        return any(map(_named_failure, [*refused, result]))
    return (
        bool(targets)
        and "failure" not in result
        and all(
            target.get("status") == "verified"
            and accepted_receipt(target.get("receipt"), (TARGET_LIST_POLICY,))
            and target["receipt"]["candidate_declaration"] == target.get("declaration")
            for target in targets
        )
    )


def _out_of_time_before_any_target(status: str, result: dict[str, Any]) -> bool:
    """Whether a file rewrite failed only because its time ran out before it tried any
    target: the check of the whole file (``timed_out`` ``file``) or the operation's time
    (``operation_timed_out``). That does not say there are none, or none to rewrite.

    It found none, or every target it lists is ``skipped``, never reached. A result too
    large to return leaves out only skipped targets, so any it left out were skipped too."""
    return status == "failed" and (
        all(
            isinstance(target, dict) and target.get("status") == "skipped"
            for target in result["targets"]
        )
        and (result.get("timed_out") == "file" or result.get("operation_timed_out") is True)
    )


def _inconclusive_search(status: str, result: dict[str, Any]) -> bool:
    """Whether a tactic search that closed nothing learnt nothing either: no recheck
    refused a tactic, and every one it tried ran out of time (`timed_out_tactics`, which
    also names any the engine could not try). That does not say they fail. Over its
    whole list, each candidate is one of those; when its time ran out first, each it
    tried (`tried`)."""
    timed_out = result.get("timed_out_tactics")
    if status != "not_closed" or result["rejections"] or not isinstance(timed_out, list):
        return False
    candidates = result.get("candidates")
    attempted: int = result["tried"]
    if result.get("exhausted") == "portfolio" and type(candidates) is int:
        attempted = candidates
    return len(timed_out) >= attempted


def _named_packages(result: dict[str, Any]) -> bool:
    unchecked = result.get("unchecked_packages")
    return isinstance(unchecked, dict) and isinstance(unchecked.get("packages"), list)


def _named_failure(result: dict[str, Any]) -> bool:
    failure = result.get("failure")
    return isinstance(failure, dict) and isinstance(failure.get("kind"), str)


def _actionable_error(result: dict[str, Any]) -> bool:
    error = result.get("error")
    return (
        isinstance(error, dict)
        and isinstance(error.get("code"), str)
        and (error["code"] not in _STOPPED)
    )


def _answered_error(kind: str, result: dict[str, Any]) -> bool:
    """Whether a source tool's ``error`` is its answer, not a stopped preparation."""
    if "error" in result:
        return _actionable_error(result)
    # A listing of a file that does not compile is still a listing.
    return isinstance(result.get(_LISTINGS.get(kind, "diagnostics")), list)


def _succeeded(kind: str, result: dict[str, Any]) -> bool:
    status = result.get("status")
    if kind == "inspect":
        # Goal availability is separate from whether the worker retained a
        # proof state. Older services expose only that retention status.
        goals = result.get("goal_contexts")
        return (
            status in _INSPECTED
            and ("goal_status" not in result or result["goal_status"] == "available")
            and isinstance(goals, list)
            and bool(goals)
            and all(
                isinstance(goal, dict)
                and isinstance(goal.get("target"), str)
                and bool(goal["target"].strip())
                for goal in goals
            )
        )
    if kind == "suggest":
        # A closing tactic that changed nothing else, at one of the recheck tiers.
        return status == "closed"
    if kind in _LISTINGS:
        # A listing of a file that does not compile yet is still a listing;
        # its status and diagnostics say whether the file compiles. A name asked for
        # that the file does not declare fails it.
        return isinstance(result.get(_LISTINGS[kind]), list) and not not_found(result)
    if kind == "analyze":
        return status != "failed"
    if kind in REWRITE_SUCCESSES:
        # Obligations are extracted, not proved; a failed or refused rewrite is not success.
        return status in REWRITE_SUCCESSES[kind]
    return status == "ok"


class SplitBatch(dict[str, Any]):
    """The result of a ``check_files`` a project session ran as several operations, from
    their own checked results. No response is one, so none passes without its receipt."""


@dataclass(frozen=True)
class OperationOutcome:
    """A terminal or pending operation, including the unmodified server receipt, or a
    `SplitBatch`."""

    operation: dict[str, Any]

    @property
    def terminal(self) -> bool:
        return self.operation.get("state") in {"completed", "failed", "cancelled"}

    @property
    def result(self) -> dict[str, Any] | None:
        envelope = self.operation.get("result")
        if not isinstance(envelope, dict):
            return None
        result = envelope.get("result")
        answer = result if isinstance(result, dict) else None
        if isinstance(self.operation, SplitBatch):
            return answer
        operation_id = self.operation.get("operation_id")
        revision = self.operation.get("revision")
        if (
            not isinstance(operation_id, str)
            or not operation_id.strip()
            or type(revision) is not int
            or revision < 0
            or envelope.get("operation_id") != operation_id
            or type(envelope.get("revision")) is not int
            or envelope["revision"] != revision
            or type(envelope.get("generation")) is not int
            or envelope["generation"] < 1
        ):
            return None
        return answer

    def in_source_order(self) -> dict[str, Any]:
        """Order displayed declarations before truncation, keeping the receipt intact."""
        if self.operation.get("kind") != "extract_decls":
            return self.operation
        result = self.result
        if result is None or not isinstance(rows := result.get("declarations"), list):
            return self.operation
        try:
            ordered = sorted(rows, key=itemgetter(*_RANGE_KEYS))
        except (KeyError, TypeError):
            ordered = sorted(rows, key=_partial_range)
        listing = {**result, "declarations": ordered}
        return {**self.operation, "result": {**self.operation["result"], "result": listing}}

    @property
    def judgement(self) -> Judgement:
        """What the operation established; see `judge_result`."""
        if not self.terminal:
            return RUNNING
        if self.operation.get("state") != "completed":
            # Failed or cancelled before a result: nothing was decided.
            return UNDECIDED
        return judge_result(self.operation.get("kind"), self.result)

    @property
    def verified(self) -> bool:
        return self.operation.get("kind") == "verify_target" and self.judgement.success is True

    @property
    def decided(self) -> bool:
        """Whether a finished operation reached a verdict, or a tool's answer."""
        return self.judgement.decided is True

    @property
    def successful(self) -> bool:
        """Proof rejection and diagnostics do not become success through HTTP 200."""
        return self.judgement.success is True


RECHECK_OPTION = "A check with `recheck_libraries`"


def trusted_libraries(result: Mapping[str, Any], recheck: str = RECHECK_OPTION) -> str | None:
    """One line naming the libraries the accepted strict checks of ``result`` (a check,
    a batch's rows, or sorry2lemma's strict final check) trusted as built and did not
    re-check, and what re-checks them (``recheck``: the CLI gives its exact command);
    None where they trusted none."""
    rows = result.get("results")
    names = sorted(
        {
            str(name)
            for row in (rows if isinstance(rows, list) else [result])
            if isinstance(row, Mapping)
            and "ok" in (row.get("status"), row.get("strict_final_check"))
            and isinstance(trusted := row.get("trusted_packages"), Mapping)
            and isinstance(packages := trusted.get("packages"), list)
            for name in packages
        }
    )
    if not names:
        return None
    return (
        f"Trusted as built, not re-checked: {named(names)}, libraries your environment "
        f"built that the imports reach. {recheck} re-checks them."
    )


def simplification_note(operation: Mapping[str, Any]) -> str | None:
    """Explain the target count in summaries without changing the operation."""
    if operation.get("kind") != "simplify_proofs" or operation.get("success") is not True:
        return None
    envelope = operation.get("result")
    result = envelope.get("result") if isinstance(envelope, dict) else None
    if not isinstance(result, dict) or result.get("status") != "unchanged":
        return None
    if result.get("operation_timed_out"):
        return "the time limit ended the search. The file is unchanged."
    if result.get("skipped"):
        return "some targets were skipped. The file is unchanged."
    return "no shorter proof found. The file is unchanged."


_RANGE_KEYS = ("start_line", "start_column", "end_line", "end_column")


def _partial_range(row: Any) -> tuple[float, ...]:
    """Start position, then end position. Missing coordinates come last."""
    if not isinstance(row, dict):
        return (float("inf"),)
    return tuple(
        value if type(value := row.get(key)) is int else float("inf") for key in _RANGE_KEYS
    )


def reported(operation: dict[str, Any], *, recheck: str = RECHECK_OPTION) -> dict[str, Any]:
    """Lead an operation with whether it passed and whether it was decided.

    ``success`` and ``decided`` are true, false, or null while running. A failure
    that was decided is a wrong proof; one that was not is ours to retry. ``recheck``
    is what `trusted_libraries` says re-checks the libraries a pass trusted.
    """
    outcome = OperationOutcome(operation)
    judgement = outcome.judgement
    shown = {
        "success": judgement.success,
        "decided": judgement.decided,
        **outcome.in_source_order(),
    }
    if financially_stopped(operation):
        shown["money_stop"] = money_stop(operation["error_code"], operation.get("error_scope"))
        if operation.get("kind") in _BATCHES:
            shown["stopped"] = _stopped_batch(outcome)
    result = outcome.result or {}
    failure = result.get("failure")
    if (
        operation.get("kind") == "check"
        and result.get("status") == "timeout"
        and not retryable_failure(failure)
        # An older service says only that the time ran out, not how to have more.
        and not (isinstance(failure, dict) and failure.get("message"))
    ):
        shown["hint"] = _CHECK_TIMEOUT_HINT
    if operation.get("kind") == "check" and result.get("status") == "partial":
        shown["hint"] = _PARTIAL_HINT
    if operation.get("kind") in ("check", "sorry2lemma", *_BATCHES) and (
        trusted := trusted_libraries(result, recheck)
    ):
        shown["trusted_libraries"] = trusted
    if operation.get("kind") == "extract_decls" and (missing := not_found(result)):
        shown["not_found"] = missing
    if (
        operation.get("kind") in REWRITE_SUCCESSES
        and isinstance(result.get("targets"), list)
        and _out_of_time_before_any_target(str(result.get("status")), result)
    ):
        shown["hint"] = (
            _REWRITE_FILE_HINT if result.get("timed_out") == "file" else _REWRITE_TIMEOUT_HINT
        )
    if (
        operation.get("kind") == "suggest"
        and judgement.decided is False
        and isinstance(result.get("rejections"), list)
        and type(result.get("tried")) is int
        and _inconclusive_search(str(result.get("status")), result)
    ):
        shown["hint"] = _SEARCH_TIMEOUT_HINT
    if (
        operation.get("kind") == "try_tactics"
        and isinstance(unavailable := result.get("unavailable"), str)
        and "CRLF" in unavailable
    ):
        shown["hint"] = _CRLF_GOALS_HINT
    return shown


def not_found(result: Mapping[str, Any]) -> list[str]:
    """The names a declarations listing was asked for that its file does not declare."""
    audits = result.get("axiom_audits")
    return [
        str(audit.get("declaration"))
        for audit in (audits if isinstance(audits, list) else ())
        if isinstance(audit, dict) and audit.get("reason") == "declaration_not_found"
    ]


def _stopped_batch(outcome: OperationOutcome) -> str:
    """Which entries of a batch a spending limit or the credit stopped finished, and which
    were not checked, in words."""
    cause, once = _STOPPED_BY[
        "credit"
        if outcome.operation.get("error_code") == "leanwarp_insufficient_credit"
        else "account"
        if outcome.operation.get("error_scope") == "account"
        else "workspace"
    ]
    entries = (outcome.result or {}).get("results")
    rows = (
        [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []
    )
    key = "file" if outcome.operation.get("kind") == "check_files" else "custom_id"
    finished = [str(row.get(key)) for row in rows if row.get("status") != "not_checked"]
    unchecked = [str(row.get(key)) for row in rows if row.get("status") == "not_checked"]
    if not finished:
        return (
            f"{cause} stopped this batch before any entry finished, so none was checked: "
            f"run it again once {once}"
        )
    return (
        f"{cause} stopped this batch. Finished: {len(finished)} ({named(finished)}). "
        f"Not checked: {len(unchecked)} ({named(unchecked)}); run those again once {once}"
    )


# What stopped a batch, and what lets its unchecked entries run again.
_STOPPED_BY = {
    "account": ("the account's shared spending limit", "the account owner raises it"),
    "workspace": ("the workspace's spending limit", "it is raised"),
    "credit": ("the account's credit", "credit is added"),
}


def named(names: list[str]) -> str:
    """Up to ten names, and how many more."""
    shown = ", ".join(names[:10]) or "none"
    return shown + (f" and {len(names) - 10} more" if len(names) > 10 else "")
