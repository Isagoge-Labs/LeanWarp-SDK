"""CI is one command: --block, check --all, and connect --ephemeral with stop --delete."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from leanwarp_cloud import LeanWarpCloud, ProjectSession, SessionError, UsageError, cli
from leanwarp_cloud import session as session_module
from leanwarp_cloud import sources as sources_module
from leanwarp_cloud.errors import ProjectError

from .test_session import Service

TEST_KEY = f"lw_test_{'a' * 32}.{'s' * 43}"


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
        failing = {name for name in files if "Bad" in name}
        return {
            "status": "failed" if failing else "ok",
            "passed": len(files) - len(failing),
            "failed": len(failing),
            "timed_out": 0,
            "infrastructure_failures": 0,
            "not_checked": 0,
            "results": [
                {"file": name, "status": "error" if name in failing else "ok"} for name in files
            ],
        }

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


# --block


def test_block_waits_past_the_inline_limit_until_the_operation_ends(project, capsys):
    root, service = project
    assert run(root, capsys, "connect")[0] == 0
    service.pending_polls = 3
    code, result = run(root, capsys, "check", "Main.lean", "--block")
    assert result["state"] == "completed" and code == 0


def test_block_gives_up_at_the_execution_timeout_and_reports_it_running(
    project, capsys, monkeypatch
):
    root, service = project
    monkeypatch.setattr(session_module, "_BLOCK_GRACE_SECONDS", 0.5)
    run(root, capsys, "connect")
    service.pending_polls = 1_000_000
    code, result = run(root, capsys, "check", "Main.lean", "--block", "--execution-timeout", "1")
    assert code == 3 and result["running"] is True and result["operation_id"]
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
        (("check", "Main.lean", "--block", "--draft"), None),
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
    service.pending_polls = 1
    allowed = waits(monkeypatch)
    run(root, capsys, *arguments)
    body = json.loads(next(r.content for r in reversed(service.requests) if r.method == "POST"))
    assert body.get("timeout_seconds") == limit
    # Without one, the service's default for the kind, at most 600 seconds.
    assert allowed == [(limit or 600) + 300]


@pytest.mark.parametrize(
    "arguments",
    [
        ("check", "Main.lean", "--block", "--wait", "5"),
        ("wait", "--block", "--timeout", "5"),
        ("wait", "--execution-timeout", "5"),
        ("check",),
        ("check", "Main.lean", "--all"),
        ("check", "--all", "--wait", "5"),
        ("check", "Main.lean", "--file-timeout", "90"),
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


def test_check_all_splits_the_project_into_batches_and_combines_them(project, capsys):
    root, service = project
    many_files(root, 130)
    run(root, capsys, "connect")
    code, report = run(root, capsys, "check", "--all")
    assert code == 0 and report["success"] is True
    batches = [
        json.loads(r.content)["payload"]["files"]
        for r in service.requests
        if r.method == "POST" and r.url.path.endswith(("/run", "/operations"))
    ]
    assert [len(batch) for batch in batches] == [64, 64, 2]
    assert sorted(name for batch in batches for name in batch) == sorted(
        f"F{n:03}.lean" for n in range(130)
    )
    assert (report["files"], report["passed"], report["failed"]) == (130, 130, 0)
    assert len(report["results"]) == 130 and len(report["operations"]) == 3
    assert all("result" not in operation for operation in report["operations"])


@pytest.mark.parametrize("edit", [None, "between", "during"])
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
        if edit == "between" and service.batches == 0:
            (root / "F007.lean").write_text("theorem t7 : True := by trivial\n")
        return answer(body)

    service.result_for = edited_after_the_first
    statuses = sources_module._statuses
    edited: list[str] = []

    def edited_once_looked_at(*args: Any) -> Any:
        # Before the second batch, just after a pass looks at a file of that batch.
        for item in statuses(*args):
            yield item
            if (edit, service.batches, item[0], edited) == ("during", 1, "F064.lean", []):
                edited.append(item[0])
                (root / "F064.lean").write_text("theorem t64 : True := by trivial\n")

    monkeypatch.setattr(sources_module, "_statuses", edited_once_looked_at)
    code, report = run(root, capsys, "check", "--all")
    if edit is None:
        # One scan for three batches: the later ones only look at each file's status.
        assert code == 0 and report["passed"] == 130 and len(reads) == 130
    else:
        # Only the changed file is read again, and the rest of the run stops.
        changed = "F007.lean" if edit == "between" else "F064.lean"
        assert (report["passed"], report["not_checked"]) == (64, 66)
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
    assert {entry["file"] for entry in report["results"]} == {
        f"F{n:03}.lean" for n in range(64, 70)
    }


def test_check_all_preserves_valid_partial_results_in_any_order(project, capsys):
    root, service = project
    many_files(root, 70)
    run(root, capsys, "connect")
    plain = service._results

    def partial(body):
        result = plain(body)
        if service.batches == 1:
            result.update(status="incomplete", passed=63, timed_out=1)
            result["results"][0]["status"] = "timeout"
        result["results"].reverse()
        return result

    service.result_for = partial
    code, report = run(root, capsys, "check", "--all")
    # The file that timed out among the others is checked again alone, and passes.
    assert code == 0 and report["success"] is True and service.batches == 3
    assert (report["passed"], report["timed_out"], report["not_checked"]) == (70, 0, 0)
    assert len(report["results"]) == 70 and len(report["operations"]) == 3
    assert [entry for entry in report["results"] if entry.get("rechecked")] == [
        {"file": "F000.lean", "status": "ok", "rechecked": True}
    ]


def test_check_all_tries_retryable_failures_again_and_tells_its_progress(project, capsys):
    root, service = project
    many_files(root, 4)
    run(root, capsys, "connect")
    capsys.readouterr()
    memory = {"kind": "memory_limit", "retryable": True}
    first = {
        # Retryable: a larger worker may pass it.
        "F000.lean": ("infrastructure_failure", memory),
        # Not retryable: running it again cannot succeed.
        "F001.lean": ("infrastructure_failure", {"kind": "internal", "retryable": False}),
        # Out of its own time beside the others, and alone too.
        "F002.lean": ("timeout", None),
        # Retryable, and alone at the largest worker: no further try can succeed.
        "F003.lean": ("infrastructure_failure", memory),
    }
    alone = {
        "F000.lean": ("ok", None),
        "F002.lean": ("timeout", None),
        "F003.lean": ("infrastructure_failure", {**memory, "retryable": False}),
    }
    counted = {
        "ok": "passed",
        "timeout": "timed_out",
        "infrastructure_failure": "infrastructure_failures",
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
        counts = dict.fromkeys(
            ["passed", "failed", "timed_out", "infrastructure_failures", "not_checked"], 0
        )
        for row in rows:
            counts[counted[row["status"]]] += 1
        status = "ok" if counts["passed"] == len(files) else "incomplete"
        return {"status": status, **counts, "results": rows}

    service.result_for = batch
    code = cli.main(["--project", str(root), "check", "--all"])
    output = capsys.readouterr()
    report = json.loads(output.out)
    everything = ["F000.lean", "F001.lean", "F002.lean", "F003.lean"]
    sent = [
        json.loads(r.content)["payload"]["files"]
        for r in service.requests
        if r.method == "POST" and r.url.path.endswith(("/run", "/operations"))
    ]
    # Each retryable failure and the shared timeout are sent again alone, once.
    assert sent == [everything, ["F000.lean"], ["F002.lean"], ["F003.lean"]]
    rows = {row["file"]: row for row in report["results"]}
    assert rows["F000.lean"] == {"file": "F000.lean", "status": "ok", "rechecked": True}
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
    assert output.err.splitlines() == [
        "leanwarp: 4 of 4 files done: 0 passed, 0 failed, 4 without a verdict",
        *3 * ["leanwarp: 4 of 4 files done: 1 passed, 0 failed, 3 without a verdict"],
    ]
    # At the most a file can have, a longer time is not offered.
    report = run(root, capsys, "check", "--all", "--file-timeout", "300")[1]
    assert "the most a file can have" in report["hint"]
    assert "--file-timeout" not in report["hint"]


def test_check_all_leaves_files_its_time_limit_cut_off_not_checked(project, capsys):
    root, service = project
    many_files(root, 6)
    run(root, capsys, "connect")
    cut_off = {"kind": "time_limit", "retryable": True}

    def finished_one(body: dict[str, Any]) -> dict[str, Any]:
        if body["kind"] != "check_files":
            return {"status": "ok", "diagnostics": []}
        files = body["payload"]["files"]
        rows = [{"file": files[0], "status": "ok"}] + [
            {"file": name, "status": "not_checked", "failure": cut_off} for name in files[1:]
        ]
        counts = {"passed": 1, "failed": 0, "timed_out": 0, "infrastructure_failures": 0}
        return {"status": "incomplete", **counts, "not_checked": 5, "results": rows}

    service.result_for = finished_one
    code, report = run(root, capsys, "check", "--all")
    sent = [
        json.loads(r.content)["payload"]["files"]
        for r in service.requests
        if r.method == "POST" and r.url.path.endswith(("/run", "/operations"))
    ]
    # The batch's time limit, not the files, stopped them: none is sent again alone.
    assert code == 4 and len(sent) == 1 and len(sent[0]) == 6
    assert (report["passed"], report["not_checked"]) == (1, 5)
    assert not any(entry.get("rechecked") for entry in report["results"])


def test_check_all_reports_an_operation_that_outlived_its_wait(project, capsys, monkeypatch):
    root, service = project
    monkeypatch.setattr(session_module, "_BLOCK_GRACE_SECONDS", 0.5)
    many_files(root, 70)
    run(root, capsys, "connect")
    service.pending_polls = 1_000_000
    code, report = run(root, capsys, "check", "--all", "--execution-timeout", "1")
    assert code == 3 and report["success"] is None and report["running"]
    assert report["not_checked"] == 70 and service.batches == 1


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
        service.pending_polls, polled[:] = 1, []
        assert run(root, capsys, "check", "Main.lean", "--wait", "5")[0] == 0
        for folder in (root, gone):
            cache = json.loads((folder / ".leanwarp/cache.json").read_text())
            assert cache.get("finished_operation") is None
        shutil.rmtree(root)
        gone.rename(root)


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


def marks(root: Path) -> list[Path]:
    """Every ephemeral mark this project's folder holds, whatever its name."""
    return sorted((root / ".leanwarp").glob("ephemeral*"))


