"""CI is one command: --block, check --all, and connect --ephemeral with stop --delete."""

from __future__ import annotations

import json
import math
import queue
import re
import shutil
import sys
import threading
import time
import weakref
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from leanwarp_cloud import (
    LeanWarpCloud,
    LeanWarpTransportError,
    OperationOutcome,
    ProjectSession,
    SessionError,
    UsageError,
    check_cache,
    cli,
)
from leanwarp_cloud import session as session_module
from leanwarp_cloud import sources as sources_module
from leanwarp_cloud.check_cache import CheckCache
from leanwarp_cloud.errors import ProjectError

from .test_retries import Clock
from .test_session import BUSY, CHECK, Service, mock_cloud

TEST_KEY = f"lw_test_{'a' * 32}.{'s' * 43}"
# The counter of a check_files answer that each file status adds to.
COUNTED = {
    "ok": "passed",
    "error": "failed",
    "unchecked_packages": "unchecked_packages",
    "timeout": "timed_out",
    "infrastructure_failure": "infrastructure_failures",
    "not_checked": "not_checked",
}


def batch_answer(rows: list[dict[str, Any]], status: str | None = None) -> dict[str, Any]:
    """A check_files answer of these rows: by default failed when a file failed, else ok
    only when every file passed."""
    counts = dict.fromkeys(COUNTED.values(), 0)
    for row in rows:
        counts[COUNTED[row["status"]]] += 1
    if status is None:
        everything = counts["passed"] == len(rows)
        status = "failed" if counts["failed"] else "ok" if everything else "incomplete"
    return {"status": status, **counts, "results": rows}


