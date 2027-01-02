"""Short MCP tool results: what an agent acts on first, and a count of what was left out.

A full operation can be a megabyte of diagnostics and per-entry results, more than
an agent should read to learn whether a check passed. The compact form keeps the
verdict, the operation's identity and its errors first, shortens long lists and
text, and records under ``omitted`` each path it shortened with how many entries
or characters it left out. Every path in ``omitted`` is in the full result.

It never changes a status: a result's ``status``, its batch counts and its
``failure`` survive every shortening, so a non-verdict never reads as a verdict.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .outcome import simplification_note

#: The fields that say which operation this is and how it ended.
VERDICT_FIELDS = (
    "success",
    "decided",
    "operation_id",
    "kind",
    "state",
    "revision",
    "base_sha256",
    "error_code",
    "error_message",
    # Which spending limit stopped it: `account` (shared) or `workspace`.
    "error_scope",
    "retryable",
    # A spending limit or the credit stopped it: which limit, who changes it, what next.
    "money_stop",
    # A batch so stopped: which entries finished.
    "stopped",
    # A batch split by its files' Lean options: each operation, and the files not sent.
    "operations",
    "not_sent",
    # The lakefile's Lean options it ran without, and why when it ran with none.
    "lean_options_ignored",
    "lean_options_note",
    # How a check that used all its time can have longer, or what a partial one is.
    "hint",
    # The libraries the environment built that its accepted checks trusted.
    "trusted_libraries",
    # The names a declarations listing was asked for that the file does not declare.
    "not_found",
    # What the project's files leave checks reading, said by this command itself.
    "notices",
)
# Successively tighter (characters per text, entries per list) until it fits.
_LIMITS = ((2000, 20), (600, 8), (200, 3))
_BUDGET_BYTES = 16 * 1024
# Lists that mislead when cut, however the cut is counted: which axioms a declaration
# depends on, and whether its statement or its proof uses a dependency.
_UNCUT = frozenset(
    {
        "result.axiom_audits[].axioms",
        "result.declarations[].dependency_evidence[].roles",
        "result.holes[].goals[].hypotheses",
    }
)


def summary(operation: Mapping[str, Any]) -> dict[str, Any]:
    """The operation's verdict and identity, without its result."""
    shown = {field: operation[field] for field in VERDICT_FIELDS if field in operation}
    if note := simplification_note(operation):
        shown["hint"] = note
    return shown


def compact(operation: Mapping[str, Any]) -> dict[str, Any]:
    """The operation's verdict, identity and a shortened result, under 16 KiB."""
    envelope = operation.get("result")
    result = envelope.get("result") if isinstance(envelope, Mapping) else None
    shown = summary(operation)
    if not isinstance(result, Mapping):
        return shown
    listed = result.get("holes")
    if (
        operation.get("kind") == "inspect"
        or "axiom_audits" in result
        or "hole" in result
        or isinstance(listed, list)
    ):
        # Goals include their hypotheses. Keep them whole whenever they fit.
        candidate = {**shown, "result": result}
        if _fits(candidate):
            return candidate
    if operation.get("kind") == "inspect":
        return {
            **shown,
            "omitted": {f"result.{key}": _size(value) for key, value in result.items()},
            "hint": 'Request detail="full" to read the complete inspection.',
        }
    counts = _severities(result.get("diagnostics"))
    if counts:
        shown["counts"] = counts
    result, receipts = _without_receipts(operation, result)
    for text, entries in _LIMITS:
        omitted = dict(receipts)
        shortened = _shorten(result, "result", text, entries, omitted)
        candidate = {**shown, "result": shortened, **({"omitted": omitted} if omitted else {})}
        if _fits(candidate):
            return candidate
    # Still too large: keep only the result's own scalar fields, such as its status
    # and counts, its failure, and which part of the file it covers.
    scalars = {
        key: value
        for key, value in result.items()
        if _scalar(value)
        or (key in {"failure", "coverage", "counts"} and isinstance(value, Mapping))
    }
    left_out = {
        f"result.{key}": _size(value) for key, value in result.items() if key not in scalars
    }
    return {**shown, "result": scalars, "omitted": left_out}