def test_a_mark_that_names_no_workspace_authorises_nothing(project, capsys):
    root, service = project
    run(root, capsys, "connect")
    # An empty mark, such as an earlier release wrote, under any name it may have.
    for name in ("ephemeral", "ephemeral.json"):
        (root / ".leanwarp" / name).write_text("")
    assert run(root, capsys, "stop", "--delete")[0] == 2
    assert service.deleted == []


def serving_shared(service: CIService, monkeypatch) -> None:
    """Let the fake also serve a second workspace, `shared`, with the same files."""
    handle = service.handle

    def handled(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/workspaces/shared"):
            return httpx.Response(
                200,
                json={
                    "workspace_id": "shared",
                    "state": "stopped",
                    "generation": 1,
                    "environment_id": "e",
                },
            )
        if request.method == "GET" and request.url.path.endswith("/workspaces/shared/files"):
            listed = handle(request).json()
            return httpx.Response(200, json={**listed, "workspace_id": "shared"})
        if request.method == "GET" and request.url.path.endswith("/workspaces/w"):
            return httpx.Response(
                200, json={"workspace_id": "w", "state": "stopped", "generation": 1}
            )
        return handle(request)

    monkeypatch.setattr(service, "handle", handled)


def test_a_mark_left_from_an_earlier_workspace_authorises_nothing(project, capsys, monkeypatch):
    root, service = project
    serving_shared(service, monkeypatch)
    run(root, capsys, "connect", "--ephemeral")
    left = {path.name: path.read_bytes() for path in marks(root)}
    assert left
    assert run(root, capsys, "disconnect")[0] == 0
    assert marks(root) == []
    attached = run(root, capsys, "connect", "--workspace", "shared")
    assert attached[0] == 0, attached
    # The earlier workspace's mark comes back, as a restored or copied folder would bring it.
    for name, content in left.items():
        (root / ".leanwarp" / name).write_bytes(content)
    code, result = run(root, capsys, "stop", "--delete")
    assert code == 2 and "connect --ephemeral" in result["message"]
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
    assert run(root, capsys, "check", "Main.lean")[0] == 2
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
    assert run(root, capsys, "check", "Main.lean")[0] == 2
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
    ],
)
def test_check_all_counts_every_status_and_exits_on_the_decision(
    project, capsys, entries, status, code
):
    root, service = project
    many_files(root, len(entries))
    run(root, capsys, "connect")
    counted = {
        "ok": "passed",
        "error": "failed",
        "rejected": "failed",
        "timeout": "timed_out",
        "infrastructure_failure": "infrastructure_failures",
        "not_checked": "not_checked",
    }

    statuses: dict[str, str] = {}

    def batch(body: dict[str, Any]) -> dict[str, Any]:
        if body["kind"] != "check_files":
            return {"status": "ok", "diagnostics": []}
        files = body["payload"]["files"]
        # Each file's own answer, alone or among the others.
        statuses.update(zip(files, entries, strict=False) if not statuses else ())
        answers = [statuses[name] for name in files]
        counts = dict.fromkeys(counted.values(), 0)
        for entry in answers:
            counts[counted[entry]] += 1
        return {
            "status": status if len(files) == len(entries) else "incomplete",
            **counts,
            "results": [{"file": name, "status": statuses[name]} for name in files],
        }

    service.result_for = batch
    exit_code, report = run(root, capsys, "check", "--all")
    assert exit_code == code and report["status"] == status
    totals = [report[name] for name in sorted(set(counted.values()))]
    assert sum(totals) == report["files"] == len(entries)
    assert report["timed_out"] == entries.count("timeout")
    # A timeout stands only once the file timed out alone as well; one that was alone
    # in its batch already did.
    shared = len(entries) > 1
    timeouts = [row for row in report["results"] if row["status"] == "timeout"]
    assert all(bool(row.get("rechecked")) == shared for row in timeouts)
    assert len(report["operations"]) == 1 + shared * len(timeouts)
    assert report["infrastructure_failures"] == entries.count("infrastructure_failure")