class CIService(Service):
    """The fake service, with deletion, stopping and cancellation."""

    def __init__(self) -> None:
        super().__init__()
        self.deleted: list[str] = []
        self.cancelled: list[str] = []
        self.fail_batches: set[int] = set()
        self.batches = 0
        self.result_for = self._results

    def _results(self, body: dict[str, Any]) -> dict[str, Any]:
        if body["kind"] != "check_files":
            return {"status": "ok", "diagnostics": []}
        self.batches += 1
        files = body["payload"]["files"]
        return batch_answer(
            [{"file": name, "status": "error" if "Bad" in name else "ok"} for name in files]
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "DELETE":
            self.requests.append(request)
            self.deleted.append(path.rsplit("/", 1)[-1])
            return httpx.Response(204)
        if path.endswith("/stop"):
            self.requests.append(request)
            return httpx.Response(
                200, json={"workspace_id": "w", "state": "stopped", "generation": 1}
            )
        if path.endswith("/cancel"):
            self.requests.append(request)
            self.cancelled.append(path.split("/")[-2])
            self.pending_polls = 0
            self.operation = {**self.operation, "state": "cancelled"}
            return httpx.Response(200, json=self.operation)
        return super().handle(request)


@pytest.fixture
def project(tmp_path: Path, monkeypatch):
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.26.0\n")
    (tmp_path / "lake-manifest.json").write_text('{"version":"1.1.0","packages":[]}')
    (tmp_path / "Main.lean").write_text("theorem candidate : True := by trivial\n")
    service = CIService()

    def client(*, interface):
        return LeanWarpCloud(
            TEST_KEY,
            base_url="https://api.example",
            retries=0,
            transport=httpx.MockTransport(service.handle),
            interface=interface,
        )

    monkeypatch.setattr(cli, "load_client", client)
    return tmp_path, service


def run(root: Path, capsys, *arguments: str) -> tuple[int, dict[str, Any]]:
    code = cli.main(["--project", str(root), *arguments])
    return code, json.loads(capsys.readouterr().out.splitlines()[-1])


def test_terminal_and_json_share_results_and_exit_codes(project, monkeypatch, capsys):
    root, service = project
    run(root, capsys, "connect")
    args = ["--project", str(root), "check", "Main.lean"]
    service.result_for = lambda _: {
        "status": "rejected",
        "failure": {"kind": "axioms"},
        "diagnostics": [{"severity": "error", "message": "Lean says \x1b[31mno"}],
    }
    assert cli.main(args) == 1
    assert json.loads(capsys.readouterr().out)["success"] is False
    wait = ["--project", str(root), "wait"]
    assert cli.main(wait) == 1
    piped = capsys.readouterr().out
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    for forced in (["--json", *wait], [*wait, "--json"]):
        assert cli.main(forced) == 1 and capsys.readouterr().out == piped
    assert cli.main(wait) == 1
    shown = capsys.readouterr().out
    assert "failed" in shown and "disallowed axioms" in shown and "Lean says" in shown
    assert "\x1b" not in shown and "operation_id" not in shown
    with pytest.raises(SystemExit):
        cli.main(["check", "--json"])
    assert json.loads(capsys.readouterr().out)["error"] == "invalid_arguments"
    with pytest.raises(SystemExit):
        cli.main(["check"])
    assert capsys.readouterr().out.startswith("check takes")
    # A pass that trusted libraries gives this check again, re-checking them.
    trusted = {"packages": ["mathlib"], "message": "taken as built"}
    service.result_for = lambda _: {"status": "ok", "diagnostics": [], "trusted_packages": trusted}
    assert cli.main([*args, "--json"]) == 0
    said = json.loads(capsys.readouterr().out)["trusted_libraries"]
    command = f"--project {root} check --recheck-libraries Main.lean --json"
    assert said.endswith(f"`leanwarp {command}` re-checks them.")
    # A project folder named like the command is not the command.
    named = cli._recheck(["--project", "check", "check", "A.lean"], "check")
    assert named == "`leanwarp --project check check --recheck-libraries A.lean`"
    assert cli.main([*wait, "--json"]) == 0
    said = json.loads(capsys.readouterr().out)["trusted_libraries"]
    assert said.endswith("A check with `--recheck-libraries` re-checks them.")


def test_terminal_says_what_was_checked_and_whether_to_retry():
    from leanwarp_cloud.terminal import render

    def tool(kind: str, result: dict[str, Any], **report: Any) -> list[str]:
        shown = {"success": True, "decided": True, "kind": kind, "result": {"result": result}}
        return render({**shown, **report}).splitlines()

    # A trial or a rewrite that ran is no verdict on the proof.
    assert tool("try_tactics", {"results": []})[0] == "Try tactics — ran"
    rewrite = tool("have2lemma", {"status": "partial"}, lean_options_ignored=["doc.verso"])
    assert rewrite[0] == "Have2lemma — ran (partial)"
    assert rewrite[-1].startswith("Checked without lakefile options: doc.verso. Results can")
    failed = {"kind": "internal", "message": "Retry it if retryable is true.", "retryable": True}
    unfinished = {"status": "infrastructure_failure", "failure": failed}
    assert tool("check", unfinished, success=False, decided=False)[:2] == [
        "Check — no verdict",
        "Retry it if retryable is true. (internal, retryable)",
    ]
    rows = [{"file": "A.lean", "status": "ok", "lean_options_ignored": ["doc.verso"]}]
    whole = {"success": True, "decided": True, "kind": "check_all", "passed": 1, "cached": 1}
    assert render({**whole, "results": rows, "outside_build": 198}).splitlines()[1:] == [
        "1 of 1 passed, 1 of them reused from earlier passes; 198 files outside the build "
        "not checked (--every-file checks them)",
        "1 file checked without lakefile options: doc.verso. Results can differ from "
        "`lake build` in either direction.",
    ]
    # A pass that trusted libraries the environment built says which in one line, as
    # does a batch for all its passes; MCP's compact result keeps it.
    from leanwarp_cloud.compact import compact
    from leanwarp_cloud.outcome import reported

    trusted = {"packages": ["mathlib", "cslib"], "message": "taken as built"}
    passed = {"status": "ok", "diagnostics": [], "trusted_packages": trusted}
    line = (
        "Trusted as built, not re-checked: cslib, mathlib, libraries your environment built "
        "that the imports reach. A check with `recheck_libraries` re-checks them."
    )
    batch = {"status": "ok", "passed": 3, "failed": 0, "unchecked_packages": 0,
             "timed_out": 0, "infrastructure_failures": 0, "not_checked": 0,
             "results": [{"file": "A.lean", **passed}, {"file": "B.lean", **passed},
                         {"file": "C.lean", "status": "ok", "diagnostics": []}]}  # fmt: skip
    lifted = {"status": "extracted", "source_changed": False, "targets": [], "final_check": "ok",
              "strict_final_check": "ok", "trusted_packages": trusted}  # fmt: skip
    for kind, result in (("check", passed), ("check_files", batch), ("sorry2lemma", lifted)):
        envelope = {"operation_id": "o", "revision": 1, "generation": 1, "result": result}
        operation = {"operation_id": "o", "revision": 1, "state": "completed", "kind": kind,
                     "result": envelope}  # fmt: skip
        report = reported(operation)
        assert report["success"] is True and report["trusted_libraries"] == line
        assert compact(report)["trusted_libraries"] == line
        shown = render(report).splitlines()
        assert shown.count(line) == 1 and not any("Trusted packages" in row for row in shown)
    # A failure trusted nothing it could pass on.
    failed = {**passed, "status": "error"}
    envelope = {"operation_id": "o", "revision": 1, "generation": 1, "result": failed}
    operation = {"operation_id": "o", "revision": 1, "state": "completed", "kind": "check",
                 "result": envelope}  # fmt: skip
    assert "trusted_libraries" not in reported(operation)


def test_connect_and_a_check_of_changed_files_name_those_that_read_data_files(project, capsys):
    root, service = project
    (root / "Data.lean").write_text('def a := include_str "a.txt"\n')
    assert cli.main(["--project", str(root), "connect"]) == 0
    connected = capsys.readouterr()
    note = json.loads(connected.out)["note"]
    assert "(Data.lean)" in note and connected.err.count(f"leanwarp: {note}\n") == 1
    for command in (("check", "Main.lean"), ("check", "--all")):
        (root / "Data.lean").write_text(f'def a := include_str "a.txt" -- {command}\n')
        for said in (1, 0):
            submitted = len(service.requests)
            assert cli.main(["--project", str(root), *command]) == 0
            output = capsys.readouterr()
            assert len(service.requests) > submitted
            # Once the files are sent, they are no longer changed.
            assert output.err.count("leanwarp: 1 file(s) read a data file") == said
    (root / "Main.lean").write_text("theorem candidate : True := trivial\n")
    assert cli.main(["--project", str(root), "check", "Main.lean"]) == 0
    assert "data file" not in capsys.readouterr().err


def test_a_sync_that_sends_nothing_closes_the_connection_it_began(project, capsys, monkeypatch):
    root, service = project
    assert run(root, capsys, "connect")[0] == 0
    calls: list[str] = []
    monkeypatch.setattr(LeanWarpCloud, "_open_early", lambda self: calls.append("open"))
    monkeypatch.setattr(LeanWarpCloud, "_drop_early", lambda self: calls.append("drop"))
    with cli.load_client(interface="python") as cloud:
        session = ProjectSession(cloud, root)
        session.sync()
        calls.clear()
        sent = len(service.requests)
        session.sync()
    assert len(service.requests) == sent and calls == ["open", "drop"]


def test_cli_explains_unchanged_proof_without_changing_result(project, capsys):
    root, service = project
    run(root, capsys, "connect")
    result = {
        "status": "unchanged",
        "source_changed": False,
        "failed": 1,
        "targets": [{"status": "failed"}],
    }
    service.result_for = lambda _: result
    assert cli.main(["--project", str(root), "simplify-proofs", "Main.lean"]) == 0
    output = capsys.readouterr()
    assert "no shorter proof" in output.err
    shown = json.loads(output.out)
    assert shown["result"]["result"] == result and "hint" not in shown
    result["operation_timed_out"] = True
    assert cli.main(["--project", str(root), "simplify-proofs", "Main.lean"]) == 0
    output = capsys.readouterr()
    assert "time limit" in output.err and "no shorter proof" not in output.err
    assert json.loads(output.out)["result"]["result"] == result


def test_cli_rewrite_out_of_time_before_any_target_is_no_verdict(project, capsys):
    root, service = project
    run(root, capsys, "connect")
    # Every target listed, none tried: the time ran out first.
    result = {
        "status": "failed",
        "source_changed": False,
        "extracted": 0,
        "skipped": 2,
        "targets": [{"status": "skipped"}, {"status": "skipped"}],
        "operation_timed_out": True,
    }
    service.result_for = lambda _: result
    assert cli.main(["--project", str(root), "have2lemma", "Main.lean", "--max", "2"]) == 4
    shown = json.loads(capsys.readouterr().out)
    assert (shown["success"], shown["decided"]) == (False, False)
    assert "--execution-timeout" in shown["hint"]
    # One check of the whole file took too long: no target was found.
    result.update(targets=[], skipped=0, timed_out="file", operation_timed_out=False)
    assert cli.main(["--project", str(root), "sorry2lemma", "Main.lean"]) == 4
    assert "split the file" in json.loads(capsys.readouterr().out)["hint"]


def test_cli_declarations_and_status_show_source_order(project, capsys):
    root, service = project
    run(root, capsys, "connect")
    rows = [{"name": "a", "start_line": 2}, {"name": "z", "start_line": 1}]
    service.result_for = lambda _: {"status": "ok", "declarations": rows}
    _, listed = run(root, capsys, "declarations", "Main.lean")
    _, status = run(root, capsys, "status")
    for operation in (listed, status["operation"]):
        assert operation["result"]["result"]["declarations"] == rows[::-1]


# --block


def test_block_waits_past_the_inline_limit_until_the_operation_ends(project, capsys):
    root, service = project
    assert run(root, capsys, "connect")[0] == 0
    for polls in (1, 3):
        service.requests.clear()
        service.pending_polls = polls
        code, result = run(root, capsys, "check", "Main.lean", "--block")
        assert result["state"] == "completed" and code == 0
        sends = [r for r in service.requests if r.method == "POST"]
        assert len(sends) == 1 and sends[0].url.params["wait_seconds"] == "3.000"
        reads = [r for r in service.requests if "/operations/" in r.url.path]
        assert bool(reads) == (polls > 1)
        assert all(r.url.path.endswith("/" + result["operation_id"]) for r in reads)


@pytest.mark.parametrize(
    ("early", "answer", "said"),
    [("on", "stopped", True), ("on", "starting", False), ("off", "stopped", False)],
)
def test_connect_says_when_the_first_command_starts_the_worker(
    project, capsys, monkeypatch, early, answer, said
):
    root, service = project
    monkeypatch.delenv("CI")
    monkeypatch.setenv("LEANWARP_EARLY_START", early)
    handle = service.handle
    stopped = {"state": "stopped", "updated_at": "2026-12-04T00:00:00Z"}

    def start(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/workspaces/w/start"):
            # LeanWarp declines a start when few workers can start at once.
            return httpx.Response(202, json={"workspace_id": "w", "state": answer})
        response = handle(request)
        if path.endswith(("/workspaces", "/workspaces/w")) and response.is_success:
            return httpx.Response(response.status_code, json={**response.json(), **stopped})
        return response

    monkeypatch.setattr(service, "handle", start)
    code = cli.main(["--project", str(root), "connect"])
    output = capsys.readouterr()
    connected = json.loads(output.out.splitlines()[-1])
    assert (code, connected["state"]) == (0, answer if early == "on" else "stopped")
    assert ("your first command starts it" in output.err) is said


def test_queue_progress_identifies_a_start_at_connect_only(project, capsys, monkeypatch):
    root, service = project
    run(root, capsys, "connect")
    submit = service._submit
    # Startup stages are optional. A worker may report only setup.
    timing = {"queued_ms": 36601, "isolation_ms": 16220}

    def started(body):
        return {**submit(body), "execution": {"worker": "started"}, "timing": timing}

    monkeypatch.setattr(service, "_submit", started)
    for target in ("Main.lean", "--all"):
        assert cli.main(["--project", str(root), "check", target]) == 0
        output = capsys.readouterr()
        assert "queue time includes worker startup" in output.err
        assert json.loads(output.out)["success"]
    timing.update(create_ms=0, ready_ms=16000)
    assert cli.main(["--project", str(root), "check", "Main.lean"]) == 0
    assert "worker startup" not in capsys.readouterr().err


def test_block_gives_up_at_the_execution_timeout_and_reports_it_running(
    project, capsys, monkeypatch
):
    root, service = project
    monkeypatch.setattr(session_module, "_BLOCK_GRACE_SECONDS", 0.5)
    run(root, capsys, "connect")
    service.pending_polls = 1_000_000
    handle = service.handle

    def ran(request: httpx.Request) -> httpx.Response:
        response = handle(request)
        if request.method != "GET" or "/operations/" not in request.url.path:
            return response
        # Restarted twice so far, as LeanWarp says of a running operation.
        execution = {"restarts": ["release", "worker_lost"], "elapsed_ms": 900}
        return httpx.Response(200, json={**response.json(), "execution": execution})

    monkeypatch.setattr(service, "handle", ran)
    code, result = run(root, capsys, "check", "Main.lean", "--block", "--execution-timeout", "1")
    assert code == 3 and result["running"] is True and result["operation_id"]
    # As last read, not as submitted, with how far it ran.
    assert result["state"] == "queued" and result["restarts"] == ["release", "worker_lost"]
    assert result["elapsed_ms"] == 900 and result["message"] == (
        "the operation is still running, started again twice (a LeanWarp update moved it, "
        "then its worker stopped responding), 1 s of its time limit used; run `leanwarp "
        "wait` again"
    )
    body = json.loads(next(r.content for r in reversed(service.requests) if r.method == "POST"))
    assert body["timeout_seconds"] == 1


def waits(monkeypatch) -> list[float]:
    """How long each wait for an operation was allowed."""
    allowed: list[float] = []
    real = LeanWarpCloud.wait

    def wait(self, operation_id: str, *, timeout: float = 300, **options: Any):
        allowed.append(timeout)
        return real(self, operation_id, timeout=timeout, **options)

    monkeypatch.setattr(LeanWarpCloud, "wait", wait)
    return allowed


def test_wait_block_waits_for_the_latest_operation(project, capsys, monkeypatch):
    root, service = project
    run(root, capsys, "connect")
    service.pending_polls = 1_000_000
    assert run(root, capsys, "check", "Main.lean", "--wait", "0")[0] == 3
    service.pending_polls = 3
    allowed = waits(monkeypatch)
    code, result = run(root, capsys, "wait", "--block")
    assert code == 0 and result["state"] == "completed"
    # As long as a strict check may take, the longest limit, unless told less.
    assert allowed == [1800 + 300]


@pytest.mark.parametrize(
    ("arguments", "limit"),
    [
        (("check", "Main.lean", "--block"), 1800),
        (("check", "Main.lean", "--block", "--execution-timeout", "60"), 60),
        (("check", "Main.lean", "--block", "--draft"), 600),
        (("check-files", "Main.lean", "--block"), 1800),
        (("check-files", "Main.lean", "--block", "--draft"), None),
        (("verify-batch", "codes.jsonl", "--block"), 1800),
        (("verify-batch", "codes.jsonl", "--block", "--draft"), None),
        (("check", "--all"), 1800),
        (("check", "--all", "--draft"), None),
        (("holes", "Main.lean", "--block"), None),
    ],
)
def test_a_strict_check_asks_for_the_longest_limit_and_waits_for_it(
    project, capsys, monkeypatch, arguments, limit
):
    root, service = project
    (root / "codes.jsonl").write_text('{"custom_id": "a", "proof": "example : True := ⟨⟩"}\n')
    monkeypatch.chdir(root)
    run(root, capsys, "connect")
    service.pending_polls = 2
    # One wait for the whole bound, not `check --all`'s notes every few minutes.
    monkeypatch.setattr(session_module, "_RUNNING_NOTE_SECONDS", float("inf"))
    allowed = waits(monkeypatch)
    run(root, capsys, *arguments)
    body = json.loads(next(r.content for r in reversed(service.requests) if r.method == "POST"))
    assert body.get("timeout_seconds") == limit
    # Without one, the service's default for the kind, at most 600 seconds.
    assert allowed == pytest.approx([(limit or 600) + 300], abs=1)


@pytest.mark.parametrize(
    "arguments",
    [
        ("check", "Main.lean", "--block", "--wait", "5"),
        ("wait", "--block", "--timeout", "5"),
        ("wait", "--execution-timeout", "5"),
        ("check",),
        ("check", "Main.lean", "--all"),
        ("check", "--all", "--wait", "5"),
        ("check", "Main.lean", "--through", "edit"),
        ("check", "--all", "--draft", "--recheck-libraries"),
        ("check-files", "Main.lean", "--draft", "--recheck-libraries"),
    ],
)
def test_contradictory_waits_are_refused_before_anything_is_sent(project, capsys, arguments):
    root, service = project
    with pytest.raises(SystemExit) as exited:
        cli.main(["--project", str(root), *arguments])
    assert exited.value.code == 2
    assert json.loads(capsys.readouterr().out)["error"] == "invalid_arguments"
    assert service.requests == []


# check --all


def many_files(root: Path, count: int, bad: tuple[int, ...] = ()) -> None:
    (root / "Main.lean").unlink()
    for number in range(count):
        name = f"Bad{number:03}" if number in bad else f"F{number:03}"
        (root / f"{name}.lean").write_text(f"theorem t{number} : True := trivial\n")


def sent_batches(service: CIService) -> list[list[str]]:
    return [
        json.loads(r.content)["payload"]["files"]
        for r in service.requests
        if r.method == "POST" and r.url.path.endswith(("/run", "/operations"))
    ]


def test_stop_wait_is_separate_from_operation_time_and_survives_polling(project, monkeypatch):
    root, service = project
    Clock(monkeypatch)
    monkeypatch.setattr("leanwarp_cloud.client.random.uniform", lambda *_: 0.0)
    service.timing = {"total_ms": 42}

    def busy(reason: str) -> httpx.Response:
        return httpx.Response(
            503, headers={"Retry-After": "2"}, json={"error": {**BUSY, "reason": reason}}
        )

    with mock_cloud(service.handle, retries=4) as cloud:
        session = ProjectSession(cloud, root)
        session.connect()
        # The first refusal drops the hold immediately. Only two sleeps are for a stop.
        service.faults = [
            busy("worker_stopping"),
            busy("worker_stopping"),
            busy("worker_starting"),
            busy("worker_stopping"),
        ]
        service.pending_polls = 1
        result = session.submit_and_wait("check", CHECK, wait_seconds=12)
        assert result["state"] == "completed"
        assert result["timing"] == {"total_ms": 42, "stop_wait_ms": 4000}
        assert ProjectSession(cloud, root).wait()["timing"] == result["timing"]
        assert service.operation["timing"] == {"total_ms": 42}

        # No changed files: a direct submission has no enclosing run receipt.
        service.faults = [busy("worker_stopping")]
        assert session.submit("check", CHECK)["timing"] == {"total_ms": 42, "stop_wait_ms": 2000}
        assert session.submit("check", CHECK)["timing"] == {"total_ms": 42}

        # check --all syncs before submitting a batch. Only its report includes that wait.
        (root / "Main.lean").write_text("example : True := by trivial\n")
        service.faults = [busy("worker_stopping")]
        report = session.check_all(cache=False)
        assert report["timing"] == {"total_ms": 42, "stop_wait_ms": 2000}
        assert report["operations"][0]["timing"] == {"total_ms": 42}

    # A stop outlasts MCP's transport retry window, within the tool's wait.
    with mock_cloud(service.handle, interface="mcp") as cloud:
        session = ProjectSession(cloud, root)
        service.faults = [busy("worker_stopping") for _ in range(10)]
        result = session.submit_and_wait("check", CHECK, wait_seconds=20)
        assert result["timing"]["stop_wait_ms"] == 18000 and result["state"] == "completed"

        # A short result wait must not cut the normal submission retries short.
        for wait in (0, 5):
            service.faults = [busy("worker_stopping") for _ in range(5)]
            result = session.submit_and_wait("check", CHECK, wait_seconds=wait)
            assert result["state"] == "completed"
            assert result["timing"]["stop_wait_ms"] == (10000 if wait == 0 else 8000)

        # Only the CLI default gives the result the entire wait after the stop.
        waits = []
        monkeypatch.setattr(
            cloud, "wait", lambda _, timeout: waits.append(timeout) or service._completion
        )
        for default in (False, True):
            service.pending_polls = 1
            service.faults = [busy("worker_stopping") for _ in range(4)]
            session.submit_and_wait("check", CHECK, wait_seconds=10, _exclude_stop=default)
        assert waits == [4, 10]


def test_check_all_splits_the_project_into_batches_and_combines_them(project, capsys, monkeypatch):
    root, service = project
    many_files(root, 130)
    service.check_identity = "same"
    service.timing = {"total_ms": 9, "run_ms": 7, "local_imports_ms": 2, "create_ms": 1}
    run(root, capsys, "connect")
    answer = service.result_for

    now = 0
    monkeypatch.setattr(check_cache, "monotonic", lambda: now)

    def after_batch(body):
        nonlocal now
        # Inspect the durable record while the next batch is in progress.
        # The first batch is fast, the second takes a minute.
        if service.batches == 1:
            now += 60
        with CheckCache(root / ".leanwarp") as record:
            assert len(record.read()) == service.batches * 64
        return answer(body)

    service.result_for = after_batch
    code, report = run(root, capsys, "check", "--all")
    assert code == 0 and report["success"] is True
    batches = sent_batches(service)
    assert [len(batch) for batch in batches] == [64, 64, 2]
    assert sorted(name for batch in batches for name in batch) == sorted(
        f"F{n:03}.lean" for n in range(130)
    )
    assert (report["files"], report["passed"], report["failed"]) == (130, 130, 0)
    assert len(report["results"]) == 130 and len(report["operations"]) == 3
    with CheckCache(root / ".leanwarp") as record:
        assert len(record.read()) == 130
    assert all("result" not in operation for operation in report["operations"])
    # The whole run's time and where it went, and each batch's, as the service gave it.
    assert report["timing"] == {"total_ms": 27, "run_ms": 21, "local_imports_ms": 6}
    assert [operation["timing"] for operation in report["operations"]] == [service.timing] * 3


@pytest.mark.parametrize("edit", [None, "between", "during", "elsewhere", "before_retry"])
def test_check_all_reads_the_project_once_and_stops_on_an_edit(project, capsys, monkeypatch, edit):
    root, service = project
    many_files(root, 130)
    run(root, capsys, "connect")
    # Every file is older than a timestamp can trail a write: its status is enough.
    monkeypatch.setattr(sources_module, "_TIMESTAMP_STEP_NS", 0)
    reads: list[str] = []
    read = sources_module._read

    def counted(relative: str, *rest: Any) -> Any:
        reads.append(relative)
        return read(relative, *rest)

    monkeypatch.setattr(sources_module, "_read", counted)
    answer = service.result_for

    def edited_after_the_first(body: dict[str, Any]) -> dict[str, Any]:
        first = service.batches == 0
        if edit == "between" and first:
            (root / "F007.lean").write_text("theorem t7 : True := by trivial\n")
        if edit == "elsewhere" and first:
            # Another checkout syncs the workspace before the next batch.
            service.reject = True
        if edit == "before_retry" and service.batches == 2:
            (root / "F129.lean").write_text("theorem t129 : True := by trivial\n")
        result = answer(body)
        if edit is not None and first:
            # A file whose own failure is retryable, waiting for its second look.
            failure = {"kind": "memory_limit", "retryable": True}
            result["results"][3] = {"file": "F003.lean", "status": "infrastructure_failure"}
            result["results"][3]["failure"] = failure
            result.update(status="incomplete", passed=63, infrastructure_failures=1)
        return result

    service.result_for = edited_after_the_first
    walk = sources_module._walk
    edited: list[str] = []

    def edited_once_looked_at(*args: Any) -> Any:
        # Before the second batch, just after a pass looks at a file of that batch.
        for item in walk(*args):
            yield item
            if (edit, service.batches, item[0], edited) == ("during", 1, "F064.lean", []):
                edited.append(item[0])
                (root / "F064.lean").write_text("theorem t64 : True := by trivial\n")

    monkeypatch.setattr(sources_module, "_walk", edited_once_looked_at)
    code, report = run(root, capsys, "check", "--all")
    if edit is None:
        # One scan for three batches: the later ones only look at each file's status.
        assert code == 0 and report["passed"] == 130 and len(reads) == 130
    else:
        # Only the changed file is read again, and the rest of the run stops, saying
        # why, what it left and what to do.
        left = "" if edit == "before_retry" else "66 file(s) were not checked, and "
        assert (report["passed"], report["not_checked"]) == (
            (129, 0) if edit == "before_retry" else (63, 66)
        )
        assert report["stopped"] == (
            f"a project file changed since this check began, so it checked no more "
            f"batches: {left}F003.lean still waits to be checked again alone. Run "
            "`leanwarp check --all` again without editing this folder meanwhile"
        )
        # Every file has its row: those never sent say so, and why.
        unsent = [row for row in report["results"] if row["status"] == "not_checked"]
        assert len(report["results"]) == 130 and len(unsent) == report["not_checked"]
        assert all(
            row["failure"]
            == {
                "kind": "not_reported",
                "retryable": True,
                "message": "This run stopped before it sent this file; `stopped` says why.",
            }
            for row in unsent
        )
        if edit != "elsewhere":
            changed = {"between": "F007.lean", "during": "F064.lean"}.get(edit, "F129.lean")
            assert len(reads) > 130 and set(reads[130:]) == {changed}


def test_check_all_reads_a_just_written_file_again_only_until_it_is_settled(
    project, capsys, monkeypatch
):
    root, service = project
    many_files(root, 130)
    run(root, capsys, "connect")
    # A clock that starts as the first file was written, however long the rest took,
    # and at each batch is a minute past the last: the first rescans read them again,
    # as their timestamps could hide a write, and find them the same.
    written = [
        max(status.st_mtime_ns, status.st_ctime_ns)
        for status in (path.stat() for path in root.glob("*.lean"))
    ]
    clock = [min(written)]
    monkeypatch.setattr(sources_module, "time", SimpleNamespace(time_ns=lambda: clock[0]))
    reads: list[str] = []
    read = sources_module._read

    def counted(relative: str, *rest: Any) -> Any:
        reads.append(relative)
        return read(relative, *rest)

    monkeypatch.setattr(sources_module, "_read", counted)
    answer = service.result_for
    before: list[int] = []

    def later(body: dict[str, Any]) -> dict[str, Any]:
        before.append(len(reads))
        clock[0] = max(clock[0], *written) + 60 * 10**9
        return answer(body)

    service.result_for = later
    code, report = run(root, capsys, "check", "--all")
    assert code == 0 and report["passed"] == 130
    # A scan and the first reuse, each in two passes that read them all; the next
    # reuse's first pass, its files a minute older; then nothing more.
    assert before == [520, 650, 650]


def test_check_all_fails_when_any_file_fails(project, capsys):
    root, service = project
    many_files(root, 70, bad=(66,))
    run(root, capsys, "connect")
    code, report = run(root, capsys, "check", "--all", "--draft", "--file-timeout", "90")
    assert code == 1 and report["success"] is False and report["strict"] is False
    assert report["failed"] == 1 and report["passed"] == 69
    # Each file of every batch has the time asked for.
    assert [
        json.loads(r.content)["payload"]["timeout"]
        for r in service.requests
        if r.method == "POST" and r.url.path.endswith(("/run", "/operations"))
    ] == [90, 90]


def test_check_all_counts_a_failed_operation_as_not_checked(project, capsys):
    root, service = project
    many_files(root, 70)
    run(root, capsys, "connect")
    plain = service._results

    def first_fails(body: dict[str, Any]) -> dict[str, Any]:
        result = plain(body)
        return {"status": "error"} if service.batches == 1 else result

    service.result_for = first_fails
    code, report = run(root, capsys, "check", "--all")
    # Nothing was refused, but 64 files were left without a verdict.
    assert code == 4 and report["not_checked"] == 64 and report["passed"] == 6
    assert (report["status"], report["success"], report["decided"]) == (
        "incomplete",
        False,
        False,
    )


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_counts",
        "wrong_status",
        "wrong_file",
        "duplicate_file",
        "missing_file",
        "invalid_entry",
        "invalid_status",
    ],
)
def test_check_all_does_not_accept_inconsistent_batch_results(project, capsys, fault):
    root, service = project
    many_files(root, 70)
    run(root, capsys, "connect")
    plain = service._results

    def inconsistent(body):
        result = plain(body)
        if service.batches != 1:
            return result
        if fault == "wrong_counts":
            result["results"][0]["status"] = "error"
        elif fault == "wrong_status":
            result["status"] = "incomplete"
        elif fault == "wrong_file":
            result["results"][0]["file"] = "Other.lean"
        elif fault == "duplicate_file":
            result["results"][0]["file"] = result["results"][1]["file"]
        elif fault == "missing_file":
            del result["results"][0]["file"]
        elif fault == "invalid_entry":
            result["results"][0] = None
        elif fault == "invalid_status":
            result["results"][0]["status"] = ["ok"]
        return result

    service.result_for = inconsistent
    code, report = run(root, capsys, "check", "--all")
    assert code == 4
    assert (report["status"], report["success"], report["decided"]) == ("incomplete", False, False)
    assert report["passed"] == 6 and report["not_checked"] == 64
    # Each file of the batch that does not count has a row saying so.
    rows = {entry["file"]: entry for entry in report["results"]}
    assert len(rows) == 70
    assert {name for name, row in rows.items() if row["status"] == "ok"} == {
        f"F{n:03}.lean" for n in range(64, 70)
    }
    assert {row["failure"]["kind"] for row in rows.values() if row["status"] == "not_checked"} == {
        "not_reported"
    }


