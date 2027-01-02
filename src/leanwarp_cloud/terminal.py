"""Human-readable CLI results. The JSON report is the source of every verdict."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any

# Older responses and individual batch rows can carry only a code.
_ADVICE = {
    "authentication_required": "Sign in again with `leanwarp auth login`.",
    "leanwarp_key_scope_denied": "This key lacks permission. Ask the owner for access.",
    "revision_conflict": "The workspace changed. Run `leanwarp reconcile` before retrying.",
    "workspace_busy": "The workspace is busy. Let the current work finish and try again.",
    "operation_running": "An earlier operation is running. Let it finish and try again.",
    "operation_timeout": "The operation timed out. Split the work or raise --execution-timeout.",
    "timeout": "Lean ran out of time. Try a smaller check or increase --file-timeout.",
    "lean_crash": "Lean stopped unexpectedly. Inspect the latest edits before checking again.",
    "axioms": "The file uses disallowed axioms. Check every declaration, including examples.",
    "kernel": "The kernel rejected the proof. Check its dependencies and diagnostics.",
    "policy": "The proof violates verification policy. Check the reported declarations.",
    "target_mismatch": "The proof has a different type. Match the requested statement exactly.",
    "declaration_missing": "The declaration was not found. Check its fully qualified name.",
    "target_elaboration": "Lean could not read the target. Check its statement and context.",
    "candidate_elaboration": "Lean could not elaborate the candidate. Check its diagnostics.",
    "memory_limit": "Lean ran out of memory. Split the check or simplify the proof.",
    "resource_limit": "Lean reached a resource limit. Try checking a smaller file.",
    "time_limit": "Raise --execution-timeout (timeout_seconds in the API) or split the work.",
    "not_reported": "No result was received. Check `leanwarp status` before retrying.",
    "internal": "LeanWarp could not finish. Try again and report repeated failures.",
    "certification_incomplete": "Certification failed. Report it with `leanwarp feedback`.",
    "warning_as_error": "Warnings count as errors here. Fix the warnings and check again.",
    "incomplete_reading": "Lean stopped early. Check for #exit or a misplaced import.",
    "unchecked_packages": "Some imports could not be verified. Check their verification coverage.",
    "not_checked": "This entry was not checked. Run it again separately.",
    "infrastructure_failure": "The check could not finish. Read the failure before retrying.",
}


def _reason(code: str, message: object) -> str:
    words = code.replace("_", " ").replace(".", " ")
    if (
        isinstance(message, str)
        and message
        and message.lower().rstrip(".") not in (code, words, "request failed")
        and not message.startswith("request failed with HTTP ")
    ):
        return message
    return _ADVICE.get(code, f"{words.capitalize()}. Run `leanwarp doctor` to check the project.")


def _retry(code: object, retryable: object, retry_after: object = None) -> str:
    """The code, and whether the same request can succeed again, as the JSON says."""
    if not isinstance(retryable, bool):
        return ""
    if not retryable:
        return f" ({code}, not retryable)"
    timed = type(retry_after) in (int, float) and retry_after
    after = f" after {retry_after:g} seconds" if timed else ""
    return f" ({code}, retryable{after})"


#: The kinds whose success is a verdict on a proof; any other's only says that it ran.
_VERDICTS = frozenset({"check", "check_all", "check_files", "verify_target", "verify_batch"})


def _without_options(report: Mapping[str, Any], result: Mapping[str, Any]) -> Iterator[str]:
    """The lakefile options a check went without, which can change its verdict either way."""
    either = "Results can differ from `lake build` in either direction."
    if isinstance(names := report.get("lean_options_ignored"), list) and names:
        yield f"Checked without lakefile options: {', '.join(map(str, names))}. {either}"
    rows = [
        row
        for row in result.get("results") or ()
        if isinstance(row, Mapping) and row.get("lean_options_ignored")
    ]
    if rows:
        options = sorted({str(name) for row in rows for name in row["lean_options_ignored"]})
        yield (
            f"{len(rows)} file{'s' if len(rows) != 1 else ''} checked without lakefile options: "
            f"{', '.join(options)}. {either}"
        )


def _details(data: Mapping[str, Any], prefix: str = "") -> Iterator[str]:
    """Keep structured answers such as proof states, listings and suggested tactics readable."""
    for key, item in data.items():
        if item is None or key in {
            "raw",
            "timing",
            "base_sha256",
            "check_identity",
            "limits",
            "history_usage",
            "module_files",
            "built_files",
            "account_id",
            "owner_id",
        }:
            continue
        if key in ("error_code", "error") and isinstance(item, str):
            yield prefix + _reason(item, data.get("error_message") or data.get("message"))
            continue
        if key == "error_message" and data.get("error_code"):
            continue
        label = key.replace("_", " ").capitalize()
        if isinstance(item, Mapping):
            if item:
                yield f"{prefix}{label}"
                yield from _details(item, prefix + "  ")
        elif isinstance(item, list):
            yield f"{prefix}{label} ({len(item)})"
            for row in item:
                if isinstance(row, Mapping):
                    yield from _details(row, prefix + "  ")
                else:
                    yield f"{prefix}  {row}"
        else:
            value = ("yes" if item else "no") if isinstance(item, bool) else str(item)
            yield f"{prefix}{label}  {value}"


def _diagnostics(result: Mapping[str, Any]) -> Iterator[str]:
    for diagnostic in result.get("diagnostics") or ():
        if isinstance(diagnostic, dict):
            yield f"{diagnostic.get('severity', 'Lean')}  {diagnostic.get('message', '')}"
    failure = result.get("failure")
    if isinstance(failure, dict):
        kind = str(failure.get("kind", "failure"))
        yield _reason(kind, failure.get("message")) + _retry(
            kind, failure.get("retryable"), failure.get("retry_after")
        )
    elif result.get("status") in _ADVICE:
        yield _reason(result["status"], None)


def _theorems(result: Mapping[str, Any]) -> Iterator[str]:
    """How many of a verification's theorems are verified, and why each other is not.
    Those never reached are only counted, and running out of time is said once."""
    counts = result["counts"]
    left = [
        f", {counts[status]} {status.replace('_', ' ')}"
        for status in ("rejected", "not_checked")
        if counts.get(status)
    ]
    # A challenge refused as a whole lists none.
    if result["targets"]:
        yield f"{counts['verified']} of {counts['targets']} theorems verified{''.join(left)}"
    kinds = [(target.get("failure") or {}).get("kind") for target in result["targets"]]
    if "time_limit" in kinds:
        yield from _diagnostics(result["targets"][kinds.index("time_limit")])
    unreached = ("shared_failure", "stopped", "time_limit")
    for target, kind in zip(result["targets"], kinds, strict=True):
        if target.get("status") != "verified" and kind not in unreached:
            line = f", line {target['line']} of the challenge" if "line" in target else ""
            yield f"{target.get('declaration')}{line}  {target.get('status')}"
            yield from _diagnostics(target)
    if proved := result.get("proved_in_challenge"):
        yield f"Proved in the challenge: {', '.join(proved)}"


def _lines(report: dict[str, Any]) -> Iterator[str]:
    if isinstance(report.get("error"), str):
        yield _reason(report["error"], report.get("message")) + _retry(
            report["error"], report.get("retryable"), report.get("retry_after")
        )
        if report.get("usage"):
            yield report["usage"].rstrip()
    elif "summary" in report and "credit" in report:
        yield report["summary"]
    elif "file_count" in report:
        count = report["file_count"]
        yield f"{count} file{'s' if count != 1 else ''} to upload ({report['total_bytes']} bytes)"
        for file in report["files"]:
            yield f"  {file['path']}  {file['bytes']} bytes"
        yield from _details(
            {
                k: report[k]
                for k in ("deleted", "problems", "notes", "notices", "dependencies")
                if report.get(k)
            }
        )
    elif "success" in report and "kind" in report:
        envelope = report.get("result") or {}
        result = report if report["kind"] == "check_all" else envelope.get("result") or {}
        label = str(report["kind"]).replace("_", " ").capitalize()
        if result.get("strict") is False:
            label = f"Draft {label.lower()}"
        if report["success"] is None:
            yield f"{label} still running. Use `leanwarp wait` for the result."
        else:
            status = result.get("status")
            done = (
                "passed"
                if report["kind"] in _VERDICTS
                else f"ran ({status})"
                if isinstance(status, str) and status != "ok"
                else "ran"
            )
            verdict = done if report["success"] else "failed" if report["decided"] else "no verdict"
            yield f"{label} — {verdict}"
        if report.get("error_code"):
            yield _reason(report["error_code"], report.get("error_message")) + _retry(
                report["error_code"], report.get("retryable"), report.get("retry_after")
            )
        yield from _diagnostics(result)
        if report["kind"] in ("check_all", "check_files", "verify_batch") and "results" in result:
            counted = f"{result.get('passed', 0)} of {len(result['results'])} passed"
            if result.get("cached"):
                counted += f", {result['cached']} of them reused from earlier passes"
            if result.get("outside_build"):
                counted += (
                    f"; {result['outside_build']} files outside the build not checked "
                    "(--every-file checks them)"
                )
            yield counted
            for row in result["results"]:
                if row.get("status") != "ok" or row.get("diagnostics"):
                    yield f"{row.get('file') or row.get('custom_id', '')}  {row.get('status')}"
                    yield from _diagnostics(row)
        elif report["kind"] == "verify_target" and "counts" in result:
            yield from _theorems(result)
        elif result:
            yield from _details(
                {
                    k: v
                    for k, v in result.items()
                    if k not in ("diagnostics", "failure", "cached", "strict", "trusted_packages")
                    and (k != "status" or v != "ok")
                }
            )
        yield from _without_options(report, result)
        for field in ("trusted_libraries", "hint", "note", "stopped"):
            if report.get(field):
                yield report[field]
    else:
        # The session's notices are on stderr already.
        yield from _details({k: v for k, v in report.items() if k != "notices"})
        return
    if stop := report.get("money_stop"):
        yield stop["next"]
    if report.get("update_available"):
        yield "A LeanWarp update is available. Run `leanwarp update`."


def render(report: dict[str, Any]) -> str:
    # Source names and Lean diagnostics can contain terminal control characters.
    text = "\n".join(_lines(report))
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)