# A batch the spending cap stopped, as the API serializes one that keeps its rows.
BUDGET_STOPPED = Path(__file__).parent / "fixtures/budget-stopped-batch.json"


@pytest.mark.parametrize("kept", [True, False])
def test_a_batch_the_spending_cap_stopped_shows_the_rows_it_kept(
    project, capsys, monkeypatch, kept
):
    """Its rows count where the API keeps them; an API that keeps none leaves every
    file of the batch `not_checked`. Either way the batches stop there."""
    root, service = project
    for name in ("A", "Bad", "Zeta", "Zoo"):
        (root / f"{name}.lean").write_text(f"theorem {name.lower()} : True := trivial\n")
    monkeypatch.setattr(session_module, "MAX_BATCH_FILES", 3)
    assert run(root, capsys, "connect")[0] == 0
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
    code, shown = run(root, capsys, "check-files", "A.lean", "Bad.lean", "Main.lean")
    # check-files shows the failure with the rows it kept, and no verdict.
    assert code == 4
    assert (shown["state"], shown["error_code"]) == ("failed", "leanwarp_budget_exceeded")
    rows = (shown["result"] or {}).get("result", {}).get("results")
    assert rows == (recorded["result"]["result"]["results"] if kept else None)

    sent = len(service.receipts)
    code, report = run(root, capsys, "check", "--all")
    # One batch was sent: the cap would refuse the rest and any second look.
    assert len(service.receipts) == sent + 1
    assert report["stopped"].startswith("leanwarp_budget_exceeded: This workspace has reached")
    counts = [report[name] for name in ("passed", "failed", "not_checked")]
    if kept:
        assert counts == [1, 1, 3] and code == 1
        assert [(row["file"], row["status"]) for row in report["results"]] == [
            ("A.lean", "ok"),
            ("Bad.lean", "error"),
            ("Main.lean", "not_checked"),
        ]
    else:
        assert counts == [0, 0, 5] and code == 4 and report["results"] == []