@pytest.mark.parametrize("ending", [None, "outlived", "capped"])
def test_check_all_preserves_valid_partial_results_in_any_order(
    project, capsys, monkeypatch, ending
):
    root, service = project
    service.check_identity = "same"
    many_files(root, 70)
    run(root, capsys, "connect")
    plain, submitted = service._results, service._submit
    # Capped, two files time out among the others, and the cap stops the second's check
    # alone, after the first's.
    timeouts = 2 if ending == "capped" else 1

    def partial(body):
        result = plain(body)
        if service.batches == 1:
            result.update(status="incomplete", passed=64 - timeouts, timed_out=timeouts)
            for row in result["results"][:timeouts]:
                row["status"] = "timeout"
        if service.batches == 3 and ending == "capped":
            # F000.lean's look alone gives no verdict: its timeout stands, the look done.
            result.update(status="incomplete", passed=0, infrastructure_failures=1)
            result["results"][0]["status"] = "infrastructure_failure"
        if service.batches == 3 and ending == "outlived":
            # The check alone outlives the run's wait.
            service.pending_polls = 1_000_000
        result["results"].reverse()
        return result

    def capped(body: dict[str, Any]) -> dict[str, Any]:
        operation = submitted(body)
        if ending == "capped" and service.batches == 4:
            operation.update(state="failed", error_code="leanwarp_budget_exceeded", result=None)
        return operation

    service.result_for, service._submit = partial, capped
    if ending == "capped":
        code, report = run(root, capsys, "check", "--all")
        # F000.lean had its look alone; F001.lean's, which the cap stopped, is what is left.
        assert service.batches == 4 and report["stopped"].startswith("leanwarp_budget_exceeded")
        assert (
            "Finished: 69 file(s), each with its row in `results`. Left: 1, 1 of them to "
            "check again alone; run" in report["stopped"]
        )
        assert (report["passed"], report["timed_out"]) == (68, 2)
        return
    if ending == "outlived":
        monkeypatch.setattr(session_module, "_BLOCK_GRACE_SECONDS", 0.5)
        code, report = run(root, capsys, "check", "--all", "--execution-timeout", "1")
        # Its row says the check runs, for `wait` to collect, and counts it unchecked.
        assert code == 3 and report["running"] == report["operations"][2]["operation_id"]
        assert (report["passed"], report["timed_out"], report["not_checked"]) == (69, 0, 1)
        (row,) = [entry for entry in report["results"] if entry["status"] != "ok"]
        assert (row["file"], row["failure"]["kind"]) == ("F000.lean", "not_reported")
        assert not row["failure"]["retryable"] and report["running"] in row["failure"]["message"]
        assert row["previous_attempts"] == [
            {
                "operation_id": report["operations"][0]["operation_id"],
                "status": "timeout",
                "reason": "timeout",
            }
        ]
        return
    code, report = run(root, capsys, "check", "--all")
    # The file that timed out among the others is checked again alone, and passes.
    assert code == 0 and report["success"] is True and service.batches == 3
    assert (report["passed"], report["timed_out"], report["not_checked"]) == (70, 0, 0)
    assert len(report["results"]) == 70 and len(report["operations"]) == 3
    (retried,) = [entry for entry in report["results"] if entry.get("rechecked")]
    assert (retried["file"], retried["status"]) == ("F000.lean", "ok")
    assert retried["previous_attempts"] == [
        {
            "operation_id": report["operations"][0]["operation_id"],
            "status": "timeout",
            "reason": "timeout",
        }
    ]
    # Retry history is local to this run, even for an eligible cached pass.
    cached = run(root, capsys, "check", "--all")[1]["results"][0]
    assert cached["cached"] and "previous_attempts" not in cached