def _without_receipts(
    operation: Mapping[str, Any], result: Mapping[str, Any]
) -> tuple[Mapping[str, Any], dict[str, int]]:
    """A verification of many theorems without the receipt of each, which would leave room
    for few of them, and how many it leaves out."""
    targets = result.get("targets")
    if operation.get("kind") != "verify_target" or not isinstance(targets, list):
        return result, {}
    rows = [
        {key: value for key, value in row.items() if key != "receipt"}
        if isinstance(row, Mapping)
        else row
        for row in targets
    ]
    left_out = sum(isinstance(row, Mapping) and "receipt" in row for row in targets)
    omitted = {"result.targets[].receipt": left_out} if left_out else {}
    return {**result, "targets": rows}, omitted


def _fits(candidate: Mapping[str, Any]) -> bool:
    return len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) <= _BUDGET_BYTES


def _scalar(value: Any) -> bool:
    return (
        value is None
        or isinstance(value, bool | int | float)
        or (isinstance(value, str) and len(value) <= 200)
    )


def _size(value: Any) -> int:
    return len(value) if isinstance(value, str | list | dict) else 1


def _rank(entry: Any) -> int:
    """Lower first: errors, trials that closed the goal, entries that failed or are unfinished.

    An attempt that ran out of time comes before one that failed: more time may help it.
    """
    if not isinstance(entry, Mapping):
        return 1
    if "timed_out" in entry:
        return -1
    if "severity" in entry:
        return 0 if entry["severity"] == "error" else 1
    if "outcome" in entry:
        return {"closed_proof": 0, "open_proof_state": 1}.get(str(entry["outcome"]), 2)
    if "state" in entry and "tactic" in entry:
        return {"closed": 0, "open": 1, "timed_out": 2}.get(str(entry["state"]), 3)
    if entry.get("unfinished") is True:
        return 0
    status = entry.get("status")
    return 0 if isinstance(status, str) and status not in ("ok", "verified") else 1


def _severities(diagnostics: Any) -> dict[str, int]:
    if not isinstance(diagnostics, list):
        return {}
    counts: dict[str, int] = {}
    for item in diagnostics:
        severity = item.get("severity") if isinstance(item, Mapping) else None
        if isinstance(severity, str):
            counts[severity] = counts.get(severity, 0) + 1
    return counts


def _shorten(value: Any, path: str, text: int, entries: int, omitted: dict[str, int]) -> Any:
    if isinstance(value, str):
        if len(value) <= text:
            return value
        omitted[path] = omitted.get(path, 0) + len(value) - text
        return value[:text] + "…"
    if isinstance(value, Mapping):
        return {
            key: _shorten(item, f"{path}.{key}", text, entries, omitted)
            for key, item in value.items()
        }
    if isinstance(value, list):
        original = len(value)
        # Failed rewrite guesses can drown out the accepted tactic or a timeout.
        # Keep an example with its diagnostic when every tactic failed.
        if path == "result.targets[].attempts":
            value = [
                item
                for item in value
                if not isinstance(item, Mapping) or item.get("status") != "error"
            ] or value[:1]
        # Diagnostics always lead with errors. Other lists keep their order unless
        # shortened, when what an agent acts on comes first.
        # Declarations are already in source order.
        if path.endswith("diagnostics") or (len(value) > entries and path != "result.declarations"):
            value = sorted(value, key=_rank)
        if path not in _UNCUT:
            value = value[:entries]
        if original > len(value):
            omitted[path] = omitted.get(path, 0) + original - len(value)
        nested = max(1, entries // 4)
        return [_shorten(item, f"{path}[]", text, nested, omitted) for item in value]
    return value