def test_cutoff_then_memory_retry_announces_each_before_submission(project, capsys):
    root, service = project
    many_files(root, 3)
    run(root, capsys, "connect")
    notes = []

    def batch(body):
        notes.append(capsys.readouterr().err)
        result = timed({}, 1 if len(notes) == 1 else 3)(body)
        if len(notes) == 2:
            result.update(status="incomplete", passed=1, infrastructure_failures=1)
            result["results"][0].update(
                status="infrastructure_failure", failure={"kind": "memory_limit", "retryable": True}
            )
        return result

    service.result_for = batch
    code, report = run(root, capsys, "check", "--all")
    assert code == 0 and report["passed"] == 3 and len(notes) == 3
    assert "retrying F001.lean, F002.lean (time_limit)" in notes[1]
    assert "retrying F001.lean (memory_limit)" in notes[2]
    assert report["results"][1]["previous_attempts"] == [
        {
            "operation_id": report["operations"][0]["operation_id"],
            "status": "not_checked",
            "reason": "time_limit",
        },
        {
            "operation_id": report["operations"][1]["operation_id"],
            "status": "infrastructure_failure",
            "reason": "memory_limit",
        },
    ]


@pytest.mark.parametrize("every_file", [False, True])
def test_check_all_tries_retryable_failures_again_and_tells_its_progress(
    project, capsys, every_file
):
    root, service = project
    many_files(root, 5)
    (root / "lakefile.toml").write_text('name = "p"\n')
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"p","packages":[]}')
    (root / "run-it.lean").write_text("def main := 4\n")
    run(root, capsys, "connect")
    capsys.readouterr()
    memory = {"kind": "memory_limit", "retryable": True}
    first = {
        # Retryable: a larger worker may pass it.
        "F000.lean": ("infrastructure_failure", memory),
        # Not retryable: running it again cannot succeed.
        "F001.lean": (
            "infrastructure_failure",
            {"kind": "missing_lake_input" if every_file else "internal", "retryable": False},
        ),
        # Out of its own time beside the others, and alone too.
        "F002.lean": ("timeout", None),
        # Retryable, and alone at the largest worker: no further try can succeed.
        "F003.lean": ("infrastructure_failure", memory),
        "F004.lean": ("not_checked", None),
    }
    alone = {
        "F000.lean": ("ok", None),
        "F002.lean": ("timeout", None),
        "F003.lean": ("infrastructure_failure", {**memory, "retryable": False}),
    }

    def batch(body: dict[str, Any]) -> dict[str, Any]:
        if body["kind"] != "check_files":
            return {"status": "ok", "diagnostics": []}
        files = body["payload"]["files"]
        rows = []
        for name in files:
            status, failure = (alone if len(files) == 1 else first)[name]
            rows.append(
                {"file": name, "status": status, **({"failure": failure} if failure else {})}
            )
        return batch_answer(rows)

    service.result_for = batch
    flags = ["--every-file"] if every_file else []
    code = cli.main(["--project", str(root), "check", "--all", *flags])
    output = capsys.readouterr()
    report = json.loads(output.out)
    everything = ["F000.lean", "F001.lean", "F002.lean", "F003.lean", "F004.lean"]
    # Each retryable failure and the shared timeout are sent again alone, once.
    assert sent_batches(service) == [everything, ["F000.lean"], ["F002.lean"], ["F003.lean"]]
    rows = {row["file"]: row for row in report["results"]}
    assert rows["F000.lean"]["rechecked"] and rows["F000.lean"]["status"] == "ok"
    assert rows["F000.lean"]["previous_attempts"] == [
        {
            "operation_id": report["operations"][0]["operation_id"],
            "status": "infrastructure_failure",
            "reason": "memory_limit",
        }
    ]
    assert rows["F001.lean"]["status"] == "infrastructure_failure"
    assert "rechecked" not in rows["F001.lean"]
    # The second try's own answer: no further try can succeed.
    assert rows["F003.lean"]["rechecked"] and not rows["F003.lean"]["failure"]["retryable"]
    assert (report["passed"], report["infrastructure_failures"], report["timed_out"]) == (1, 2, 1)
    assert code == 4
    # A timeout that stood names the longer file time to try.
    assert "--file-timeout 300" in report["hint"]
    # One line on stderr after each operation, a second try with no verdict too;
    # stdout keeps the one JSON result.
    lines = output.err.splitlines()
    assert lines[1::2] == [
        "leanwarp: retrying F000.lean (memory_limit)",
        "leanwarp: retrying F002.lean (timeout)",
        "leanwarp: retrying F003.lean (memory_limit)",
    ]
    assert lines[::2] == [
        "leanwarp: 6 of 6 files done: 0 passed, 0 failed, 1 skipped, 5 incomplete",
        *3 * ["leanwarp: 6 of 6 files done: 1 passed, 0 failed, 1 skipped, 4 incomplete"],
    ]
    # At the most a file can have, a longer time is not offered.
    report = run(root, capsys, "check", "--all", "--file-timeout", "300")[1]
    assert "the most a file can have" in report["hint"]
    assert "--file-timeout" not in report["hint"]


def timed(costs: dict[str, int], limit: int):
    """A batch's answer when its files run in order, each for its cost, until its time
    limit cuts the rest off."""

    def batch(body: dict[str, Any]) -> dict[str, Any]:
        if body["kind"] != "check_files":
            return {"status": "ok", "diagnostics": []}
        used, rows = 0, []
        for name in body["payload"]["files"]:
            used += costs.get(name, 1)
            rows.append(
                {"file": name, "status": "ok"}
                if used <= limit
                else {
                    "file": name,
                    "status": "not_checked",
                    "failure": {"kind": "time_limit", "retryable": True},
                }
            )
        return batch_answer(rows)

    return batch


@pytest.mark.parametrize("stop", [None, "cap", "cancelled", "running", "interrupted"])
def test_check_all_sends_the_files_a_time_limit_cut_off_again(project, capsys, monkeypatch, stop):
    """A batch's time limit cut off 47 of 64 files: they go again as one batch, and
    in smaller ones each time they are cut off again. Each file is counted once."""
    root, service = project
    many_files(root, 70)
    run(root, capsys, "connect")
    answer = timed({}, 17)
    submitted = service._submit

    def answered(body: dict[str, Any]) -> dict[str, Any]:
        if stop in ("running", "interrupted") and len(body["payload"]["files"]) == 47:
            # The first batch sent again outlives the run's wait, or Ctrl-C ends it.
            service.pending_polls = 1_000_000
        result = answer(body)
        if stop == "cancelled":
            # A file that ran out of its own time beside the others, for a second look.
            result["results"][0] = {"file": "F000.lean", "status": "timeout"}
            result.update(passed=16, timed_out=1, status="incomplete")
        return result

    def capped(body: dict[str, Any]) -> dict[str, Any]:
        operation = submitted(body)
        if stop == "cap" and len(body["payload"]["files"]) == 47:
            # The spending cap stops the first batch sent again, keeping its rows.
            operation.update(state="failed", error_code="leanwarp_budget_exceeded")
        if stop == "cancelled":
            # Cancelled from another terminal, the first batch keeps its rows.
            operation.update(state="cancelled")
        return operation

    if stop == "interrupted":
        waiting_for = LeanWarpCloud.wait

        def interrupted(self: LeanWarpCloud, *args: Any, **kwargs: Any) -> Any:
            if service.pending_polls:
                raise KeyboardInterrupt
            return waiting_for(self, *args, **kwargs)

        monkeypatch.setattr(LeanWarpCloud, "wait", interrupted)
    service.result_for = answered

    service._submit = capped
    waiting: tuple[str, ...] = ()
    if stop == "running":
        monkeypatch.setattr(session_module, "_BLOCK_GRACE_SECONDS", 0.5)
        waiting = ("--execution-timeout", "1")
    if stop == "cancelled":
        # What it says to run again keeps the re-check it asked for.
        waiting = ("--recheck-libraries",)
    code, report = run(root, capsys, "check", "--all", *waiting)
    names = [f"F{n:03}.lean" for n in range(70)]
    if stop is None:
        # 17 fit; the 47 cut off go alone, then in halves of the batch cut off again.
        assert sent_batches(service) == [
            names[:64],
            names[64:],
            names[17:64],
            names[34:57],
            names[57:64],
            names[51:57],
        ]
        assert code == 0 and report["success"] is True
        assert (report["passed"], report["not_checked"]) == (70, 0)
    elif stop == "cap":
        # The cap stops the batches there: the 17 it finished count, the 30 it did not
        # reach keep their rows from the batch that cut them off. Nothing is sent again.
        assert sent_batches(service) == [names[:64], names[64:], names[17:64]]
        assert code == 4 and report["stopped"].startswith("leanwarp_budget_exceeded")
        assert (report["passed"], report["not_checked"]) == (40, 30)
    elif stop == "cancelled":
        # Nothing more is sent: not the next batch, nor the files the cancelled one
        # never reached, nor the second look of the one that timed out. Its rows count.
        (cancelled,) = (op["operation_id"] for op in report["operations"])
        assert sent_batches(service) == [names[:64]]
        assert code == 4 and (report["passed"], report["timed_out"]) == (16, 1)
        assert report["stopped"] == (
            f"batch {cancelled} was cancelled, so this run sent no more. Finished: 16 "
            "file(s), each with its row in `results`. Left: 54, 1 of them to check again "
            "alone; run `leanwarp check --all --recheck-libraries` again to check them"
        )
        # The files it never sent are not to be sent again by a reader on its own.
        unsent = [row for row in report["results"] if row["file"] in names[64:]]
        assert {(row["failure"]["kind"], row["failure"]["retryable"]) for row in unsent} == {
            ("not_reported", False)
        }
        assert sorted(row["file"] for row in report["results"]) == names
        return
    else:
        # Its files say so, for `wait` to collect, not to send again; their cut-off stays
        # as an earlier attempt.
        assert sent_batches(service) == [names[:64], names[64:], names[17:64]]
        assert code == 3 and (report["passed"], report["not_checked"]) == (23, 47)
        first, _, running = (op["operation_id"] for op in report["operations"])
        assert report["running"] == running
        if stop == "interrupted":
            # Ctrl-C: the report, naming the batch still paid for and how to stop it.
            assert report["stopped"] == (
                f"interrupted while it waited for batch {running}, which still runs and is "
                "paid for until it ends: `leanwarp cancel` stops it, or `leanwarp wait` "
                "collects it"
            )
            monkeypatch.setattr(LeanWarpCloud, "wait", waiting_for)
            assert run(root, capsys, "cancel")[1]["state"] == "cancelled"
            assert service.cancelled == [running]
            # Ctrl-C once a batch is saved to be sent, before LeanWarp answers: whether it
            # arrived is not known, so `cancel` sends nothing and says how to settle it.
            with monkeypatch.context() as patch:
                patch.setattr(LeanWarpCloud, "submit", Mock(side_effect=KeyboardInterrupt))
                patch.setattr(LeanWarpCloud, "run", Mock(side_effect=KeyboardInterrupt))
                code, sending = run(root, capsys, "check", "--all")
            assert code == 4 and sending["stopped"] == session_module._INTERRUPTED_SENDING
            assert run(root, capsys, "status")[1]["recovery_required"] is True
            sent = len(service.requests)
            code, refused = run(root, capsys, "cancel")
            assert code == 2 and refused["message"] == session_module._UNSETTLED_REQUEST
            assert service.requests[sent:] == []
            # `recover` settles it, as the advice says, and `cancel` then stops it.
            settled = run(root, capsys, "recover")[1]["operation_id"]
            assert run(root, capsys, "cancel")[1]["state"] == "cancelled"
            assert service.cancelled == [running, settled]
            # Before any batch: no traceback either, and what to run.
            monkeypatch.setattr(ProjectSession, "_sync", Mock(side_effect=KeyboardInterrupt))
            code, refused = run(root, capsys, "check", "--all")
            assert (code, refused["error"]) == (2, "interrupted")
        rows = [row for row in report["results"] if row["status"] != "ok"]
        assert [row["file"] for row in rows] == names[17:64]
        assert all(
            row["failure"]["kind"] == "not_reported"
            and row["failure"]["retryable"] is False
            and running in row["failure"]["message"]
            and row["previous_attempts"]
            == [{"operation_id": first, "status": "not_checked", "reason": "time_limit"}]
            for row in rows
        )
    # One row for each file: the last batch's that decided it.
    assert sorted(row["file"] for row in report["results"]) == names
    assert not any(row.get("rechecked") for row in report["results"])


@pytest.mark.parametrize("stopped_by", ["worker", "service"])
def test_check_all_splits_a_batch_that_decided_nothing_until_a_file_is_alone(
    project, capsys, stopped_by
):
    root, service = project
    many_files(root, 4)
    run(root, capsys, "connect")
    # The first file alone takes longer than a batch may.
    service.result_for = timed({"F000.lean": 100}, 10)
    submitted = service._submit

    def at_the_services_deadline(body: dict[str, Any]) -> dict[str, Any]:
        operation = submitted(body)
        if stopped_by == "service" and "F000.lean" in body["payload"]["files"]:
            # LeanWarp's own deadline stopped it before any file finished: no rows.
            operation.update(state="failed", error_code="operation_timeout", result=None)
        return operation

    service._submit = at_the_services_deadline
    code, report = run(root, capsys, "check", "--all")
    names = [f"F{n:03}.lean" for n in range(4)]
    assert sent_batches(service) == [names, names[:2], names[2:], names[:1], names[1:2]]
    # Cut off alone, it is left with its row, and no second look.
    assert code == 4 and (report["passed"], report["not_checked"]) == (3, 1)
    (row,) = [row for row in report["results"] if row["status"] != "ok"]
    assert row["file"] == "F000.lean" and row["failure"]["kind"] == "time_limit"
    assert row["previous_attempts"] == [
        {"operation_id": op["operation_id"], "status": "not_checked", "reason": "time_limit"}
        for op in report["operations"][:2]
    ]


def test_each_cutoff_row_belongs_to_its_caller():
    mine = session_module._cut_off_row("F000.lean")
    mine["failure"]["kind"], mine["diagnostics"] = "changed", None
    again = session_module._cut_off_row("F000.lean")
    assert again["failure"]["kind"] == "time_limit" and again["diagnostics"] == []


def outlived(project, capsys, monkeypatch, ended: str) -> tuple[int, dict, str]:
    """`check --all` of 130 files whose second batch outlives the run's wait: read as
    running after a restart; if ``ended`` is "refused", never read at all; if
    "read_then_refused", read so once, then no more."""
    root, service = project
    monkeypatch.setattr(session_module, "_BLOCK_GRACE_SECONDS", 0.5)
    # Told every fifth of a second meanwhile, or, for one read and then a refusal,
    # not before they come in the same poll.
    notes = math.inf if ended == "read_then_refused" else 0.2
    monkeypatch.setattr(session_module, "_RUNNING_NOTE_SECONDS", notes)
    reads = 0
    many_files(root, 130)
    run(root, capsys, "connect")
    capsys.readouterr()
    answer, handle = service.result_for, service.handle

    def second_runs_on(body: dict[str, Any]) -> dict[str, Any]:
        result = answer(body)
        if service.batches == 2:
            service.pending_polls = 1_000_000
        return result

    def read(request: httpx.Request) -> httpx.Response:
        nonlocal reads
        if service.batches == 2 and "/operations/" in request.url.path and service.pending_polls:
            reads += 1
            if ended == "refused" or (ended == "read_then_refused" and reads > 1):
                # The second batch can no longer be read; it still runs.
                denied = {"code": "authentication_required", "message": "sign in again"}
                return httpx.Response(401, json={"error": denied})
            response = handle(request)
            polled = response.json()
            if polled.get("state") != "queued":
                return response
            # Running, on the worker that replaced the one an update moved it from.
            ran = {"restarts": ["release"], "elapsed_ms": 1_200}
            return httpx.Response(200, json={**polled, "state": "running", "execution": ran})
        return handle(request)

    service.result_for = second_runs_on
    monkeypatch.setattr(service, "handle", read)
    code = cli.main(["--project", str(root), "check", "--all", "--execution-timeout", "1"])
    output = capsys.readouterr()
    return code, json.loads(output.out.splitlines()[-1]), output.err


@pytest.mark.parametrize("ended", ["timeout", "refused", "read_then_refused"])
def test_check_all_reports_an_operation_that_outlived_its_wait(project, capsys, monkeypatch, ended):
    _, service = project
    code, report, err = outlived(project, capsys, monkeypatch, ended)
    assert code == 3 and report["success"] is None and service.batches == 2
    # The first batch's rows are kept, and the second is named for `wait` to collect.
    second = report["operations"][-1]["operation_id"]
    assert report["running"] == second != report["operations"][0]["operation_id"]
    assert (report["passed"], report["not_checked"]) == (64, 66)
    # The batch still running is for `wait`, not to send again; the files never sent are.
    unreported = [row["failure"] for row in report["results"] if row["status"] == "not_checked"]
    assert [failure["retryable"] for failure in unreported].count(False) == 64
    assert [f["retryable"] for f in unreported if second not in f["message"]] == [True, True]
    # As last read, never as submitted, with how long the run waited for it.
    shown = report["operations"][-1]
    assert shown["state"] == ("unknown" if ended == "refused" else "running")
    assert shown["waited_seconds"] in ((0, 1, 2) if ended == "refused" else (1, 2))
    if ended == "refused":
        assert re.fullmatch(
            f"could not read batch {second} after [0-2] s of waiting: sign in again\\. It "
            "may still finish: `leanwarp wait` collects it; then run `leanwarp check "
            "--all` again",
            report["stopped"],
        )
    elif ended == "read_then_refused":
        # The read before the refusal is the state shown.
        assert re.fullmatch(
            f"could not read batch {second} after [12] s of waiting: sign in again; last "
            r"read, it was running, started again once \(a LeanWarp update moved it\), 1 s "
            "of its time limit used. It may still finish: `leanwarp wait` collects it; "
            "then run `leanwarp check --all` again",
            report["stopped"],
        )
    else:
        assert re.fullmatch(
            f"batch {second} was still running after [12] s of waiting, started again once "
            r"\(a LeanWarp update moved it\), 1 s of its time limit used\. It may still "
            "finish: `leanwarp wait` collects it; then run `leanwarp check --all` again",
            report["stopped"],
        )
        # Told while it ran, restart included, before the run gave up on it.
        notes = [line for line in err.splitlines() if line.startswith(f"leanwarp: batch {second}")]
        assert notes and all(
            re.fullmatch(
                f"leanwarp: batch {second} still running after [01] s, started again once "
                r"\(a LeanWarp update moved it\), 1 s of its time limit used; 64 of 130 files "
                "done through the last completed batch",
                line,
            )
            for line in notes
        )


def test_status_of_a_folder_never_connected_leaves_it_as_it_was(project, capsys):
    root, service = project
    before = sorted(path.name for path in root.iterdir())
    code, result = run(root, capsys, "status")
    assert code == 2 and "not connected" in result["message"]
    assert sorted(path.name for path in root.iterdir()) == before
    assert service.requests == []


def test_check_all_needs_files(tmp_path):
    session = ProjectSession(LeanWarpCloud(TEST_KEY, base_url="https://api.example"), tmp_path)
    with pytest.raises(UsageError, match=r"no \.lean files"):
        session.check_all()


# connect --ephemeral / stop --delete


def test_an_ephemeral_workspace_leaves_nothing_behind(project, capsys):
    root, service = project
    assert run(root, capsys, "connect", "--ephemeral")[0] == 0
    assert run(root, capsys, "check", "Main.lean")[0] == 0
    code, result = run(root, capsys, "stop", "--delete")
    assert code == 0 and result == {
        "status": "deleted",
        "workspace_id": "w",
        "deleted": True,
        "disconnected": True,
        "recovery_required": False,
        "errors": [],
    }
    assert service.deleted == ["w"]
    journal = json.loads((root / ".leanwarp/session.json").read_text())
    assert "workspace_id" not in journal and journal["pending"] is None
    assert not (root / ".leanwarp/ephemeral.json").exists()


def test_stop_delete_deletes_nothing_for_a_checkout_put_in_its_place(project, capsys, monkeypatch):
    root, service = project
    assert run(root, capsys, "connect", "--ephemeral")[0] == 0
    handle, gone = service.handle, root.with_name("gone")

    def swapping(request: httpx.Request) -> httpx.Response:
        response = handle(request)
        if request.url.path.endswith("/stop") and not gone.exists():
            # Another checkout, its journal the same, takes the path as the stop returns.
            root.rename(gone)
            shutil.copytree(gone, root)
        return response

    monkeypatch.setattr(service, "handle", swapping)
    code, result = run(root, capsys, "stop", "--delete")
    assert code != 0 and "appeared, moved or went away" in result["message"]
    assert service.deleted == []
    shutil.rmtree(root)
    gone.rename(root)
    # Nor is the account asked again for one put there as it is first asked.
    accounts: list[httpx.Request] = []

    def asking(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/account"):
            accounts.append(request)
            root.rename(gone)
            shutil.copytree(gone, root)
            return httpx.Response(503, json={"error": {"code": "capacity_unavailable"}})
        return handle(request)

    with (
        LeanWarpCloud(
            "another-key",
            base_url="https://api.example",
            retries=1,
            transport=httpx.MockTransport(asking),
        ) as cloud,
        pytest.raises(ProjectError, match="appeared, moved or went away"),
    ):
        ProjectSession(cloud, root).stop(delete=True)
    assert len(accounts) == 1 and service.deleted == []
    shutil.rmtree(root)
    gone.rename(root)
    # Nor are the files of one put there as the disconnect is saved removed.
    monkeypatch.setattr(service, "handle", handle)
    save = ProjectSession._save

    def saving(self: ProjectSession, state: dict[str, Any]) -> None:
        save(self, state)
        if "workspace_id" not in state and not gone.exists():
            root.rename(gone)
            shutil.copytree(gone, root)

    monkeypatch.setattr(ProjectSession, "_save", saving)
    code, result = run(root, capsys, "stop", "--delete")
    assert code != 0 and "appeared, moved or went away" in result["message"]
    assert (root / ".leanwarp/ephemeral.json").exists()
    shutil.rmtree(root)
    gone.rename(root)


def test_a_finished_operation_is_noted_only_in_the_folder_that_asked(project, capsys, monkeypatch):
    root, service = project
    run(root, capsys, "connect")
    handle, gone, cached = service.handle, root.with_name("gone"), ProjectSession._cached
    polled: list[str] = []

    def swap() -> None:
        # Another checkout takes the path.
        root.rename(gone)
        shutil.copytree(gone, root)

    for moment in ("poll", "cache read"):

        def swapping(request: httpx.Request) -> httpx.Response:
            if "/operations/" in request.url.path:
                polled.append(request.url.path)
                if moment == "poll" and not gone.exists():  # noqa: B023
                    swap()
            return handle(request)

        def reading(self: ProjectSession, name: str) -> Any:
            if moment == "cache read" and polled and not gone.exists():  # noqa: B023
                swap()
            return cached(self, name)

        monkeypatch.setattr(service, "handle", swapping)
        monkeypatch.setattr(ProjectSession, "_cached", reading)
        # One poll ends within the submission's hold, the next with the result.
        service.pending_polls, polled[:] = 2, []
        assert run(root, capsys, "check", "Main.lean", "--wait", "5")[0] == 0
        for folder in (root, gone):
            cache = json.loads((folder / ".leanwarp/cache.json").read_text())
            assert cache.get("finished_operation") is None
        shutil.rmtree(root)
        gone.rename(root)


def test_delete_environment_shows_what_goes_and_deletes_only_that_many(project, capsys):
    root, service = project
    handle = service.handle

    def environments(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/environments/e"):
            service.requests.append(request)
            if request.method == "GET":
                return httpx.Response(200, json={**service.environment, "affected_workspaces": 2})
            if request.url.params["expected_workspaces"] != "2":
                # The service always gives the count; without it, defensively, for 3.
                error = {"code": "preview_changed", "message": "changed since you looked"}
                if request.url.params["expected_workspaces"] == "1":
                    error["affected_workspaces"] = "2"
                return httpx.Response(409, json={"error": error})
            deletion = {"deletion_id": "d", "environment_id": "e", "state": "fenced"}
            return httpx.Response(202, json={**deletion, "workspaces": 2})
        return handle(request)

    service.handle = environments  # type: ignore[method-assign]
    # Shown first, nothing deleted: what goes, and how to delete it.
    code, shown = run(root, capsys, "delete-environment", "e")
    assert code == 0 and (shown["deleted"], shown["affected_workspaces"]) == (False, 2)
    assert "`leanwarp delete-environment e --confirm-workspaces 2` deletes" in shown["next"]
    assert not [r for r in service.requests if r.method == "DELETE"]
    # Deleted only with the count it showed.
    # Another number deletes nothing, and says the count now when LeanWarp gives it,
    # never that something changed.
    code, refused = run(root, capsys, "delete-environment", "e", "--confirm-workspaces", "1")
    assert (code, refused["error"], refused["affected_workspaces"]) == (2, "preview_changed", 2)
    assert refused["message"] == (
        "the number you gave (1) is not the number of workspaces this would delete now (2), "
        "so nothing was deleted. `leanwarp delete-environment e` shows what it takes with it"
    )
    code, refused = run(root, capsys, "delete-environment", "e", "--confirm-workspaces", "3")
    assert (code, "affected_workspaces" in refused) == (2, False)
    assert refused["message"].startswith(
        "the number you gave (3) is not the number of workspaces this would delete now, so"
    )
    code, deleted = run(root, capsys, "delete-environment", "e", "--confirm-workspaces", "2")
    assert (code, deleted["state"], deleted["workspaces"]) == (0, "fenced", 2)


def test_stop_delete_refuses_a_workspace_that_is_not_ephemeral(project, capsys):
    root, service = project
    run(root, capsys, "connect")
    code, result = run(root, capsys, "stop", "--delete")
    assert code == 2 and "connect --ephemeral" in result["message"]
    assert service.deleted == []


def test_stop_delete_cancels_a_running_operation_first(project, capsys):
    root, service = project
    run(root, capsys, "connect", "--ephemeral")
    service.pending_polls = 1_000_000
    submitted = run(root, capsys, "check", "Main.lean", "--wait", "0")[1]
    assert run(root, capsys, "stop", "--delete")[0] == 0
    assert service.cancelled == [submitted["operation_id"]] and service.deleted == ["w"]


def test_stop_delete_resolves_a_lost_creation_before_deleting(project, capsys):
    root, service = project
    service.lose = "/workspaces"
    assert run(root, capsys, "connect", "--ephemeral")[0] == 2
    assert run(root, capsys, "stop", "--delete")[0] == 0
    assert service.workspace_count == 1 and service.deleted == ["w"]


def test_ephemeral_is_only_for_a_workspace_this_project_creates(project, capsys):
    root, _ = project
    run(root, capsys, "connect")
    code, result = run(root, capsys, "connect", "--ephemeral")
    assert code == 2 and "lasting workspace" in result["message"]
    session = ProjectSession(cli.load_client(interface="python"), root)
    with pytest.raises(UsageError):
        session.connect(workspace_id="w", ephemeral=True)
    with pytest.raises(SessionError):
        session.stop(delete=True)


def test_the_mark_deletes_only_the_workspace_it_was_created_for(project, capsys):
    root, service = project
    run(root, capsys, "connect", "--ephemeral")
    assert json.loads((root / ".leanwarp/ephemeral.json").read_text()) == {"workspace_id": "w"}
    # The project now names another workspace, however that happened.
    journal_path = root / ".leanwarp/session.json"
    journal = json.loads(journal_path.read_text())
    journal_path.write_text(json.dumps({**journal, "workspace_id": "shared"}))
    code, result = run(root, capsys, "stop", "--delete")
    assert code == 2 and "connect --ephemeral" in result["message"]
    assert service.deleted == []


def test_a_mark_that_names_no_workspace_authorises_nothing(project, capsys):
    root, service = project
    run(root, capsys, "connect")
    # An empty mark, such as an earlier release wrote, under any name it may have.
    for name in ("ephemeral", "ephemeral.json"):
        (root / ".leanwarp" / name).write_text("")
    assert run(root, capsys, "stop", "--delete")[0] == 2
    assert service.deleted == []


def outage(service: CIService, ending: str):
    handle = service.handle

    def failing(request: httpx.Request) -> httpx.Response:
        if request.method != "GET" and request.url.path.endswith(ending):
            service.requests.append(request)
            return httpx.Response(503, json={"error": {"code": "unavailable", "message": "no"}})
        return handle(request)

    return failing


def test_a_resend_that_fails_still_stops_the_worker_and_keeps_the_request(
    project, capsys, monkeypatch
):
    root, service = project
    run(root, capsys, "connect", "--ephemeral")
    service.lose = "/run"
    # Unheld: a held submission's lost response is resent at once without its hold.
    code, lost = run(root, capsys, "check", "Main.lean", "--wait", "0")
    assert code == 2 and "leanwarp recover" in lost["message"]
    monkeypatch.setattr(service, "handle", outage(service, "/run"))
    code, result = run(root, capsys, "stop", "--delete")
    assert code == 2 and result["status"] == "stopped" and result["deleted"] is False
    assert result["recovery_required"] is True
    assert [error["step"] for error in result["errors"]] == ["resend"]
    assert any(r.url.path.endswith("/w/stop") for r in service.requests)
    assert service.deleted == []
    assert json.loads((root / ".leanwarp/session.json").read_text())["pending"] is not None


@pytest.mark.parametrize("final_state", ["stopped", "stopping"])
def test_a_refused_deletion_stops_the_worker_again(project, capsys, monkeypatch, final_state):
    root, service = project
    run(root, capsys, "connect", "--ephemeral")
    handle = service.handle

    def busy(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(409, json={"error": {"code": "workspace_busy", "message": "no"}})
        if request.url.path.endswith("/stop") and any(
            r.url.path.endswith("/stop") for r in service.requests
        ):
            service.requests.append(request)
            return httpx.Response(
                202 if final_state == "stopping" else 200,
                json={"workspace_id": "w", "state": final_state, "generation": 1},
            )
        return handle(request)

    monkeypatch.setattr(service, "handle", busy)
    code, result = run(root, capsys, "stop", "--delete")
    assert code == 2 and result["status"] == final_state
    assert [error["step"] for error in result["errors"]] == ["delete"]
    stops = [r for r in service.requests if r.url.path.endswith("/stop")]
    assert len(stops) == 2


def test_a_resend_accepted_with_its_response_lost_is_stopped_after_it(project, capsys, monkeypatch):
    root, service = project
    run(root, capsys, "connect", "--ephemeral")
    # The submission never reaches the service, so it stays saved, unsent.
    handle = service.handle
    monkeypatch.setattr(service, "handle", outage(service, "/run"))
    # Unheld, so it is sent once, as any submission.
    assert run(root, capsys, "check", "Main.lean", "--wait", "0")[0] == 2
    monkeypatch.setattr(service, "handle", handle)
    # Tearing down resends it: the service accepts it and the response is lost.
    service.lose = "/run"
    code, result = run(root, capsys, "stop", "--delete")
    accepted = [i for i, r in enumerate(service.requests) if r.url.path.endswith("/run")]
    stops = [i for i, r in enumerate(service.requests) if r.url.path.endswith("/stop")]
    assert service.operation["kind"] == "check" and len(accepted) == 2
    # A stop came after the resend that started the work, and it is what is reported.
    assert stops[-1] > accepted[-1] and len(stops) == 2
    assert code == 2 and result["status"] == "stopped" and result["recovery_required"] is True
    assert service.deleted == []


@pytest.mark.parametrize(
    ("entries", "status", "code"),
    [
        (["ok", "ok"], "ok", 0),
        # A refusal is the aggregate's verdict, whatever else was undecided.
        (["error", "timeout"], "failed", 1),
        (["ok", "timeout"], "incomplete", 4),
        (["ok", "infrastructure_failure"], "incomplete", 4),
        (["timeout"], "incomplete", 4),
        # Checked over packages not independently checked: a verdict, not a pass.
        (["ok", "unchecked_packages"], "unchecked_packages", 1),
        (["unchecked_packages", "timeout"], "incomplete", 4),
    ],
)
def test_check_all_counts_every_status_and_exits_on_the_decision(
    project, capsys, entries, status, code
):
    root, service = project
    many_files(root, len(entries))
    run(root, capsys, "connect")
    statuses: dict[str, str] = {}

    def batch(body: dict[str, Any]) -> dict[str, Any]:
        if body["kind"] != "check_files":
            return {"status": "ok", "diagnostics": []}
        files = body["payload"]["files"]
        # Each file's own answer, alone or among the others.
        statuses.update(zip(files, entries, strict=False) if not statuses else ())
        return batch_answer(
            [{"file": name, "status": statuses[name]} for name in files],
            status if len(files) == len(entries) else "incomplete",
        )

    service.result_for = batch
    exit_code = cli.main(["--project", str(root), "check", "--all"])
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert exit_code == code and report["status"] == status
    unchecked = entries.count("unchecked_packages")
    assert report["unchecked_packages"] == unchecked
    assert (f"{unchecked} over unchecked packages" in output.err) == bool(unchecked)
    totals = [report[name] for name in sorted(set(COUNTED.values()))]
    assert sum(totals) == report["files"] == len(entries)
    assert report["timed_out"] == entries.count("timeout")
    # A timeout stands only once the file timed out alone as well; one that was alone
    # in its batch already did.
    shared = len(entries) > 1
    timeouts = [row for row in report["results"] if row["status"] == "timeout"]
    assert all(bool(row.get("rechecked")) == shared for row in timeouts)
    assert len(report["operations"]) == 1 + shared * len(timeouts)
    assert report["infrastructure_failures"] == entries.count("infrastructure_failure")


def test_budget_commands_work_outside_a_project_and_a_money_stop_names_its_limit(
    project, capsys, tmp_path_factory
):
    root, service = project
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    code, shown = run(elsewhere, capsys, "budget")
    assert code == 0 and shown["workspace"] is None and shown["available_microusd"]
    # A parent names a child's workspace by its ID.
    code, shown = run(elsewhere, capsys, "budget", "set", "2", "--workspace", "w")
    assert code == 0
    assert (shown["workspace"]["limit_microusd"], shown["workspace"]["editable_by"]) == (
        2_000_000,
        "agent",
    )
    assert run(root, capsys, "connect")[0] == 0
    code, shown = run(root, capsys, "budget", "clear")
    assert code == 0 and shown["workspace"]["limit_microusd"] is None
    # The owner's limit is refused; nothing is sent to change it.
    service.max_spend_microusd = 1_000_000
    code, shown = run(root, capsys, "budget", "set", "3")
    assert (code, shown["error"], service.max_spend_microusd) == (2, "limit_protected", 1_000_000)
    # The shared limit stops a check: said which, who raises it and what to do.
    handle = service.handle

    def stopped(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/run"):
            refusal = {"code": "leanwarp_budget_exceeded", "scope": "account", "message": "m"}
            return httpx.Response(402, json={"error": refusal})
        return handle(request)

    service.handle = stopped  # type: ignore[method-assign]
    service.account_available = 50_000
    code, shown = run(root, capsys, "check", "Main.lean")
    assert (code, shown["error"], shown["scope"]) == (2, "leanwarp_budget_exceeded", "account")
    # With what the shared limit has available now, read after the stop.
    assert shown["money_stop"]["now"]["available_microusd"] == "50000"
    assert "$0.05 is available under the shared limit" in shown["money_stop"]["now"]["summary"]
    assert (shown["money_stop"]["limit"], shown["money_stop"]["changed_by"]) == (
        "account",
        "owner",
    )
    assert "Never switch keys or folders" in shown["money_stop"]["next"]
    # A build the shared limit stopped says so as well, through its own build code.
    service.handle = handle  # type: ignore[method-assign]
    shutil.rmtree(root / ".leanwarp")
    service.environment = {
        **service.environment,
        "state": "failed",
        "error": {"code": "budget_exceeded", "action": "retry", "message": "m"},
    }
    code, shown = run(root, capsys, "connect")
    assert (code, shown["error"], shown["money_stop"]["limit"]) == (2, "budget_exceeded", "account")
    # Never retried as it is: only once the limit or credit allows (money_stop's next).
    assert shown["retryable"] is False


def test_a_whole_project_check_says_what_is_left_to_spend_not_the_capacity_note(
    project, capsys, monkeypatch
):
    """Connect's `capacity_note` leaves a run of checks nothing to act on, so it is not
    repeated; the spending note still is, read beside the run."""
    root, service = project
    assert run(root, capsys, "connect")[0] == 0
    service.capacity_note = "fewer checks at once"
    read = queue.Queue[threading.Thread]()
    check_all = ProjectSession.check_all

    def outlasting(self: ProjectSession, **kwargs: Any) -> Any:
        result = check_all(self, **kwargs)
        read.get(timeout=5).join(5)
        return result

    def little_left(_: ProjectSession) -> str:
        try:
            return "little left"
        finally:
            read.put(threading.current_thread())

    monkeypatch.setattr(ProjectSession, "check_all", outlasting)
    monkeypatch.setattr(ProjectSession, "spending_note", little_left)
    assert cli.main(["--project", str(root), "check", "--all"]) in (0, 1, 4)
    said = capsys.readouterr().err
    assert said.count("leanwarp: little left") == 1 and "fewer checks at once" not in said
    assert cli.main(["--project", str(root), "check", "--all"]) in (0, 1, 4)
    assert "little left" not in capsys.readouterr().err
    workspace = LeanWarpCloud.workspace
    monkeypatch.setattr(
        LeanWarpCloud, "workspace", lambda *a, **kw: {**workspace(*a, **kw), "generation": 2}
    )
    assert cli.main(["--project", str(root), "check", "--all"]) in (0, 1, 4)
    assert "little left" in capsys.readouterr().err


@pytest.mark.parametrize("arguments", [("Main.lean",), ("--all",)])
def test_a_stalled_note_never_holds_up_a_result_nor_follows_it(
    project, capsys, monkeypatch, arguments
):
    root, _ = project
    assert run(root, capsys, "connect")[0] == 0
    stalled, settling, failed = threading.Event(), [], []
    capacity, warn = ProjectSession.capacity_note, cli._warn_notes
    monkeypatch.setattr(ProjectSession, "spending_note", lambda _: stalled.wait(30) and "late")
    # One read begins only once the command has closed its client.
    monkeypatch.setattr(ProjectSession, "capacity_note", lambda s: stalled.wait(30) and capacity(s))
    monkeypatch.setattr(threading, "excepthook", failed.append)

    def timed(*args: Any, **kwargs: Any) -> Any:
        settle = warn(*args, **kwargs)

        def timed_settle() -> None:
            began = time.monotonic()
            settle()
            settling.append(time.monotonic() - began)

        return timed_settle

    monkeypatch.setattr(cli, "_warn_notes", timed)
    assert run(root, capsys, "check", *arguments)[0] in (0, 1, 4)
    # The result waits for no read, and a note read after it is never written.
    assert len(settling) == 1 and settling[0] < 0.05
    stalled.set()
    for thread in threading.enumerate():
        if thread.name == "leanwarp-note":
            thread.join(5)
    assert "late" not in capsys.readouterr().err and failed == []


def test_a_note_still_being_written_never_holds_up_a_result(monkeypatch):
    """As to a full stderr pipe: the result is emitted while a note's write waits."""
    writing, stalled = threading.Event(), threading.Event()

    class Stalled:
        def write(self, text: str) -> int:
            writing.set()
            stalled.wait(30)
            return len(text)

        def flush(self) -> None:
            pass

    monkeypatch.setattr(sys, "stderr", Stalled())
    settle = cli._warn_notes(
        SimpleNamespace(spending_note=lambda: "little left", _spending_note_due=lambda _: True)
    )
    assert writing.wait(5)
    settling = threading.Thread(target=settle, daemon=True)
    settling.start()
    settling.join(1)
    waited = settling.is_alive()
    stalled.set()
    assert not waited


# A batch the spending cap stopped, as the API serializes one that keeps its rows.
BUDGET_STOPPED = Path(__file__).parent / "fixtures/budget-stopped-batch.json"


@pytest.mark.parametrize("kept", [True, False])
def test_a_batch_the_spending_cap_stopped_shows_the_rows_it_kept(
    project, capsys, monkeypatch, kept
):
    """Its rows count where the API keeps them; an API that keeps none leaves every
    file of the batch `not_checked`. Either way the batches stop there."""
    root, service = project
    # A Lake project, which can hold a file no check names.
    (root / "lakefile.toml").write_text('name = "p"\n')
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"p","packages":[]}')
    for name in ("A", "Bad", "Zeta", "Zoo"):
        (root / f"{name}.lean").write_text(f"theorem {name.lower()} : True := trivial\n")
    monkeypatch.setattr(session_module, "MAX_BATCH_FILES", 3)
    catalog = {"default_resource_profile": "standard", "resources": [
        {"name": "standard", "hold_microusd": 222_672, "minute_microusd": 11_898}]}  # fmt: skip
    monkeypatch.setattr(LeanWarpCloud, "resources", lambda _: catalog)
    # A cap of 1.35 holds, with one held: said at connect, and before
    # each strict check.
    service.held = service.startup_hold = 222_672
    code, connected = run(root, capsys, "connect", "--max-spend", "0.3")
    assert code == 0 and "can spend $0.077328 more before it stops" in connected["spending_note"]
    recorded = json.loads(BUDGET_STOPPED.read_text())
    submitted = service._submit

    def stopped_by_the_cap(body: dict[str, Any]) -> dict[str, Any]:
        operation = submitted(body)
        if body["kind"] != "check_files":
            return operation
        envelope = {**recorded["result"], **{key: operation[key] for key in ("operation_id",)}}
        envelope["revision"] = operation["revision"]
        service.operation = {
            **recorded,
            **{key: operation[key] for key in ("operation_id", "workspace_id", "revision")},
            "base_sha256": operation["base_sha256"],
            "result": envelope if kept else None,
        }
        return service.operation

    service._submit = stopped_by_the_cap
    # The note's read never holds up the submission: it is answered only after it.
    budget, posted, noting = service._budget, threading.Event(), queue.Queue[threading.Thread]()

    def after_submission(request: httpx.Request) -> httpx.Response:
        noting.put(threading.current_thread())
        return budget(request) if posted.wait(5) else httpx.Response(503)

    submit_and_wait = ProjectSession.submit_and_wait

    def outlasting(self: ProjectSession, *args: Any, **kwargs: Any) -> Any:
        """The result, once the note it never waits for is written."""
        operation = submit_and_wait(self, *args, **kwargs)
        noting.get(timeout=5).join(5)
        return operation

    service._budget = after_submission  # type: ignore[method-assign]
    service._submit = lambda body: (posted.set(), stopped_by_the_cap(body))[1]
    with monkeypatch.context() as during:
        during.setattr(ProjectSession, "submit_and_wait", outlasting)
        code = cli.main(["--project", str(root), "check-files", "A.lean", "Bad.lean", "Main.lean"])
    service._budget = budget  # type: ignore[method-assign]
    output = capsys.readouterr()
    shown = json.loads(output.out.splitlines()[-1])
    assert output.err.startswith("leanwarp: $0.222672 is held for this workspace's worker.")
    # check-files shows the failure with the rows it kept, and no verdict.
    assert code == 4
    assert (shown["state"], shown["error_code"]) == ("failed", "leanwarp_budget_exceeded")
    rows = (shown["result"] or {}).get("result", {}).get("results")
    assert rows == (recorded["result"]["result"]["results"] if kept else None)
    # And says which files finished, and which were not checked.
    assert shown["stopped"] == (
        "the workspace's spending limit stopped this batch. Finished: 2 (A.lean, Bad.lean). "
        "Not checked: 1 (Main.lean); run those again once it is raised"
        if kept
        else "the workspace's spending limit stopped this batch before any entry finished, "
        "so none was checked: run it again once it is raised"
    )
    # Which limit, and who changes it: here the account owner's, through the dashboard.
    assert (shown["money_stop"]["limit"], shown["money_stop"]["changed_by"]) == (
        "workspace",
        "owner",
    )
    assert "only the account owner changes this workspace's limit" in shown["money_stop"]["next"]
    # By how much, as of a read after the stop: what is left against what a start needs.
    now = shown["money_stop"]["now"]
    assert (now["available_microusd"], now["needed_microusd"], now["shortfall_microusd"]) == (
        "77328",
        "222672",
        "145344",
    )
    assert now["summary"].endswith(
        "is available under the workspace's limit; starting this workspace's worker needs "
        "$0.222672, $0.145344 more than is available, and a running one stops when less than "
        "$0.222672 is left. The $0.077328 left cannot be used until the workspace's limit is "
        "raised."
    )
    # `status` shows the stored operation with the same numbers.
    stored = run(root, capsys, "status")[1]["operation"]
    assert stored["operation_id"] == shown["operation_id"]
    assert stored["money_stop"]["now"]["shortfall_microusd"] == "145344"

    # For check --all, a file no run checks, and Main.lean timed out among the others: its
    # check alone, after the batches, is one the stop leaves undone.
    (root / "scripts").mkdir()
    (root / "scripts/run-it.lean").write_text("theorem b : True := trivial\n")
    batch = recorded["result"]["result"]
    batch["results"][2] = {"file": "Main.lean", "status": "timeout", "diagnostics": []}
    batch.update(not_checked=0, timed_out=1)
    sent = sum(key.startswith("operations:") for key in service.receipts)
    # Priced against the workspace the batch ran on, not whichever the journal names.
    pricing, priced = [], session_module.ProjectSession.priced

    def recorded_pricing(self, stop, workspace_id=None):
        pricing.append(workspace_id)
        return priced(self, stop, workspace_id)

    monkeypatch.setattr(session_module.ProjectSession, "priced", recorded_pricing)
    code, report = run(root, capsys, "check", "--all")
    assert pricing == ["w"]
    # One batch was sent: the cap would refuse the rest and any second look.
    assert sum(key.startswith("operations:") for key in service.receipts) == sent + 1
    assert report["stopped"].startswith("leanwarp_budget_exceeded: This workspace has reached")
    counts = [report[name] for name in ("passed", "failed", "not_checked", "timed_out")]
    # Left: the files never reached, and Main.lean's undone second try; not run-it.lean.
    assert report["stopped"].endswith(
        "cannot change it. Finished: 2 file(s), each with its row in `results`. Left: 3, 1 "
        "of them to check again alone; run `leanwarp check --all` again once the limit or "
        "the credit that stopped it allows (`money_stop` says which, and who changes it). "
        "`cannot_check` lists 1 more that no run checks"
        if kept
        else "cannot change it. Finished: 0 file(s), each with its row in `results`. Left: "
        "5; run `leanwarp check --all` again once the limit or the credit that stopped it "
        "allows (`money_stop` says which, and who changes it). `cannot_check` lists 1 more "
        "that no run checks"
    )
    assert report["money_stop"]["limit"] == "workspace"
    assert report["money_stop"]["now"]["shortfall_microusd"] == "145344"
    # Every file has its row: those the stop left unchecked say why.
    reasons = {
        row["file"]: (row["status"], row.get("failure", {}).get("kind"))
        for row in report["results"]
    }
    unsent = ("not_checked", "not_reported")
    assert {name: reasons[name] for name in ("Zeta.lean", "Zoo.lean")} == dict.fromkeys(
        ("Zeta.lean", "Zoo.lean"), unsent
    )
    # Not to be sent again as they are: only once the limit allows.
    assert not any(row["failure"]["retryable"] for row in report["results"][-2:])
    assert reasons.pop("scripts/run-it.lean") == ("not_checked", "module_path")
    if kept:
        assert counts == [1, 1, 3, 1] and code == 1
        assert [reasons[name][0] for name in ("A.lean", "Bad.lean", "Main.lean")] == [
            "ok",
            "error",
            "timeout",
        ]
    else:
        assert counts == [0, 0, 6, 0] and code == 4 and set(reasons.values()) == {unsent}


def test_quoted_dots_in_lake_options_do_not_enable_the_dotted_option(project, capsys):
    root, service = project
    (root / "lakefile.toml").write_text(
        'name = "P"\n[[lean_lib]]\nname = "Docs"\nleanOptions = { "doc.verso" = true }\n'
        '[[lean_lib]]\nname = "Main"\nleanOptions = { doc.verso = true }\n'
    )
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"P","packages":[]}')
    (root / "Docs").mkdir()
    (root / "Docs/Basic.lean").write_text("example : True := trivial\n")
    assert run(root, capsys, "connect")[0] == 0
    code, refused = run(root, capsys, "check", "Docs/Basic.lean")
    assert code == 2 and "«doc.verso»" in refused["message"] and not service.operation
    assert run(root, capsys, "check", "Main.lean")[0] == 0
    assert json.loads(next(r.content for r in service.requests if r.url.path.endswith("/run")))[
        "payload"
    ]["lean_options"] == {"doc.verso": True}


def test_a_lakefile_whose_options_cannot_be_read_is_named_by_every_check(project, capsys):
    """Options the SDK cannot read apply to no check: every result says so in
    `lean_options_note`, its compact form too, and stderr in one line naming the
    lakefile. The verdict and the exit code stay the check's."""
    from leanwarp_cloud.compact import compact

    root, _ = project
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"p","packages":[]}')
    (root / "lakefile.lean").write_text(
        "import Lake\nopen Lake DSL\npackage p where\n"
        "  leanOptions := #[⟨`autoImplicit, false⟩, ⟨`maxRecDepth, depth⟩]\n"
    )
    assert run(root, capsys, "connect")[0] == 0
    for arguments in (("check", "Main.lean"), ("check-files", "Main.lean"), ("check", "--all")):
        code = cli.main(["--project", str(root), *arguments])
        said = capsys.readouterr()
        shown = json.loads(said.out.splitlines()[-1])
        note = shown["lean_options_note"]
        assert (code, shown["success"]) == (0, True)
        assert note.startswith("LeanWarp could not read the Lean options lakefile.lean sets")
        assert said.err.count(f"leanwarp: {note}\n") == 1
        if arguments[1] != "--all":
            assert compact(shown)["lean_options_note"] == note


def test_a_batch_runs_once_for_each_librarys_options(project, capsys, monkeypatch):
    root, service = project
    monkeypatch.setattr("leanwarp_cloud.client.time.sleep", lambda _seconds: None)
    service.check_identity = "identity-1"
    service.environment["project"] = {"modules": 5, "built": 5, "readers": 0}
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"p","packages":[]}')
    (root / "lakefile.toml").write_text(
        'name = "p"\n[[lean_lib]]\nname = "P"\nleanOptions = { autoImplicit = false }\n'
        '[[lean_lib]]\nname = "Q"\nleanOptions = { autoImplicit = true }\n'
    )
    for name in ("P", "Q"):
        (root / name).mkdir()
        for file in (f"{name}.lean", f"{name}/Bad.lean"):
            (root / file).write_text("theorem bar (x : a) : x = x := rfl\n")
    run(root, capsys, "connect")

    def sent() -> list[tuple[list[str], dict[str, Any]]]:
        """The files and options of each operation submitted since the last call."""
        payloads = [
            json.loads(request.content)["payload"]
            for request in service.requests
            if request.method == "POST" and request.url.path.endswith(("/run", "/operations"))
        ]
        service.requests.clear()
        return [(payload["files"], payload.get("lean_options", {})) for payload in payloads]

    p, q = {"autoImplicit": False}, {"autoImplicit": True}

    class Files(dict[str, bytes]):
        """A read's file contents, whose lifetime can be watched."""

    reads, read_inputs = [], session_module.project_inputs

    def reading(*args: Any, **kwargs: Any) -> Any:
        assert not any(read() for read in reads), "one read's files are held by the next"
        inputs = read_inputs(*args, **kwargs)
        files = Files(inputs.blobs)
        reads.append(weakref.ref(files))
        return replace(inputs, blobs=files)

    # However long each batch is waited for, and with one read of the project's path
    # dependencies for the run and two for each batch, never two held at once.
    for polls, flags in ((0, ["--draft"]), (2, ["--draft"]), (0, []), (2, ["--no-cache"])):
        service.pending_polls = polls
        reads.clear()
        with monkeypatch.context() as during:
            during.setattr(session_module, "project_inputs", reading)
            code, report = run(root, capsys, "check", "--all", *flags)
        assert len(reads) == 1 + 2 * 3
        assert sent() == [
            (["Main.lean"], {}),
            (["P.lean", "P/Bad.lean"], p),
            (["Q.lean", "Q/Bad.lean"], q),
        ]
        assert (code, report["passed"], report["failed"]) == (1, 3, 2)
        # Options it read and left out are named on their rows alone.
        assert "lean_options_note" not in report
        assert {row["file"]: row.get("lean_options_ignored") for row in report["results"]} == {
            "Main.lean": ["autoImplicit"],
            **dict.fromkeys(("P.lean", "P/Bad.lean", "Q.lean", "Q/Bad.lean")),
        }

    # A kept pass names those of the lakefile this run was judged by, too.
    answers, lakefile = CheckCache.answers, (root / "lakefile.toml").read_text()

    def edited(*args: Any, **options: Any) -> dict[str, dict[str, Any]]:
        (root / "lakefile.toml").write_text(lakefile.replace("= true", "= true, maxRecDepth = 9"))
        return answers(*args, **options)

    with monkeypatch.context() as during:
        during.setattr(CheckCache, "answers", edited)
        kept = {row["file"]: row for row in run(root, capsys, "check", "--all")[1]["results"]}
    assert kept["Main.lean"]["cached"] and sent() == []
    assert kept["Main.lean"]["lean_options_ignored"] == ["autoImplicit"]
    (root / "lakefile.toml").write_text(lakefile)

    # One set of options is one operation, with the rows of a file in no library noted.
    assert run(root, capsys, "check-files", "P.lean")[1]["state"] == "completed"
    _, alone = run(root, capsys, "check-files", "Main.lean")
    assert alone["result"]["result"]["results"][0]["lean_options_ignored"] == ["autoImplicit"]
    assert sent() == [(["P.lean"], p), (["Main.lean"], {})]
    # Several are one result, its rows in the order asked for.
    asked = ["Q.lean", "P.lean", "Main.lean", "Q/Bad.lean"]
    code, batch = run(root, capsys, "check-files", *asked)
    assert sent() == [(["Q.lean", "Q/Bad.lean"], q), (["P.lean"], p), (["Main.lean"], {})]
    result = batch["result"]["result"]
    assert (code, batch["success"], batch["decided"], result["status"]) == (
        1,
        False,
        True,
        "failed",
    )
    assert [row["file"] for row in result["results"]] == asked
    assert (result["passed"], result["failed"], len(batch["operations"])) == (3, 1, 3)
    assert run(root, capsys, "check-files", "Q.lean", "P.lean")[0] == 0
    sent()
    # What one operation would refuse is refused before any part is paid for.
    many = [f"P/F{index}.lean" for index in range(64)]
    for refusal, files in (("Missing", ["Missing.lean"]), ("64", many), ("64", ["P.lean"] * 2)):
        code, refused = run(root, capsys, "check-files", "Q.lean", *files)
        assert code == 2 and refusal in refused["message"] and sent() == []
    # A part still running holds back the rest, which the result names.
    service.pending_polls = 1
    code, batch = run(root, capsys, "check-files", *asked, "--wait", "0")
    assert (code, batch["success"], batch["state"]) == (3, None, "queued")
    assert batch["operation_id"] == service.operation["operation_id"]
    assert batch["not_sent"] == ["P.lean", "Main.lean"] and len(sent()) == 1
    assert run(root, capsys, "wait")[0] == 1
    service.requests.clear()
    service.pending_polls = 1
    code, batch = run(root, capsys, "check-files", *asked, "--block")
    assert [r.url.params.get("wait_seconds") for r in service.requests if r.method == "POST"] == [
        "3.000"
    ] * 3
    assert (code, len(batch["operations"])) == (1, 3) and "not_sent" not in batch
    # One that cannot be read to its end is still running, never the batch's answer.
    service.pending_polls, wait = 3, ProjectSession.wait
    failing = iter([LeanWarpTransportError("lost")])

    def unread(self: ProjectSession, **kwargs: Any) -> dict[str, Any]:
        for error in failing:
            raise error
        return wait(self, **kwargs)

    with monkeypatch.context() as during:
        during.setattr(ProjectSession, "wait", unread)
        code, batch = run(root, capsys, "check-files", "Q.lean", "P.lean", "--block")
    assert (code, batch["not_sent"]) == (3, ["P.lean"])
    run(root, capsys, "wait")
    sent()
    # A part cancelled from another terminal holds back the rest, unpaid, as `check --all`.
    submit = service._submit

    def cancelled(body: dict[str, Any]) -> dict[str, Any]:
        return {**submit(body), "state": "cancelled"}

    with monkeypatch.context() as during:
        during.setattr(service, "_submit", cancelled)
        code, batch = run(root, capsys, "check-files", *asked)
    assert (code, batch["not_sent"], len(sent())) == (1, ["P.lean", "Main.lean"], 1)
    assert batch["stopped"] == (
        f"operation {batch['operations'][0]['operation_id']} was cancelled, so no more were "
        "sent; check the files it left `not_checked` and those in `not_sent` again"
    )
    # After a lost response, whichever part it was, no part is paid for twice: the same
    # command again when it was the first, and otherwise the files in `not_sent`. Unheld,
    # as a held part's lost response is resent at once without its hold.
    service.lose, before = "/operations", service.batches
    run(root, capsys, "check-files", "Main.lean", "P.lean", "--wait", "0")
    assert service.batches == before + 1
    parts: list[dict[str, Any]] = []

    def losing(body: dict[str, Any]) -> dict[str, Any]:
        parts.append(body)
        service.lose = "/operations" if body["payload"]["files"] == ["P.lean"] else ""
        return submit(body)

    with monkeypatch.context() as during:
        during.setattr(service, "_submit", losing)
        code, batch = run(root, capsys, "check-files", "Main.lean", "P.lean", "--wait", "0")
    assert (code, batch["not_sent"], len(parts)) == (4, ["P.lean"], 1)
    assert batch["result"]["result"]["results"][0]["lean_options_ignored"] == ["autoImplicit"]
    assert run(root, capsys, "check-files", *batch["not_sent"])[0] == 0
    assert service.batches == before + 2
    # Python judges it as it judges any operation.
    with cli.load_client(interface="python") as cloud:
        session = ProjectSession(cloud, root)
        batch = session.submit_and_wait(
            "check_files", {"files": ["Q.lean", "P.lean"]}, wait_seconds=5
        )
        own = {"files": ["P.lean"], "lean_options": {"maxRecDepth": 9}}
        given = session.submit_and_wait("check_files", own, wait_seconds=5)
    assert OperationOutcome(batch).successful and OperationOutcome(batch).result["passed"] == 2
    assert given["result"]["result"]["results"][0]["lean_options_ignored"] == ["autoImplicit"]


def test_connect_counts_importers_of_libraries_with_missing_inputs(project, capsys):
    root, _ = project
    (root / "lakefile.toml").write_text(
        'name = "p"\n[[input_file]]\nname = "data"\npath = "../data.json"\n'
        '[[input_file]]\nname = "config"\npath = "lakefile.toml"\n'
        '[[lean_lib]]\nname = "A"\nneeds = ["data"]\n'
        '[[lean_lib]]\nname = "B"\nneeds = ["config"]\n'
        '[[lean_lib]]\nname = "Via"\nsrcDir = "Src"\n'
    )
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"p","packages":[]}')
    (root / "A").mkdir()
    (root / "A/Leaf.lean").write_text("module\n")
    (root / "A.lean").write_text('module\npublic import A.Leaf\ndef a := include_str "data.json"\n')
    (root / "Src").mkdir()
    (root / "Src/Via.lean").write_text("import A\n")
    (root / "Main.lean").write_text("import Via\n")
    (root / "B.lean").write_text("module\n")
    (root / "Safe.lean").write_text("import B\n")
    code, connected = run(root, capsys, "connect")
    assert code == 0
    assert connected["note"].startswith("3 file(s) import modules whose Lake `needs`")
    assert "including A.lean" in connected["note"]
