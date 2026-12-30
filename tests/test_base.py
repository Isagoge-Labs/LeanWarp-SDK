"""A Lake project's base, and the changes a workspace holds over it."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import stat
import subprocess
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from leanwarp_cloud import LeanWarpCloudError, ProjectSession, SessionError
from leanwarp_cloud import client as client_module
from leanwarp_cloud import environment as environment_module
from leanwarp_cloud import session as session_module
from leanwarp_cloud import sources as sources_module
from leanwarp_cloud.errors import LeanWarpTransportError, ProjectError, UsageError
from leanwarp_cloud.project import project_lean_options
from leanwarp_cloud.session import project_upload_plan
from leanwarp_cloud.sources import (
    Listing,
    _path_problem,
    module_path_problem,
    plan_upload,
    project_base,
    read_sources,
)

from .test_session import TOOLCHAIN, Service, mock_cloud, uploaded

FILES = {
    "P.lean": "import P.A\n",
    "P/A.lean": "def a := 1\n",
    "P/B.lean": "def b := 2\n",
    "scripts/run-it.lean": "def main := 3\n",
}


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def write_project(root: Path) -> Path:
    root.mkdir()
    (root / "lean-toolchain").write_text(TOOLCHAIN + "\n")
    (root / "lakefile.toml").write_text('name = "p"\n')
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"p","packages":[]}')
    for name, text in FILES.items():
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text(text)
    return root


def write_plain(root: Path) -> Path:
    root.mkdir()
    (root / "lean-toolchain").write_text(TOOLCHAIN + "\n")
    (root / "Main.lean").write_text("theorem t : True := by trivial\n")
    return root


@pytest.fixture
def lake(tmp_path: Path):
    root = write_project(tmp_path / "project")
    service = Service()
    with mock_cloud(service.handle, retries=0) as cloud:
        yield root, service, cloud, ProjectSession(cloud, root)


def passed(body: dict[str, Any]) -> dict[str, Any]:
    """A batch's answer, or a single file's, when every file it names passed."""
    files = body["payload"].get("files") or [body["payload"]["file"]]
    return {
        "status": "ok",
        **dict.fromkeys(
            ("failed", "unchecked_packages", "timed_out", "infrastructure_failures"), 0
        ),
        "not_checked": 0,
        "passed": len(files),
        "results": [{"file": name, "status": "ok"} for name in files],
    }


def sent(service: Service, route: str) -> list[dict[str, Any]]:
    return [
        json.loads(request.content)
        for request in service.requests
        if request.method in {"POST", "PUT"} and request.url.path.endswith(route)
    ]


def test_each_change_to_the_project_is_exactly_one_change_to_the_base(lake):
    root, service, _, session = lake
    connected = session.connect()
    assert connected["environment"]["base"]["sha256"] == service.base_sha256
    # The base, sent once with its list last; the workspace holds nothing of it.
    (body,) = sent(service, "/environments")[-1:]
    assert (body["base"], body["base_action"], body["project"]["name"]) == ("default", "first", "p")
    listed = {name: [sha256(text), len(text)] for name, text in FILES.items()}
    assert json.loads(service.blobs[body["project"]["sha256"]]) == {"schema": 1, "files": listed}
    session.sync()
    assert service.sources == {} and service.revision == 0

    def synced(**expected: Any) -> None:
        session.sync()
        update = sent(service, "/files")[-1]
        update.pop("expected_revision")
        assert update == {"files": {}, "delete_paths": [], **expected}
        # A sync with nothing left to say says nothing.
        revision = service.revision
        session.sync()
        assert service.revision == revision

    (root / "P/A.lean").write_text("def a := 10\n")
    synced(files={"P/A.lean": "def a := 10\n"})
    (root / "P/C.lean").write_text("def c := 4\n")
    synced(files={"P/C.lean": "def c := 4\n"})
    (root / "scripts/run-it.lean").unlink()
    synced(delete_paths=["scripts/run-it.lean"])
    (root / "P/B.lean").rename(root / "P/D.lean")
    synced(files={"P/D.lean": FILES["P/B.lean"]}, delete_paths=["P/B.lean"])
    assert service.sources == {
        "P/A.lean": "def a := 10\n",
        "P/C.lean": "def c := 4\n",
        "P/D.lean": FILES["P/B.lean"],
        "P/B.lean": None,
        "scripts/run-it.lean": None,
    }
    plan = project_upload_plan(root).public()
    assert (plan["limits"]["for"], plan["limits"]["files"]) == (
        "the files that differ from the base",
        1024,
    )
    assert [file["path"] for file in plan["files"]] == ["P/A.lean", "P/C.lean", "P/D.lean"]
    assert plan["deleted"] == ["P/B.lean", "scripts/run-it.lean"] and plan["notes"] == []
    # Without the saved listing every file is listed, and the preview says why.
    saved = (root / ".leanwarp/base.json").read_bytes()
    (root / ".leanwarp/base.json").unlink()
    plan = project_upload_plan(root).public()
    assert len(plan["files"]) == plan["project_files"] and plan["deleted"] == []
    assert plan["notes"] and "file list is missing" in plan["notes"][0]
    (root / ".leanwarp/base.json").write_bytes(saved)
    # Back to the base's bytes, and an added file removed: no changes any more.
    (root / "P/A.lean").write_text(FILES["P/A.lean"])
    (root / "P/C.lean").unlink()
    synced(restore_paths=["P/A.lean", "P/C.lean"])
    # A rename undone, by the next operation: the sources travel with it.
    (root / "P/D.lean").rename(root / "P/B.lean")
    (root / "scripts/run-it.lean").write_text(FILES["scripts/run-it.lean"])
    operation = session.submit("check", {"file": "P.lean"})
    restored = ["P/B.lean", "P/D.lean", "scripts/run-it.lean"]
    assert sent(service, "/run")[-1]["restore_paths"] == restored
    assert service.sources == {} and json.loads(session.path.read_text())["files"] == {}
    # A lakefile moved aside leaves it the Lake project its base was built from: its
    # script is no deletion.
    (root / "lakefile.toml").rename(root / "lakefile.moved")
    plan = project_upload_plan(root).public()
    assert (plan["files"], plan["deleted"], plan["problems"]) == ([], [], [])
    (root / "lakefile.moved").rename(root / "lakefile.toml")
    # A result that names another base is not this project's.
    assert operation["base_sha256"] == service.base_sha256
    service.operation = {**service.operation, "base_sha256": "0" * 64}
    with pytest.raises(SessionError, match="different operation"):
        session.wait()
    with pytest.raises(SessionError, match="another base"):
        session.status(operation_id=operation["operation_id"])
    # Nor is one that names none.
    del service.operation["base_sha256"]
    with pytest.raises(SessionError, match="different operation"):
        session.wait()


def test_check_all_checks_the_base_modules_and_what_changed_since(lake, monkeypatch):
    root, service, _, session = lake
    # Of the base's files in sorted order, its build's modules are the first three.
    service.check_identity = "same"
    service.environment["project"] = {
        "modules": 3,
        "built": 3,
        "readers": 0,
        "module_files": "4A==",
        "built_files": "4A==",
    }
    connected = session.connect()
    # Which files they are is for `check --all`, not for reading.
    assert connected["environment"]["project"] == {"modules": 3, "built": 3, "readers": 0}

    service.result_for = passed
    report = session.check_all()
    assert (report["status"], report["files"], report["passed"]) == ("ok", 3, 3)
    assert report["outside_build"] == 1 and "cannot_check" not in report
    assert session.check_all()["cached"] == 3
    # A pass recorded earlier cannot be used with incomplete attribution. The build
    # may have counted zero readers because it could attribute no reads at all.
    build = service.environment["project"]
    for changes in (
        {"readers": None},
        {"built": 0, "excluded": 3},
        {"built": 0},
        {"built": 2, "excluded": 1},
    ):
        service.environment["project"] = {**build, **changes}
        assert session.check_all()["cached"] == 0
    service.environment["project"] = build
    # A file added, or one outside the build changed, since the base is checked too.
    (root / "P/New.lean").write_text("def n := 5\n")
    (root / "scripts/run-it.lean").write_text("def main := 4\n")
    report = session.check_all()
    assert (report["files"], report["passed"], report["outside_build"]) == (5, 4, 0)
    assert report["cannot_check"] == ["scripts/run-it.lean"]
    assert report["not_checked"] == 1 and len(report["results"]) == report["files"]
    skipped = report["results"][-1]
    assert (skipped["file"], skipped["status"]) == ("scripts/run-it.lean", "not_checked")
    assert skipped["failure"]["kind"] == "module_path"
    assert "ASCII letters" in skipped["failure"]["message"]
    assert skipped["failure"]["retryable"] is False
    (root / "scripts/run-it.lean").write_text(FILES["scripts/run-it.lean"])
    # Every file, as asked, or where the environment does not say which are its modules.
    report = session.check_all(every_file=True)
    assert (report["files"], report["passed"], "outside_build" in report) == (5, 4, False)
    for named in ("4A", "4AA=", None):
        service.environment["project"]["module_files"] = named
        report = session.check_all()
        assert (report["files"], "outside_build" in report) == (5, False)
    # Or where the key, limited to its workspace, may not read the environment.
    service.environment["project"]["module_files"] = "4A=="

    def denied(environment_id: str) -> dict[str, Any]:
        raise LeanWarpCloudError(403, "leanwarp_key_scope_denied", "denied")

    monkeypatch.setattr(session.cloud, "environment", denied)
    report = session.check_all()
    assert report["cached"] == session.check_all(every_file=True)["cached"] == 0
    assert (report["files"], "outside_build" in report) == (5, False)
    monkeypatch.undo()
    # A build that compiled no file of the project checks none, and that succeeds.
    (root / "P/New.lean").unlink()
    service.environment["project"]["module_files"] = "AA=="
    report = session.check_all()
    assert (report["status"], report["success"], report["files"]) == ("ok", True, 0)
    assert report["outside_build"] == 4 and report["operations"] == []


def test_a_file_below_a_library_source_directory_is_checked_where_the_build_says(lake):
    # A library with a hyphenated source directory: its `srcDir` is `vendor/arm-64`,
    # so Lean names its file below by the path from there, `Arm64.Decode`.
    root, service, cloud, session = lake
    vendored = "vendor/arm-64/Arm64/Decode.lean"
    (root / vendored).parent.mkdir(parents=True)
    (root / vendored).write_text("def d := 1\n")
    (root / "vendor/arm-64/lakefile.lean").write_text("import Lake\n")
    assert module_path_problem("vendor/arm-64/Sub/lakefile.lean", ["vendor/arm-64"]) is None
    (root / "vendor/other-dir/Arm64").mkdir(parents=True)
    (root / "vendor/other-dir/Arm64/Decode.lean").write_text("def o := 1\n")
    service.check_identity = "same"
    service.environment["project"] = {"modules": 4, "built": 4, "readers": 0}
    # As every key reads the workspace, and only once for each environment; and as
    # the environment's read names them beside its build report.
    service.source_dirs = service.environment["source_dirs"] = ["vendor/arm-64"]
    session.connect()
    service.result_for = passed
    # A draft of the module files reads the build report, and nothing more.
    before = len(service.requests)
    report = ProjectSession(cloud, root).check_all(strict=False)
    assert vendored in {row["file"] for row in report["results"] if row["status"] == "ok"}
    assert not [r for r in service.requests[before:] if r.url.path.endswith("/workspaces/w")]
    for strict in (True, False):
        report = session.check_all(every_file=True, strict=strict)
        assert vendored in {row["file"] for row in report["results"] if row["status"] == "ok"}
        # A directory of the same shape that no library names is still no module path.
        assert report["cannot_check"] == [
            "scripts/run-it.lean",
            "vendor/arm-64/lakefile.lean",
            "vendor/other-dir/Arm64/Decode.lean",
        ]
    assert session.submit("check_files", {"files": [vendored]})["state"]
    with pytest.raises(ProjectError, match=r"other-dir/Arm64/Decode\.lean cannot be checked"):
        session.submit("check", {"file": "vendor/other-dir/Arm64/Decode.lean"})
    # Connect's read of its capacity note aside.
    reads = [
        r.url.path
        for r in service.requests
        if r.method == "GET" and "capacity_note" not in r.url.params
    ]
    assert reads.count("/v1/leanwarp/workspaces/w") == 1
    # Without the build's word, as from an older API, it is not checked; until a read
    # names the directories.
    service.source_dirs = None
    del service.environment["source_dirs"]
    session = ProjectSession(cloud, root)
    assert vendored in session.check_all(every_file=True)["cannot_check"]
    with pytest.raises(ProjectError, match="a library's source directory"):
        session.submit("check", {"file": vendored})
    service.source_dirs = ["vendor/arm-64"]
    assert session.submit("check", {"file": vendored})["state"]
    # Nothing under a reserved library root is checked, whatever the build says.
    assert "reserved" in str(module_path_problem("Mathlib/A.lean", ("Mathlib",)))


def test_check_files_names_each_file_the_workspace_will_not_hold(lake):
    root, service, _, session = lake
    session.connect()
    (root / ".leanwarpignore").write_text("P/Ignored.lean\n")
    (root / "P/Ignored.lean").write_text("def i := 1\n")
    (root / "P/A.lean").unlink()
    # A file only the workspace has, such as a teammate's, is one of its files.
    service.sources["P/Theirs.lean"] = "def t := 1\n"
    files = ["P/B.lean", "P/A.lean", "P/Nope.lean", "P/Ignored.lean", "P/Theirs.lean"]
    sent = len(service.requests)
    with pytest.raises(ProjectError) as refused:
        session.submit("check_files", {"files": files})
    assert str(refused.value).startswith(
        "not a file of this project: P/A.lean (not in this folder either), P/Nope.lean (not "
        "in this folder either), P/Ignored.lean."
    )
    assert not any(request.method != "GET" for request in service.requests[sent:])
    # One file's operation is refused so too, with the closest name when one is close.
    with pytest.raises(
        ProjectError, match=r"P/Bx\.lean \(not in this folder either; did you mean P/B\.lean\?\)"
    ):
        session.submit("check", {"file": "P/Bx.lean"})
    session.submit("check_files", {"files": ["P/B.lean", "P/Theirs.lean"]})
    # A file added since the base and synced, then removed here: the sync takes it away.
    (root / "P/Added.lean").write_text("def a2 := 1\n")
    session.submit("check_files", {"files": ["P/Added.lean"]})
    (root / "P/Added.lean").unlink()
    with pytest.raises(
        ProjectError,
        match=r"^not a file of this project: P/Added\.lean \(not in this folder either\)\.",
    ):
        session.submit("check_files", {"files": ["P/Added.lean"]})


def test_check_all_vouches_only_for_batches_run_on_its_base(lake, monkeypatch):
    root, service, _, session = lake
    session.connect()

    service.result_for = passed
    # A timeout no batch could take refuses before an edit is published.
    (root / "P/A.lean").write_text("def a := 9\n")
    with pytest.raises(UsageError, match="execution timeout"):
        session.check_all(timeout_seconds=0)
    with pytest.raises(UsageError, match="file timeout"):
        session.check_all(file_timeout=301)
    # The service's rule: 60 s of operation leave 29.5 s for each file.
    with pytest.raises(UsageError, match="at most 29"):
        session.check_all(timeout_seconds=60, file_timeout=30)
    assert service.revision == 0
    (root / "P/A.lean").write_text(FILES["P/A.lean"])
    report = session.check_all(timeout_seconds=60, file_timeout=29)
    assert (report["passed"], report["not_checked"]) == (3, 1)
    assert report["cannot_check"] == ["scripts/run-it.lean"]
    # A file added after the files are listed is checked with them or not at all, and
    # no batch is sent that the report would not count.
    synced = session._sync

    def adding(state: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        result = synced(state, **kwargs)
        (root / "P/New.lean").write_text("def n := 5\n")
        return result

    monkeypatch.setattr(session, "_sync", adding)
    report = session.check_all()
    assert (report["status"], report["passed"], report["files"]) == ("incomplete", 0, 4)
    assert report["operations"] == [] and report["not_checked"] == 4
    monkeypatch.undo()
    (root / "P/New.lean").unlink()
    monkeypatch.setattr(session_module, "MAX_BATCH_FILES", 1)
    submit = session.submit_and_wait
    # Another checkout, its journal the same, or a link that loops, put at the path
    # after a batch: no later batch is of it, and the report keeps what ran.
    aside = root.with_name("aside")
    for put in ("copy", "loop"):

        def swapping(*args: Any, **kwargs: Any) -> dict[str, Any]:
            result = submit(*args, **kwargs)
            if args[1]["files"] == ["P/A.lean"]:
                root.rename(aside)
                if put == "copy":  # noqa: B023
                    shutil.copytree(aside, root)
                else:
                    root.symlink_to(root)
            return result

        monkeypatch.setattr(session, "submit_and_wait", swapping)
        report = session.check_all()
        assert (report["passed"], report["not_checked"]) == (2, 2)
        assert len(report["operations"]) == 2 and "stopped" in report
        if root.is_symlink():
            root.unlink()
        else:
            shutil.rmtree(root)
        aside.rename(root)
    # Another checkout took the project's path as the next batch took the lock.
    kept = client_module.Pin.__dict__["check"]

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise ProjectError("the project's folder moved")

    def checking(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = submit(*args, **kwargs)
        monkeypatch.setattr(client_module.Pin, "check", refuse)
        return result

    monkeypatch.setattr(session, "submit_and_wait", checking)
    report = session.check_all()
    assert (report["passed"], report["not_checked"], len(report["operations"])) == (1, 3, 1)
    assert report["stopped"] == "the project's folder moved"
    monkeypatch.setattr(client_module.Pin, "check", kept)
    # ... or once the next batch holds the lock, before it records its request.
    guard = session._in_folder

    def refusing() -> None:
        raise ProjectError("the project's folder moved")

    # ... or as its lock writes the account's cache again.
    for cached in (True, False):

        def holding(*args: Any, **kwargs: Any) -> dict[str, Any]:
            result = submit(*args, **kwargs)
            if not cached:  # noqa: B023
                session.cache.unlink()
            monkeypatch.setattr(session, "_in_folder", refusing)
            return result

        monkeypatch.setattr(session, "submit_and_wait", holding)
        report = session.check_all()
        assert (report["passed"], report["not_checked"], len(report["operations"])) == (1, 3, 1)
        assert report["stopped"] == "the project's folder moved"
        monkeypatch.setattr(session, "_in_folder", guard)
    # ... or as its accepted request is recorded: the journal keeps it, to recover.
    send, sends = session.cloud.submit, []

    def accepting(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = send(*args, **kwargs)
        sends.append(result)
        if len(sends) == 2:
            monkeypatch.setattr(session, "_in_folder", refusing)
        return result

    monkeypatch.setattr(session, "submit_and_wait", submit)
    monkeypatch.setattr(session.cloud, "submit", accepting)
    report = session.check_all()
    assert (report["passed"], report["not_checked"], len(report["operations"])) == (1, 3, 1)
    assert json.loads(session.path.read_text())["pending"]["method"] == "submit"
    monkeypatch.setattr(session, "_in_folder", guard)
    monkeypatch.setattr(session.cloud, "submit", send)
    session.recover()

    # Another command reconnected to a new workspace between batches: no batch goes
    # there, though its revision is the same number.
    def moved(workspace: str) -> str:
        state = json.loads(session.path.read_text())
        session.path.write_text(json.dumps({**state, "workspace_id": workspace}))
        return str(state["workspace_id"])

    left: list[str] = []
    settle = session._settle
    replayed: list[str] = []

    def reconnecting(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = submit(*args, **kwargs)
        left.append(moved("w2"))
        return result

    def settling(state: dict[str, Any]) -> Any:
        if left:
            # What the other command left pending is not replayed for this report.
            replayed.append(state["workspace_id"])
        return settle(state)

    monkeypatch.setattr(session, "submit_and_wait", reconnecting)
    monkeypatch.setattr(session, "_settle", settling)
    report = session.check_all()
    assert (report["passed"], report["not_checked"], len(report["operations"])) == (1, 3, 1)
    assert replayed == []
    monkeypatch.setattr(session, "_settle", settle)
    moved(left[0])
    # ... or just after the files were synced: the batches stay with the workspace synced.
    locked, exits = session._locked, []

    @contextlib.contextmanager
    def releasing(folder: Any = None) -> Iterator[dict[str, Any]]:
        with locked(folder) as state:
            yield state
        if not exits:
            exits.append(moved("w2"))

    monkeypatch.setattr(session, "_locked", releasing)
    report = session.check_all()
    assert (report["passed"], report["not_checked"], report["operations"]) == (0, 4, [])
    monkeypatch.setattr(session, "_locked", locked)
    moved(exits[0])
    # Another command disconnected between batches, or while the first was queued: the
    # report says what was checked.
    connected: list[str] = []

    def disconnecting(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = submit(*args, **kwargs)
        connected.append(session.path.read_text())
        session._forget(json.loads(connected[0]))
        return {**result, "state": "queued", "result": None}

    monkeypatch.setattr(session, "submit_and_wait", disconnecting)
    report = session.check_all()
    assert (report["passed"], report["not_checked"], len(report["operations"])) == (1, 3, 1)
    session.path.write_text(connected[0])

    # Another checkout synced the workspace between batches.
    def conflicting(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = submit(*args, **kwargs)
        service.reject = True
        return result

    monkeypatch.setattr(session, "submit_and_wait", conflicting)
    report = session.check_all()
    assert (report["passed"], report["not_checked"], len(report["operations"])) == (1, 3, 1)
    # Counted without the file no run checks, which `cannot_check` names.
    assert report["cannot_check"] == ["scripts/run-it.lean"]
    assert report["stopped"].startswith(
        "a project file changed since this check began, so it checked no more batches: 2 "
        "file(s) were not checked."
    )

    # ... and another folder took the project's path as the refusal came back.
    def refused(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return send(*args, **kwargs)
        except LeanWarpCloudError:
            monkeypatch.setattr(session, "_in_folder", refusing)
            raise

    monkeypatch.setattr(session.cloud, "submit", refused)
    report = session.check_all()
    assert (report["passed"], report["not_checked"], len(report["operations"])) == (1, 3, 1)
    assert json.loads(session.path.read_text())["pending"]["method"] == "submit"
    monkeypatch.setattr(session, "_in_folder", guard)
    monkeypatch.setattr(session.cloud, "submit", send)
    with contextlib.suppress(LeanWarpCloudError):
        session.recover()
    # A configuration file damaged between batches: the report names the file that
    # stopped the rest.
    lakefile = (root / "lakefile.toml").read_text()
    manifest = (root / "lake-manifest.json").read_text()
    configuration = ("lakefile.toml", "lake-manifest.json", "lean-toolchain")
    kept = {name: (root / name).read_bytes() for name in configuration}

    def relinking(path: Path) -> None:
        (root / "lock.json").write_text(manifest)
        path.unlink()
        path.symlink_to("lock.json")

    for name, damage in (
        # The lakefile changed.
        ("lakefile.toml", lambda path: path.write_text(lakefile + 'version = "0.2.0"\n')),
        # The lockfile gone: the configuration cannot be read.
        ("lake-manifest.json", lambda path: path.unlink(missing_ok=True)),
        # A toolchain file that is not text.
        ("lean-toolchain", lambda path: path.write_bytes(b"\xff\n")),
        # A lockfile that became a link.
        ("lake-manifest.json", relinking),
    ):

        def damaging(
            *args: Any,
            damage: Callable[[Path], object] = damage,
            path: Path = root / name,
            **kwargs: Any,
        ) -> Any:
            result = submit(*args, **kwargs)
            damage(path)
            return result

        monkeypatch.setattr(session, "submit_and_wait", damaging)
        report = session.check_all()
        assert (report["passed"], report["not_checked"], len(report["operations"])) == (1, 3, 1)
        assert name in report["stopped"]
        # Unlinked first, so a link is replaced rather than written through.
        (root / name).unlink(missing_ok=True)
        (root / "lock.json").unlink(missing_ok=True)
        (root / name).write_bytes(kept[name])
    # Another command held the project when a later batch was to be sent.
    sent_batches: list[int] = []
    refusals = [
        SessionError("another LeanWarp command is using this project", code="project_busy"),
        SessionError("the previous operation is still running", code="operation_running"),
        LeanWarpCloudError(409, "workspace_busy", "the workspace is busy"),
    ]
    for refusal in refusals:
        sent_batches.clear()

        def busy(*args: Any, refusal: Exception = refusal, **kwargs: Any) -> dict[str, Any]:
            sent_batches.append(1)
            if len(sent_batches) > 1:
                raise refusal
            return submit(*args, **kwargs)

        monkeypatch.setattr(session, "submit_and_wait", busy)
        report = session.check_all()
        assert (report["passed"], report["not_checked"], len(report["operations"])) == (1, 3, 1)
        assert report["stopped"] == str(refusal)
    # The lockfile gone while a batch was prepared.
    settle, armed = session._settle, []

    def arming(*args: Any, **kwargs: Any) -> dict[str, Any]:
        armed.append(True)
        return submit(*args, **kwargs)

    def unlocking_late(state: dict[str, Any]) -> Any:
        if len(armed) > 1:
            (root / "lake-manifest.json").unlink(missing_ok=True)
        return settle(state)

    monkeypatch.setattr(session, "submit_and_wait", arming)
    monkeypatch.setattr(session, "_settle", unlocking_late)
    report = session.check_all()
    assert (report["passed"], report["not_checked"], "lake-manifest" in report["stopped"]) == (
        1,
        3,
        True,
    )
    monkeypatch.setattr(session, "_settle", settle)
    (root / "lake-manifest.json").write_text(manifest)
    # ... or before a batch's request was sent again: the journal keeps it to recover.
    send, sends = session.cloud.submit, []

    def resending(**kwargs: Any) -> dict[str, Any]:
        sends.append(True)
        if len(sends) > 1:
            (root / "lake-manifest.json").unlink(missing_ok=True)
            for cloud, check in client_module._RESEND_CHECK.get():
                if cloud is session.cloud:
                    check()
        return send(**kwargs)

    monkeypatch.setattr(session.cloud, "submit", resending)
    monkeypatch.setattr(session, "submit_and_wait", submit)
    report = session.check_all()
    assert (report["passed"], report["not_checked"], "lake-manifest" in report["stopped"]) == (
        1,
        3,
        True,
    )
    state = json.loads(session.path.read_text())
    assert state["pending"]["method"] == "submit"
    session.path.write_text(json.dumps({**state, "pending": None}))
    monkeypatch.setattr(session.cloud, "submit", send)
    (root / "lake-manifest.json").write_text(manifest)
    # ... or before another command's request was settled for a batch.
    left_pending = state["pending"]

    def leaving(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = submit(*args, **kwargs)
        journal = json.loads(session.path.read_text())
        session.path.write_text(json.dumps({**journal, "pending": left_pending}))
        return result

    sends.clear()
    monkeypatch.setattr(session.cloud, "submit", resending)
    monkeypatch.setattr(session, "submit_and_wait", leaving)
    report = session.check_all()
    assert (report["passed"], report["not_checked"], "lake-manifest" in report["stopped"]) == (
        1,
        3,
        True,
    )
    state = json.loads(session.path.read_text())
    assert state["pending"]["idempotency_key"] == left_pending["idempotency_key"]
    session.path.write_text(json.dumps({**state, "pending": None}))
    monkeypatch.setattr(session.cloud, "submit", send)
    (root / "lake-manifest.json").write_text(manifest)
    # A lakefile edited and put back while a batch is prepared: the options sent are
    # those of the lakefile the environment was judged by.
    source_update, read_inputs = session._source_update, session._inputs
    sent: list[dict[str, Any]] = []
    request = session._request

    def updating(state: dict[str, Any], **kwargs: Any) -> Any:
        result = source_update(state, **kwargs)
        (root / "lakefile.toml").write_text(lakefile + "[leanOptions]\nautoImplicit = true\n")
        return result

    def restoring(state: Any = None) -> Any:
        (root / "lakefile.toml").write_text(lakefile)
        return read_inputs(state)

    def recording(state: Any, action: str, body: dict[str, Any], **kwargs: Any) -> Any:
        sent.append(body)
        return request(state, action, body, **kwargs)

    monkeypatch.setattr(session, "submit_and_wait", submit)
    monkeypatch.setattr(session, "_source_update", updating)
    monkeypatch.setattr(session, "_inputs", restoring)
    monkeypatch.setattr(session, "_request", recording)
    report = session.check_all()
    assert (report["passed"], len(sent)) == (3, 3)
    assert all("lean_options" not in body["payload"] for body in sent)
    for name in ("_source_update", "_inputs", "_request"):
        monkeypatch.delattr(session, name)
    # A batch another command ran after reconnecting to another base checked nothing
    # this report can vouch for.
    monkeypatch.setattr(
        session,
        "submit_and_wait",
        lambda *args, **kwargs: {**submit(*args, **kwargs), "base_sha256": "0" * 64},
    )
    report = session.check_all()
    assert (report["status"], report["passed"], report["not_checked"]) == ("incomplete", 0, 4)
    # A project of files that are no modules still gets its report.
    for name in ("P.lean", "P/A.lean", "P/B.lean"):
        (root / name).unlink()
    report = session.check_all()
    assert (report["files"], report["not_checked"]) == (1, 1)


def test_a_refused_run_adopts_its_upload_only_beside_nothing_it_knows(lake, monkeypatch):
    root, service, _, session = lake
    session.connect()
    (root / "P/A.lean").write_text("def a := 10\n")
    service.reject_submission = True
    with pytest.raises(LeanWarpCloudError):
        session.submit("check", {"file": "P.lean"})
    assert json.loads(session.path.read_text())["revision"] == service.revision == 1
    # Another checkout edits a base file before the refusal is settled: its text is not
    # the base's, so the upload is not adopted at its revision.
    (root / "P/A.lean").write_text("def a := 11\n")
    service.reject_submission = True
    manifest = session._manifest

    def edited(*args: Any) -> Any:
        service.sources["P/B.lean"] = "def b := 200\n"
        service.revision += 1
        return manifest(*args)

    monkeypatch.setattr(session, "_manifest", edited)
    with pytest.raises(LeanWarpCloudError):
        session.submit("check", {"file": "P.lean"})
    journal = json.loads(session.path.read_text())
    assert (journal["pending"], journal["revision"], service.revision) == (None, 1, 3)


def test_a_repeated_new_base_connect_recovers_its_workspace_and_keeps_its_base(lake):
    root, service, cloud, session = lake
    service.lose = "/workspaces"
    with pytest.raises(LeanWarpTransportError):
        session.connect(new_base=True)
    # Nothing says where the base's name points now: the recovered workspace keeps
    # its base, and a new one needs another connect.
    with pytest.raises(SessionError, match=r"stop.*disconnect"):
        ProjectSession(cloud, root).connect(new_base=True)
    assert json.loads(session.path.read_text())["workspace_id"] == "w"
    assert ProjectSession(cloud, root).connect()["workspace_id"] == "w"
    assert service.workspace_count == 1


def test_a_connect_refuses_a_lakefile_gone_while_it_connects(lake, monkeypatch):
    root, service, _, session = lake
    connect = session.cloud.connect_environment

    def moving(*args: Any, **kwargs: Any) -> dict[str, Any]:
        (root / "lakefile.toml").rename(root / "lakefile.moved")
        try:
            return connect(*args, **kwargs)
        finally:
            (root / "lakefile.moved").rename(root / "lakefile.toml")

    monkeypatch.setattr(session.cloud, "connect_environment", moving)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        session.connect()
    assert service.workspace_count == 0 and sent(service, "/environments") == []
    # Nor may a nested project's connect go to the project around it.
    nested = root / "nested"
    write_project(nested)
    pin = client_module.Pin.of(nested)
    (nested / "lakefile.toml").unlink()
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        client_module._as_asked(environment_module.project_inputs, pin, nested)
    # Nor may a build of it be given the files of the project around it.
    (root / "settings.txt").write_text("around\n")
    exchange = client_module._Exchange(pin=pin)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        exchange.read(nested, ["settings.txt"], {})
    answers, _ = environment_module.project_answers(nested, ["settings.txt"], project=nested)
    assert answers["settings.txt"]["kind"] == "absent"
    # Nor its files be read from another checkout put in its folder's place, by a link
    # or a rename.
    for swap in ("link", "rename"):
        inner, other = root / f"inner-{swap}", root / f"other-{swap}"
        write_project(inner)
        pin = client_module.Pin.of(inner)
        inputs = environment_module.project_inputs(inner)
        shutil.copytree(inner, other)
        inner.rename(root / f"aside-{swap}")
        if swap == "link":
            inner.symlink_to(other)
        else:
            other.rename(inner)
        with pytest.raises(ProjectError, match="appeared, moved or went away"):
            client_module._as_asked(environment_module.project_inputs, pin, inner)
        with pytest.raises(ProjectError, match="appeared, moved or went away"):
            client_module._over(inputs, ("default", "first"), pin)
    # Nor a lakefile moved aside while the base is read: refused before it is sent.
    inner = root / "inner-scan"
    write_project(inner)
    pin, inputs = client_module.Pin.of(inner), environment_module.project_inputs(inner)
    scan = client_module.project_base

    def scanning(*args: Any, **kwargs: Any) -> Any:
        result = scan(*args, **kwargs)
        (inner / "lakefile.toml").rename(inner / "lakefile.moved")
        return result

    monkeypatch.setattr(client_module, "project_base", scanning)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        client_module._over(inputs, ("default", "new"), pin)
    # Or the scan fails as it moves: the move is reported, not the failure.
    (inner / "lakefile.moved").rename(inner / "lakefile.toml")

    def failing(*args: Any, **kwargs: Any) -> Any:
        (inner / "lakefile.toml").rename(inner / "lakefile.moved")
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(client_module, "project_base", failing)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        client_module._over(inputs, ("default", "new"), pin)
    # Or a build's reads fail as it moves.
    (inner / "lakefile.moved").rename(inner / "lakefile.toml")

    def answering(*args: Any, **kwargs: Any) -> Any:
        (inner / "lakefile.toml").rename(inner / "lakefile.moved")
        raise ProjectError("config.txt is a symlink")

    monkeypatch.setattr(client_module, "project_answers", answering)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        client_module._Exchange(pin=pin).read(inner, ["config.txt"], {})


@pytest.mark.parametrize("dangling", [False, True])
def test_a_command_writes_nothing_once_lake_would_read_another_lakefile(lake, tmp_path, dangling):
    root, _, cloud, session = lake
    if dangling:
        # Plain files beside a lakefile link Lake ignores, as it leads nowhere.
        root = write_plain(tmp_path / "plain")
        (root / "lakefile.lean").symlink_to(tmp_path / "missing.lean")
        session = ProjectSession(cloud, root)
    else:
        session.connect()
    # As `apply` checks before it writes a file, and every command before its journal.
    with session._locked():
        session._in_folder()
        if dangling:
            (root / "lakefile.toml").write_text('name = "p"\n')
        else:
            (root / "lakefile.toml").rename(root / "lakefile.real")
            (root / "lakefile.toml").symlink_to(root / "lakefile.real")
        with pytest.raises(ProjectError, match="appeared, moved or went away"):
            session._in_folder()


def test_a_connect_writes_only_to_the_folder_it_began_with(lake, monkeypatch):
    root, service, _, session = lake
    other, aside = root.parent / "other", root.parent / "aside"

    def swap() -> None:
        # Another checkout takes the project's path, with a journal of its own.
        shutil.copytree(root, other)
        (other / ".leanwarp").mkdir(exist_ok=True)
        (other / ".leanwarp" / "session.json").write_text("{}")
        root.rename(aside)
        other.rename(root)

    # Taken after the connect looked at the project: nothing is sent or written.
    choose = session._base_action

    def choosing(*args: Any, **kwargs: Any) -> Any:
        swap()
        return choose(*args, **kwargs)

    monkeypatch.setattr(session, "_base_action", choosing)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        session.connect()
    assert sent(service, "/environments") == []
    assert (root / ".leanwarp" / "session.json").read_text() == "{}"
    # Nor is its lock made.
    assert not (root / ".leanwarp" / "lock").exists()
    monkeypatch.undo()
    shutil.rmtree(root)
    aside.rename(root)
    # Taken while its environment is made: its journal is never written there.
    connect = session.cloud.connect_environment

    def connecting(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = connect(*args, **kwargs)
        swap()
        return result

    monkeypatch.setattr(session.cloud, "connect_environment", connecting)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        session.connect()
    assert (root / ".leanwarp" / "session.json").read_text() == "{}"
    assert service.workspace_count == 0


def test_a_sync_scans_a_project_over_a_base_as_a_lake_project(lake, monkeypatch):
    root, service, _, session = lake
    session.connect()
    scan = session_module.read_sources

    def moving(*args: Any, **kwargs: Any) -> Any:
        # An editor moves the lakefile aside while the files are read.
        (root / "lakefile.toml").rename(root / "lakefile.moved")
        try:
            return scan(*args, **kwargs)
        finally:
            (root / "lakefile.moved").rename(root / "lakefile.toml")

    monkeypatch.setattr(session_module, "read_sources", moving)
    (root / "P/A.lean").write_text("def a := 13\n")
    session.sync()
    assert [body.get("delete_paths", []) for body in sent(service, "/files")] == [[]]


def test_a_base_is_read_from_the_project_its_inputs_came_from(lake):
    root, _, _, _ = lake
    inputs = environment_module.project_inputs(root)
    (root / "lakefile.toml").rename(root / "lakefile.moved")
    over = client_module._over(inputs, ("default", "reuse"), None)
    assert over.request["base_action"] == "reuse" and over.base is not None
    # Read as the Lake project's files: a script plain files leave out is one.
    assert "scripts/run-it.lean" in over.base.listing.files
    # Inputs read with no lakefile have no base to build or name.
    (root / "scripts/run-it.lean").unlink()
    plain = environment_module.project_inputs(root)
    assert client_module._over(plain, ("default", "first"), None) is plain
    for own in (("default", "new"), ("pr", "first")):
        with pytest.raises(ProjectError, match="only a Lake project has a base"):
            client_module._over(plain, own, None)


def test_a_connect_keeps_its_lakefile_until_the_workspace_is_made(lake, monkeypatch):
    root, service, _, session = lake
    connect, listing = session.cloud.connect_environment, session._listing
    send = session.cloud._send_blobs

    # Moved as the upload's receipt came back: no file is sent, no build asked for.
    def sending(*args: Any, **kwargs: Any) -> None:
        (root / "lakefile.toml").rename(root / "lakefile.moved")
        return send(*args, **kwargs)

    monkeypatch.setattr(session.cloud, "_send_blobs", sending)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        session.connect()
    assert not [r for r in service.requests if r.url.path.endswith("/blobs")]
    asks = [
        r.url.params.get("check_build")
        for r in service.requests
        if r.url.path.endswith("/environments")
    ]
    assert asks == ["true", None]
    monkeypatch.undo()
    (root / "lakefile.moved").rename(root / "lakefile.toml")

    def moving(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = connect(*args, **kwargs)
        (root / "lakefile.toml").rename(root / "lakefile.moved")
        return result

    monkeypatch.setattr(session.cloud, "connect_environment", moving)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        session.connect()
    assert service.workspace_count == 0
    monkeypatch.undo()
    (root / "lakefile.moved").rename(root / "lakefile.toml")

    # A lakefile Lake selects over the one the environment was made from.
    def adding(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = connect(*args, **kwargs)
        (root / "lakefile.lean").write_text("import Lake\n")
        return result

    monkeypatch.setattr(session.cloud, "connect_environment", adding)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        session.connect()
    assert service.workspace_count == 0
    monkeypatch.undo()
    (root / "lakefile.lean").unlink()

    # A link put in its place while the base's list is fetched.
    def linking(state: Any) -> Any:
        result = listing(state)
        if not (root / "lakefile.toml").is_symlink():
            (root / "lakefile.toml").rename(root / "lakefile.moved")
            (root / "lakefile.toml").symlink_to(root / "lakefile.moved")
        return result

    monkeypatch.setattr(session, "_listing", linking)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        session.connect()
    assert service.workspace_count == 0
    assert not session.path.exists()
    monkeypatch.undo()
    (root / "lakefile.toml").unlink()
    (root / "lakefile.moved").rename(root / "lakefile.toml")
    assert session.connect()["environment"]["base"]["sha256"] == service.base_sha256
    (root / "P/A.lean").write_text("def a := 11\n")
    assert session.sync()["revision"] == 1


@pytest.mark.parametrize(
    ("lake", "route", "helper", "link"),
    [
        (True, "/environments", False, None),
        (True, "/workspaces", False, None),
        # The lock's account lookup, a read.
        (True, "/account", False, None),
        (False, "/environments", False, None),
        # The client's own helper, as it creates the workspace.
        (True, "/workspaces", True, None),
        # The caller's link turned to another folder, the first untouched, or to
        # itself.
        (True, "/environments", True, "other"),
        (True, "/workspaces", True, "other"),
        (False, "/workspaces", True, "other"),
        (True, "/workspaces", True, "link"),
        # A session opened through that link.
        (True, "/workspaces", False, "other"),
    ],
)
def test_a_connect_resends_nothing_once_its_project_moved(tmp_path, lake, route, helper, link):
    root = (write_project if lake else write_plain)(tmp_path / "project")
    service, posts = Service(), []
    if link:
        shutil.copytree(root, tmp_path / "other")
        (tmp_path / "link").symlink_to(root)

    def handle(request: httpx.Request) -> httpx.Response:
        method = "GET" if route == "/account" else "POST"
        if request.method == method and request.url.path.endswith(route):
            posts.append(request)
            if len(posts) == 1:
                # Lost before it reached the service, as the lakefile, folder or link
                # moves.
                if link:
                    (tmp_path / "link").unlink()
                    (tmp_path / "link").symlink_to(tmp_path / link)
                elif lake:
                    (root / "lakefile.toml").rename(root / "lakefile.moved")
                else:
                    root.rename(tmp_path / "aside")
                raise httpx.ConnectError("lost", request=request)
        return service.handle(request)

    with (
        mock_cloud(handle, retries=1) as cloud,
        pytest.raises(ProjectError, match="appeared, moved or went away"),
    ):
        asked = tmp_path / "link" if link else root
        if helper and route == "/environments":
            # A direct connect, the client's own helper otherwise.
            cloud.connect_environment(asked)
        elif helper:
            cloud.create_workspace_for_project(asked)
        else:
            ProjectSession(cloud, asked).connect()
    assert len(posts) == 1


@pytest.mark.parametrize(("race", "helper"), [("found", False), ("found", True), ("loop", False)])
def test_a_direct_connect_reads_only_the_project_it_found(tmp_path, monkeypatch, race, helper):
    root, other = write_project(tmp_path / "project"), write_project(tmp_path / "other")
    link = tmp_path / "link"
    link.symlink_to(root)
    service = Service()
    found, read = client_module.lake_root, client_module.project_inputs

    def finding(start: Any) -> Any:
        # Once found, the project's path becomes a link to another project.
        monkeypatch.setattr(client_module, "lake_root", found)
        result = found(start)
        root.rename(tmp_path / "aside")
        root.symlink_to(other)
        return result

    def reading(*args: Any, **kwargs: Any) -> Any:
        # Or the caller's link turns to itself as the project is read.
        link.unlink()
        link.symlink_to(link)
        return read(*args, **kwargs)

    if race == "found":
        monkeypatch.setattr(client_module, "lake_root", finding)
    else:
        monkeypatch.setattr(client_module, "project_inputs", reading)
    with (
        mock_cloud(service.handle) as cloud,
        pytest.raises(ProjectError, match="appeared, moved or went away"),
    ):
        if helper:
            cloud.create_workspace_for_project(root)
        else:
            cloud.connect_environment(root if race == "found" else link)
    assert sent(service, "/environments") == []


@pytest.mark.parametrize("toolchain", [True, False])
@pytest.mark.parametrize("during", [False, True])
def test_a_plain_connect_sends_nothing_for_a_folder_put_in_its_place(
    tmp_path, monkeypatch, toolchain, during
):
    root, gone = write_plain(tmp_path / "project"), tmp_path / "gone"
    service = Service()

    def swap() -> None:
        root.rename(gone)
        shutil.copytree(gone, root)
        if not toolchain:
            # One whose Lean version would be asked of the service.
            (root / "lean-toolchain").unlink()

    with mock_cloud(service.handle) as cloud:
        connect, read = cloud.connect_environment, client_module.project_inputs

        def swapping(*args: Any, **kwargs: Any) -> dict[str, Any]:
            # After the session took its lock, before the client began.
            swap()
            return connect(*args, **kwargs)

        def reading(*args: Any, **kwargs: Any) -> Any:
            # Or while the client reads the project.
            swap()
            return read(*args, **kwargs)

        if during:
            monkeypatch.setattr(client_module, "project_inputs", reading)
        else:
            monkeypatch.setattr(cloud, "connect_environment", swapping)
        with pytest.raises(ProjectError, match="appeared, moved or went away"):
            ProjectSession(cloud, root).connect()
    assert sent(service, "/environments") == []
    assert not [request for request in service.requests if request.url.path.endswith("/versions")]


@pytest.mark.parametrize("beside", ["dangling", "loop", "directory"])
def test_a_lakefile_lake_would_not_select_is_never_read(tmp_path, beside):
    root = write_project(tmp_path / "project")
    other = root / "lakefile.lean"
    if beside == "dangling":
        other.symlink_to(tmp_path / "missing.lean")
    elif beside == "loop":
        other.symlink_to(other)
    else:
        other.mkdir()
    (root / "lakefile.toml").write_text('name = "p"\n\n[leanOptions]\nautoImplicit = false\n')
    # Lake takes lakefile.toml; so do the pin, the inputs and the options.
    assert client_module._lakefile(root) == ("lakefile.toml", stat.S_IFREG)
    assert environment_module.project_inputs(root).root == root
    assert project_lean_options(root).applied == {"autoImplicit": False}
    if beside == "directory":
        # A source below it is no base's, as the service holds: refused by name before
        # anything is sent, unless a workspace connected without a base holds it.
        (other / "P.lean").write_text("def p := 1\n")
        named = "lakefile.lean/P.lean cannot be uploaded"
        assert any(named in problem for problem in plan_upload(root).problems)
        with pytest.raises(ProjectError, match=named):
            project_base(root, "main")
        over = read_sources(root, base={}, directories=(), confirm=False)
        assert any(named in problem for problem in over.problems)
        built = {"P.lean": "0" * 64}
        assert any(named in problem for problem in plan_upload(root, base=built).problems)
        assert "lakefile.lean/P.lean" in read_sources(root, base={}).files


def test_a_link_put_in_as_the_files_are_read_is_refused(tmp_path, monkeypatch):
    root = write_project(tmp_path / "project")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "X.lean").write_text("-- x\n")
    read = sources_module._read

    def reading(*args: Any) -> Any:
        # After the first pass listed the project's top: only the second finds it.
        if not (root / "Linked").is_symlink():
            (root / "Linked").symlink_to(elsewhere)
        return read(*args)

    monkeypatch.setattr(sources_module, "_read", reading)
    with pytest.raises(ProjectError, match="Linked is a symlinked directory"):
        project_base(root, "main")


def test_a_folder_inside_one_listed_but_not_entered_is_a_problem_not_a_crash(tmp_path):
    root = write_project(tmp_path / "project")
    (root / "P" / "Sub").mkdir()
    (root / "P" / "Sub" / "C.lean").write_text("def c := 3\n")
    # Its names can be read, but nothing in it reached.
    (root / "P").chmod(0o400)
    try:
        problems = read_sources(root, base={}, directories=()).problems
    finally:
        (root / "P").chmod(0o700)
    assert "Sub cannot be read: Permission denied" in problems
    assert "P/A.lean cannot be read: Permission denied" in problems


def test_a_path_is_left_out_by_a_rule_for_it_or_a_directory_it_names():
    for path in ("a/b/c.lean", "Ü n/«x»/y.lean", "a//b.lean", "./a/b.lean", "a/./b.lean", "a/b/"):
        asked: list[str] = []
        sources_module._omitted(path, lambda name, asked=asked: asked.append(name) or False)
        parents = [f"{p.as_posix()}/" for p in Path(path).parents if p != Path(".")]
        assert asked == [path, *parents]


def test_a_walk_names_each_file_by_its_path_below_the_top(tmp_path, monkeypatch):
    """The filesystem's root too, whose folders os.fwalk names with one slash."""
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for top, below in (("/", "/A"), ("/p", "/p/A")):

            def fwalk(walked, top=top, below=below, **_):
                assert walked == top
                yield top, ["A"], ["X.lean"], descriptor
                yield below, [], ["Y.lean"], descriptor

            monkeypatch.setattr(sources_module.os, "fwalk", fwalk)
            found = sources_module.Sources(Path(top), False)
            walked = sources_module._walk(Path(top), False, frozenset(), lambda _: False, found)
            assert [path for path, _, _ in walked] == ["X.lean", "A/Y.lean"]
            assert found.problems == []
    finally:
        os.close(descriptor)


def test_a_lakefile_link_that_leads_nowhere_leaves_plain_files(tmp_path):
    root = write_plain(tmp_path / "project")
    (root / "lakefile.toml").symlink_to(tmp_path / "missing.toml")
    dependency = {"type": "path", "name": "Dep", "dir": "./Dep", "inherited": False}
    (root / "lake-manifest.json").write_text(
        json.dumps({"version": "1.1.0", "packages": [dependency]})
    )
    (root / "Dep").mkdir()
    (root / "Dep/Broken.lean").write_text("theorem broken : False := rfl\n")
    # Connect reads plain files, as Lake would; so does every scan of them.
    assert environment_module.lake_root(root) is None
    sources = read_sources(root)
    assert not sources.whole and "Dep/Broken.lean" in sources.files


def test_a_plain_connect_reads_only_the_folder_its_link_led_to(tmp_path, monkeypatch):
    first, other = write_plain(tmp_path / "first"), write_plain(tmp_path / "other")
    (other / "lean-toolchain").write_text("leanprover/lean4:v4.35.0\n")
    link = tmp_path / "link"
    link.symlink_to(first)
    service, read = Service(), client_module.project_inputs

    def retargeting(*args: Any, **kwargs: Any) -> Any:
        # The link now leads to another checkout, as the project is read.
        link.unlink()
        link.symlink_to(other)
        return read(*args, **kwargs)

    monkeypatch.setattr(client_module, "project_inputs", retargeting)
    with (
        mock_cloud(service.handle) as cloud,
        pytest.raises(ProjectError, match="appeared, moved or went away"),
    ):
        cloud.connect_environment(link, lake=False)
    assert sent(service, "/environments") == []


def test_a_relative_connect_reads_the_folder_it_began_in(tmp_path, monkeypatch):
    for side in ("a", "b"):
        (tmp_path / side).mkdir()
        write_plain(tmp_path / side / "project")
    (tmp_path / "b/project/lean-toolchain").write_text("leanprover/lean4:v4.35.0\n")
    monkeypatch.chdir(tmp_path / "a")
    service = Service()

    def handle(request: httpx.Request) -> httpx.Response:
        # The working directory changes as the first answer arrives.
        os.chdir(tmp_path / "b")
        return service.handle(request)

    with mock_cloud(handle) as cloud:
        cloud.connect_environment("project")
    bodies = [json.dumps(body) for body in sent(service, "/environments")]
    assert bodies and all("4.35.0" not in body for body in bodies)


def test_a_reconnect_reads_nothing_for_a_folder_put_in_its_place(lake, monkeypatch):
    root, service, _, session = lake
    session.connect()
    gone, environment = root.with_name("gone"), session._environment

    def swapping(*args: Any, **kwargs: Any) -> Any:
        result = environment(*args, **kwargs)
        # Just after its configuration was read.
        root.rename(gone)
        shutil.copytree(gone, root)
        return result

    asked = len(service.requests)
    monkeypatch.setattr(session, "_environment", swapping)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        session.connect()
    assert service.requests[asked:] == []


@pytest.mark.parametrize("damage", ["nested", "overflow"])
def test_a_damaged_listing_copy_is_fetched_again(lake, damage):
    root, _, _, session = lake
    session.connect()
    if damage == "nested":
        session.listing.write_text("[" * 20_000 + "]" * 20_000)
    else:
        # A size no integer holds.
        document = json.loads(session.listing.read_text())
        document["files"]["P/A.lean"][1] = "size"
        session.listing.write_text(json.dumps(document).replace('"size"', "1e999"))
    (root / "P/A.lean").write_text("def a := 12\n")
    assert session.sync()["revision"] == 1
    assert json.loads(session.listing.read_text())["files"]


def test_a_reconnect_replays_nothing_for_a_folder_put_in_its_place(lake, monkeypatch):
    root, service, _, session = lake
    session.connect()
    gone = root.with_name("gone")
    with monkeypatch.context() as offline:

        def unsent(*args: Any, **kwargs: Any) -> Any:
            raise LeanWarpTransportError("offline before delivery")

        offline.setattr(session.cloud, "submit", unsent)
        with pytest.raises(LeanWarpTransportError):
            session.submit("check", {"file": "P/A.lean"})
    assert json.loads(session.path.read_text())["pending"]["method"] == "submit"
    replay = session._replay

    def swapping(*args: Any, **kwargs: Any) -> dict[str, Any]:
        # Its configuration just validated, as another checkout takes the path.
        root.rename(gone)
        shutil.copytree(gone, root)
        return replay(*args, **kwargs)

    monkeypatch.setattr(session, "_replay", swapping)
    with pytest.raises(ProjectError, match="appeared, moved or went away"):
        session.connect()
    assert sent(service, "/operations") == []


def test_a_command_of_the_same_session_never_changes_another_commands_folder(lake, monkeypatch):
    root, service, _, session = lake
    other, aside = root.parent / "other", root.parent / "aside"
    connect, read = session.cloud.connect_environment, session._read
    inside, release = threading.Event(), threading.Event()

    def reading() -> dict[str, Any]:
        if threading.current_thread().name == "status":
            # Holding the replacement's lock while the connect goes on.
            inside.set()
            release.wait(10)
        return read()

    def connecting(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = connect(*args, **kwargs)
        # Another checkout takes the path; an MCP status call takes its own lock there.
        shutil.copytree(root, other)
        (other / ".leanwarp" / "session.json").write_text('{"workspace_id": "theirs"}')
        root.rename(aside)
        other.rename(root)
        thread.start()
        assert inside.wait(10)
        return result

    def status() -> None:
        # Whatever it answers about the replacement.
        with contextlib.suppress(Exception):
            session.status()

    thread = threading.Thread(target=status, name="status")
    monkeypatch.setattr(session, "_read", reading)
    monkeypatch.setattr(session.cloud, "connect_environment", connecting)
    try:
        with pytest.raises(ProjectError, match="appeared, moved or went away"):
            session.connect()
    finally:
        release.set()
        thread.join()
    assert json.loads((root / ".leanwarp" / "session.json").read_text())["workspace_id"] == "theirs"
    assert service.workspace_count == 0


def test_an_ignore_rule_never_drops_a_base_file_an_unchanged_file_imports(lake):
    root, service, _, session = lake
    session.connect()
    (root / ".leanwarpignore").write_text("P/A.lean\n")
    assert "P.lean imports P.A" in project_upload_plan(root).public()["problems"][0]
    with pytest.raises(ProjectError, match=r"P\.lean imports P\.A"):
        session.sync()
    assert service.revision == 0 and service.sources == {}
    # A base file that only ends like an import elsewhere is no evidence: the import may
    # be the toolchain's.
    (root / "Side").mkdir()
    (root / "Side/X.lean").write_text("import A\n")
    problems = project_upload_plan(root).public()["problems"]
    assert not any(problem.startswith("Side/X.lean imports A,") for problem in problems)
    (root / "Side/X.lean").unlink()
    # Nor is a base file below a folder above the importer: a library's `srcDir` may
    # be the toolchain's lookalike as well as the module (Lake names a bad import).
    (root / ".leanwarpignore").unlink()
    (root / "Src/P").mkdir(parents=True)
    (root / "Src/P.lean").write_text("import P.C\n")
    (root / "Src/P/C.lean").write_text("def c := 3\n")
    session.sync()
    (root / ".leanwarpignore").write_text("Src/P/C.lean\n")
    session.sync()
    # An ignored file that only looks like the import is no reason to refuse.
    (root / ".leanwarpignore").write_text("Src/P/P/C.lean\n")
    (root / "Src/P/P").mkdir()
    (root / "Src/P/P/C.lean").write_text("def lookalike := 4\n")
    (root / "Src/P/Main.lean").write_text("import P.C\n")
    session.sync()
    # Nor is one where another library's source directory holds the module.
    (root / ".leanwarpignore").write_text("/B.lean\n")
    (root / "B.lean").write_text("def lookalike := 5\n")
    (root / "srcB").mkdir()
    (root / "srcB/B.lean").write_text("def b := 5\n")
    (root / "srcA").mkdir()
    (root / "srcA/A.lean").write_text("import B\n")
    session.sync()
    # Nor one a path dependency supplies.
    (root / "dep").mkdir()
    (root / "dep/Dep.lean").write_text("def d := 1\n")
    (root / "Dep.lean").write_text("def lookalike := 6\n")
    (root / "Src/P/Uses.lean").write_text("import Dep\n")
    (root / ".leanwarpignore").write_text("/Dep.lean\n")
    supplied = read_sources(root, directories=["dep"])
    assert supplied.problems == []
    (root / "dep/Dep.lean").rename(root / "dep/Other.lean")
    # Even where a read could be reused: no file it walks changed.
    again = read_sources(root, directories=["dep"], previous=supplied)
    assert "imports Dep" in again.problems[0]
    # Nor one a path dependency beside the project supplies.
    manifest = json.loads((root / "lake-manifest.json").read_text())
    manifest["packages"] = [
        {"type": "path", "name": "sibling", "dir": "../sibling", "inherited": False}
    ]
    (root / "lake-manifest.json").write_text(json.dumps(manifest))
    (root.parent / "sibling").mkdir()
    (root.parent / "sibling/Dep.lean").write_text("def d := 1\n")
    assert read_sources(root, directories=["dep"]).problems == []
    # A file the dependency's own ignore rules leave out supplies nothing.
    (root.parent / "sibling/.gitignore").write_text("/Dep.lean\n")
    assert "imports Dep" in read_sources(root, directories=["dep"]).problems[0]
    # A module named beyond ASCII, which only a package the lock no longer names holds.
    (root / ".leanwarpignore").write_text("/Café.lean\n")
    (root / "Café.lean").write_text("def c := 1\n")
    (root / "Uni.lean").write_text("import Café\n")
    (root / ".lake/packages/removed").mkdir(parents=True)
    (root / ".lake/packages/removed/Café.lean").write_text("def c := 2\n")
    problems = read_sources(root, directories=["dep"]).problems
    assert any(problem.startswith("Uni.lean imports Café,") for problem in problems)
    # Nor one the toolchain supplies.
    (root / ".leanwarpignore").write_text("/Café.lean\n/Lean.lean\n/LakeMain.lean\n")
    (root / "Lean.lean").write_text("def lookalike := 7\n")
    (root / "LakeMain.lean").write_text("def lookalike := 8\n")
    (root / "Uni.lean").write_text("import Lean\nimport LakeMain\n")
    assert read_sources(root, directories=["dep"]).problems == []
    # Nor one whose name goes on past what the guard reads.
    (root / ".leanwarpignore").write_text("/Foo.lean\n")
    (root / "Foo.lean").write_text("def lookalike := 9\n")
    (root / "Foo'.lean").write_text("def foo := 9\n")
    (root / "Uni.lean").write_text("import Foo'\n")
    assert read_sources(root, directories=["dep"]).problems == []
    # Nor one a locked Git package not fetched here may supply: its files are read
    # from the locked commit, whatever its checkout holds now.
    (root / "Uni.lean").write_text("import Foo\n")
    assert "Uni.lean imports Foo," in read_sources(root, directories=["dep"]).problems[0]
    package = {"type": "git", "name": "fetched", "url": "https://example.com/f.git"}
    manifest["packages"].append(package)
    checkout = root / ".lake" / "packages" / "fetched"

    def git(*argv: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        command = ["git", "-C", str(checkout), *identity, *argv]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout  # noqa: S603

    for supplies, refused in ((None, False), (False, True), (True, False)):
        if supplies is None:
            package["rev"] = "0" * 40
        else:
            checkout.mkdir(parents=True, exist_ok=True)
            git("init", "-q")
            (checkout / ("Foo.lean" if supplies else "Other.lean")).write_text("def f := 1\n")
            git("add", "-A")
            git("commit", "-q", "-m", "fetched")
            package["rev"] = git("rev-parse", "HEAD").strip()
            for file in checkout.glob("*.lean"):
                file.unlink()
        (root / "lake-manifest.json").write_text(json.dumps(manifest))
        assert bool(read_sources(root, directories=["dep"]).problems) is refused, supplies
    # A name git lists first keeps its spaces.
    (checkout / " Spaced.lean").write_text("def s := 1\n")
    git("add", "-A")
    git("commit", "-q", "-m", "spaced")
    listed = sources_module._committed_files(checkout, git("rev-parse", "HEAD").strip())
    assert listed is not None and listed[0] == " Spaced.lean"


def test_a_lake_path_follows_the_service_s_rule(lake):
    root = lake[0]
    # Each part short, the whole over 1,024 bytes though not 1,024 characters.
    deep = "/".join(["é" * 100] * 6 + ["A.lean"])
    assert "at most 1024 bytes" in str(_path_problem(deep, True))
    (root / "P/Back\\slash.lean").write_text("-- slash\n")
    problems = read_sources(root).problems
    assert len(problems) == 1
    assert "Back" in problems[0] and "at most 1024 bytes" in problems[0]
    # A name longer than a file system holds, though the path is short.
    assert "each name in it at most 255" in str(_path_problem("é" * 124 + "abc.lean", True))
    assert _path_problem("é" * 124 + "ab.lean", True) is None
    # A file where a path dependency's folder was: no base holds one there.
    (root / "Dep.lean").write_text("-- in its place\n")
    for dependency in ("Dep.lean/pkg", "Dep.lean"):
        named = f"Dep.lean cannot be uploaded: the path dependency at {dependency} is there"
        over = plan_upload(root, base={"P.lean": "0" * 64}, directories=[dependency])
        assert any(named in problem for problem in over.problems)
    assert _path_problem("Dep.lean", True, False, ["Dep.lean/pkg"]) is None
    # Files the environment supplies are left out of a preview, base or not.
    assert "P/A.lean" not in plan_upload(root, environment_files=["P/A.lean"]).sizes


def test_the_journal_keeps_hashes_of_the_changes_only(lake):
    root, service, _, session = lake
    # A path dependency inside the project: its files are the environment's, by the
    # path trees connect sent, though the service's reply names none.
    manifest = json.loads((root / "lake-manifest.json").read_text())
    manifest["packages"] = [{"type": "path", "name": "dep", "dir": "./dep", "inherited": False}]
    (root / "lake-manifest.json").write_text(json.dumps(manifest))
    (root / "dep").mkdir()
    (root / "dep/lakefile.toml").write_text('name = "dep"\n')
    (root / "dep/Dep.lean").write_text("def d := 1\n")
    session.connect()
    assert "dep/Dep.lean" not in json.loads(service.blobs[service.base_sha256])["files"]
    (root / "P/A.lean").write_text("def a := 10\n")
    (root / "P/B.lean").unlink()
    session.sync()
    journal = json.loads(session.path.read_text())
    # The dependency's file is no change: sync scans as the base was built.
    assert journal["files"] == {"P/A.lean": sha256("def a := 10\n"), "P/B.lean": None}
    # So does the preview, though the lock now names a source folder a dependency.
    manifest["packages"].append({"type": "path", "name": "p", "dir": "./P", "inherited": False})
    (root / "lake-manifest.json").write_text(json.dumps(manifest))
    plan = project_upload_plan(root).public()
    assert [file["path"] for file in plan["files"]] == ["P/A.lean"]
    assert plan["deleted"] == ["P/B.lean"]
    # The doctor reads the listing without saving it.
    (root / ".leanwarp/base.json").unlink()
    session.doctor()
    assert not (root / ".leanwarp/base.json").exists()
    assert journal["base"] == {
        "name": "default",
        "sha256": service.base_sha256,
        "directories": ["dep"],
    }


def test_two_branches_share_one_base(lake, tmp_path):
    root, service, cloud, session = lake
    session.connect()
    service.requests.clear()
    other = tmp_path / "other"
    shutil.copytree(root, other, ignore=shutil.ignore_patterns(".leanwarp"))
    (other / "P/New.lean").write_text("def new := 5\n")
    (other / "P/B.lean").unlink()
    branch = ProjectSession(cloud, other)
    branch.connect()
    # Nothing is uploaded or built for it, whatever its files are.
    assert sent(service, "/environment-uploads") == []
    assert [body["base_action"] for body in sent(service, "/environments")] == ["first"]
    branch.sync()
    assert service.sources == {"P/New.lean": "def new := 5\n", "P/B.lean": None}


def test_a_lost_journal_is_rebuilt_to_the_same_changes(lake):
    root, service, cloud, session = lake
    session.connect()
    (root / "P/A.lean").write_text("def a := 10\n")
    (root / "P/B.lean").unlink()
    (root / "P/C.lean").write_text("def c := 4\n")
    session.sync()
    held, journal = dict(service.sources), json.loads(session.path.read_text())
    shutil.rmtree(root / ".leanwarp")
    # Another client's file stays, in neither the base nor this project.
    service.sources["P/Other.lean"] = "def other := 6\n"
    again = ProjectSession(cloud, root)
    # Attaching builds nothing.
    attached = again.connect(workspace_id="w")
    assert sent(service, "/environments")[-1]["base_action"] == "reuse"
    assert [attached[key] for key in ("upload", "delete", "restore")] == [[], [], []]
    assert attached["remote_only"] == ["P/Other.lean"]
    assert json.loads(again.path.read_text())["files"] == journal["files"]
    revision = service.revision
    again.sync()
    assert service.revision == revision
    preview = again.prune()
    assert again.prune(preview["confirm"])["deleted"] == ["P/Other.lean"]
    assert service.sources == held
    # Another client's change to the base's own files is this project's to undo.
    service.sources |= {"P.lean": "import P.Z\n"}
    service.revision += 1
    assert again.reconcile()["restore"] == ["P.lean"]
    again.sync()
    assert service.sources == held


def test_a_workspace_reattaches_by_id_after_another_checkout_rebuilt_its_base(lake, tmp_path):
    root, service, cloud, session = lake
    session.connect()
    first = service.base_sha256
    # Another checkout builds a new default base from other files, as a new environment.
    other = tmp_path / "other"
    shutil.copytree(root, other, ignore=shutil.ignore_patterns(".leanwarp"))
    (other / "P/A.lean").write_text("def a := 10\n")
    service.environment = {**service.environment, "environment_id": "e2"}
    cloud.connect_environment(other, base_action="new")
    moved = service.bases[("p", "default")]
    assert moved != first
    # A fresh checkout of the first one's files, with an edit, attaches to its workspace.
    fresh = tmp_path / "fresh"
    shutil.copytree(root, fresh, ignore=shutil.ignore_patterns(".leanwarp"))
    (fresh / "P/B.lean").write_text("def b := 20\n")
    service.requests.clear()
    workspaces = service.workspace_count
    reattached = ProjectSession(cloud, fresh)
    reattached.directory.mkdir(exist_ok=True)
    shutil.copyfile(session.automatic, reattached.automatic)
    attached = reattached.connect(workspace_id="w", build=False)
    assert not reattached.automatic.exists()
    assert attached["connected_existing"] is True and attached["upload"] == ["P/B.lean"]
    # Nothing is built, uploaded, selected or created: the name still holds the new base.
    assert [body["base_action"] for body in sent(service, "/environments")] == ["reuse"]
    assert sent(service, "/environment-uploads") == []
    assert service.workspace_count == workspaces
    assert (service.bases[("p", "default")], service.base_sha256) == (moved, first)
    # A checkout whose configuration is not the environment's is refused, with nothing built.
    changed = tmp_path / "changed"
    shutil.copytree(root, changed, ignore=shutil.ignore_patterns(".leanwarp"))
    (changed / "lakefile.toml").write_text('name = "p"\nversion = "2"\n')
    with pytest.raises(ProjectError, match="configuration is not the one"):
        ProjectSession(cloud, changed).connect(workspace_id="w")
    assert [body["base_action"] for body in sent(service, "/environments")] == ["reuse"] * 2
    # So is a checkout with no lakefile, before any request.
    plain = tmp_path / "plain"
    shutil.copytree(fresh, plain, ignore=shutil.ignore_patterns(".leanwarp"))
    (plain / "lakefile.toml").unlink()
    with pytest.raises(ProjectError, match="configuration is not the one"):
        ProjectSession(cloud, plain).connect(workspace_id="w")
    assert len(sent(service, "/environments")) == 2
    # A base given is a label for the same environment, chosen by its ID alone.
    again = tmp_path / "again"
    shutil.copytree(fresh, again, ignore=shutil.ignore_patterns(".leanwarp"))
    labeled = ProjectSession(cloud, again).connect(workspace_id="w", base="review")
    assert labeled["connected_existing"] is True
    assert sent(service, "/environments")[-1]["base"] == "review"
    assert service.bases[("p", "default")] == moved and ("p", "review") not in service.bases
    # A read of its build that differs is the environment's, never a base name's.
    service.base_changes = ["data/input.json"]
    read = tmp_path / "read"
    shutil.copytree(fresh, read, ignore=shutil.ignore_patterns(".leanwarp"))
    with pytest.raises(LeanWarpCloudError, match=r"configuration is not the one") as error:
        ProjectSession(cloud, read).connect(workspace_id="w")
    assert str(error.value).endswith("It differs in data/input.json")
    assert error.value.code == "base.changed" and "--new-base" not in str(error.value)
    service.base_changes = []
    # A lost file list is sent again from a checkout of the base's own files, and only
    # from one.
    del service.blobs[first]
    edited = tmp_path / "edited"
    shutil.copytree(fresh, edited, ignore=shutil.ignore_patterns(".leanwarp"))
    with pytest.raises(ProjectError, match="no longer holds this base's file list"):
        ProjectSession(cloud, edited).connect(workspace_id="w")
    exact = tmp_path / "exact"
    shutil.copytree(root, exact, ignore=shutil.ignore_patterns(".leanwarp"))
    assert ProjectSession(cloud, exact).connect(workspace_id="w")["connected_existing"] is True
    assert first in service.blobs and service.bases[("p", "default")] == moved
    assert {body.get("confirm_environment_id") for body in sent(service, "/environments")} == {
        attached["environment_id"]
    }


def test_an_interrupted_upload_is_retried_with_only_what_is_missing(lake, monkeypatch):
    _, service, cloud, session = lake
    stored: list[str] = []

    def interrupted(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/blobs"):
            if len(stored) == 2:
                raise httpx.ConnectError("connection lost", request=request)
            stored.extend(uploaded(request.content))
        return service.handle(request)

    monkeypatch.setattr("leanwarp_cloud.client._UPLOAD_CONCURRENCY", 1)
    monkeypatch.setattr("leanwarp_cloud.client._UPLOAD_GROUP", 1)
    cloud._client._transport = httpx.MockTransport(interrupted)
    with pytest.raises(LeanWarpTransportError):
        session.connect()
    assert len(stored) == 2 and service.bases == {}
    cloud._client._transport = httpx.MockTransport(service.handle)
    service.requests.clear()
    assert session.connect()["workspace_id"] == "w"
    sends = [r.content for r in service.requests if r.url.path.endswith("/blobs")]
    again = [name for content in sends for name in uploaded(content)]
    # Four files, their list and the lakefile: each once over the two connects.
    assert len(again) == 4 and not set(again) & set(stored)


@pytest.mark.parametrize(
    ("moved", "refusal"),
    [(False, r"P/B\.lean changed while it was read"), (True, "appeared, moved or went away")],
)
def test_a_file_edited_while_the_base_uploads_is_refused_by_name(lake, monkeypatch, moved, refusal):
    root, service, cloud, session = lake
    read, after = sources_module.read_file, []

    def reading(*args: Any, **kwargs: Any) -> Any:
        if (root.with_name("aside")).exists():
            after.append(args)
        return read(*args, **kwargs)

    monkeypatch.setattr(sources_module, "read_file", reading)

    def editing(request: httpx.Request) -> httpx.Response:
        uploads = request.url.path.endswith("/environment-uploads")
        if uploads and not moved:
            (root / "P/B.lean").write_text("def b := 9\n")
        response = service.handle(request)
        if uploads and moved:
            # Another checkout, every file edited, takes the path as the receipt returns.
            root.rename(root.with_name("aside"))
            shutil.copytree(root.with_name("aside"), root)
            for name in FILES:
                (root / name).write_text("def b := 9\n")
        return response

    cloud._client._transport = httpx.MockTransport(editing)
    with pytest.raises(ProjectError, match=refusal):
        session.connect()
    assert service.bases == {} and sha256("def b := 9\n") not in service.blobs
    # Nothing is read from, or sent for, the checkout put in its place.
    assert after == []
    if moved:
        assert not [request for request in service.requests if request.method == "PUT"]


def test_a_base_list_without_its_digest_is_refused(lake):
    root, service, _, session = lake
    session.connect()
    sha = str(service.base_sha256)
    kept = service.blobs[sha]
    cached = root / ".leanwarp/base.json"
    # A damaged copy on this machine is fetched again, and served wrongly, refused.
    cached.write_text('{"schema":1,"files":{}}')
    session.sync()
    assert cached.read_bytes() == kept
    (root / "P/A.lean").write_text("def a := 10\n")
    for wrong in (b'{"schema":1,"files":{}}', kept.replace(b'"schema":1', b'"schema":2'), b"{}"):
        cached.unlink(missing_ok=True)
        service.blobs[sha] = wrong
        with pytest.raises(SessionError, match="does not have the digest"):
            session.sync()
    assert service.sources == {} and service.revision == 0


def _listing(count: int, size: int = 1, width: int = 5) -> Listing:
    return Listing({f"{index:0{width}}": ("0" * 64, size) for index in range(count)})


@pytest.mark.parametrize(
    ("measure", "at", "over"),
    [
        ("files: 4,097", _listing(4096), _listing(4097)),
        # 16 files of 8 MiB; one byte more.
        (
            "bytes: 134,217,729",
            _listing(16, 8 << 20),
            Listing({**_listing(16, 8 << 20).files, "x": ("0" * 64, 1)}),
        ),
        (
            "listing bytes: 1,572,865",
            *(
                Listing({**_listing(4000, width=300).files, "x" * length: ("0" * 64, 1)})
                for length in (1, 2)
            ),
        ),
    ],
)
def test_a_base_at_each_limit_and_one_over(measure, at, over):
    if measure.startswith("listing"):
        # The last path brings the list to exactly its limit.
        room = sources_module.MAX_LISTING_BYTES - len(at.document) + 1
        files = dict(list(at.files.items())[:-1])
        at, over = (Listing({**files, "x" * length: ("0" * 64, 1)}) for length in (room, room + 1))
    at.refuse_oversize()
    with pytest.raises(ProjectError, match=f"{measure},.*contact@isagoge.in") as error:
        over.refuse_oversize()
    assert error.value.code == "base.too_large"


def test_a_base_file_at_its_limit_and_one_over(lake):
    root, *_ = lake
    big = root / "Big.lean"
    big.touch()
    os.truncate(big, 8 << 20)
    assert project_base(root, "p").listing.files["Big.lean"][1] == 8 << 20
    os.truncate(big, (8 << 20) + 1)
    with pytest.raises(ProjectError, match=r"Big\.lean is larger.*contact@isagoge\.in") as error:
        project_base(root, "p")
    assert error.value.code == "base.too_large"


@pytest.mark.parametrize("measure", ["changed paths", "bytes of changes"])
def test_changes_at_each_limit_and_one_over(lake, measure):
    root, service, _, session = lake
    session.connect()
    if measure == "changed paths":
        for index in range(1023):
            (root / f"M{index}.lean").write_text("")
        # A deletion is a change too.
        (root / "P/B.lean").unlink()
    else:
        (root / "M.lean").write_text("x" * ((4 << 20) - len('{"M.lean": ""}')))
    session.sync()
    assert len(service.sources) == (1024 if measure == "changed paths" else 1)
    if measure == "changed paths":
        (root / "P/A.lean").unlink()
    else:
        (root / "M.lean").write_text((root / "M.lean").read_text() + "x")
    service.requests.clear()
    with pytest.raises(ProjectError, match=f"{measure}: .*separate base.*contact@isagoge") as error:
        session.sync()
    assert error.value.code == "changes.too_large"
    assert service.requests == []
    assert session.doctor()["compatible"] is False
    # A service that allows one more names it in a workspace's read, as `status` gets.
    service.change_limits = {"paths": 1025, "bytes": (4 << 20) + 1}
    session.status()
    assert project_upload_plan(root).limits == {"files": 1025, "bytes": (4 << 20) + 1}
    session.sync()
    assert len(service.sources) == (1025 if measure == "changed paths" else 1)


@pytest.mark.parametrize(
    "change,stamped",
    [
        ("add", None),
        ("remove", None),
        ("edit", None),
        # An edit can keep the same timestamp on a coarse filesystem, even as far
        # back as FAT's two-second step plus a lagging kernel clock.
        ("edit", 0),
        ("edit", -(2 * 10**9 + 2 * 10**6)),
    ],
)
def test_a_file_that_changes_during_the_walk_is_refused_by_name(lake, monkeypatch, change, stamped):
    root, service, _, session = lake
    read = sources_module._read
    if stamped is not None:
        now = 10**18
        identity = sources_module._identity
        monkeypatch.setattr(sources_module, "time", SimpleNamespace(time_ns=lambda: now))
        monkeypatch.setattr(
            sources_module,
            "_identity",
            lambda status: identity(status)._replace(
                modified_ns=now + stamped, changed_ns=now + stamped
            ),
        )
    changed = False

    def changing(relative, name, directory, seen):
        nonlocal changed
        result = read(relative, name, directory, seen)
        if relative == "scripts/run-it.lean" and not changed:
            # The last file: the others were read already. Changed once, while the
            # first pass reads.
            changed = True
            if change == "edit":
                (root / "P/A.lean").write_text("def a := 9\n")
            elif change == "add":
                (root / "P/Z.lean").write_text("def z := 9\n")
            else:
                (root / "P/A.lean").unlink()
        return result

    monkeypatch.setattr(sources_module, "_read", changing)
    name = "P/Z" if change == "add" else "P/A"
    with pytest.raises(ProjectError, match=rf"{name}\.lean changed while it was read"):
        session.connect()
    assert sent(service, "/environments") == [] and service.blobs == {}


@pytest.mark.parametrize(
    ("options", "action"),
    [
        ({}, "first"),
        ({"new_base": True}, "new"),
        ({"build": False}, "reuse"),
        ({"base": "pr", "build": False}, "reuse"),
        ({"ephemeral": True}, "reuse"),
        ({"ephemeral": True, "base": "pr"}, "first"),
        ({"ephemeral": True, "base": "pr", "new_base": True}, "new"),
        ({"ephemeral": True, "new_base": True}, None),
        ({"ephemeral": True, "base": "default", "new_base": True}, None),
        ({"new_base": True, "build": False}, None),
        ({"new_base": True, "workspace_id": "w"}, None),
        ({"retry": True, "build": False}, None),
        ({"base": "a/b"}, None),
    ],
)
def test_which_connects_may_build_a_base(lake, options, action):
    _, service, _, session = lake
    notices = []

    def observe(event):
        if event["phase"] == "build_cost":
            notices.append(len(sent(service, "/environments")))

    options = {**options, "progress": observe}
    if action is None:
        with pytest.raises(UsageError):
            session.connect(**options)
        assert service.requests == []
        return
    if action == "reuse":
        name = options.get("base", "default")
        with pytest.raises(LeanWarpCloudError, match=f"^the base `{name}` does not exist") as error:
            session.connect(**options)
        assert error.value.code == "base.missing"
        assert service.blobs == {} and service.bases == {}
    else:
        session.connect(**options)
        assert list(service.bases) == [("p", options.get("base", "default"))]
    assert notices == ([] if action == "reuse" else [1])
    if action == "first":
        session._forget(session._read())
        session.connect(**options)
        assert notices == [1]
    assert {body["base_action"] for body in sent(service, "/environments")} == {action}


def test_a_lost_new_base_response_does_not_repeat_the_selection(tmp_path):
    root = write_project(tmp_path / "checkout")
    selections = []

    def lost_reply(request):
        selections.append(json.loads(request.content)["base_action"])
        # The selection reached the service; only its acknowledgement was lost.
        raise httpx.ReadError("response lost", request=request)

    with (
        mock_cloud(lost_reply, retries=1) as cloud,
        pytest.raises(LeanWarpTransportError),
    ):
        cloud.connect_environment(root, base_action="new")
    assert selections == ["new"]


def test_only_a_connect_moves_a_base_and_an_open_workspace_keeps_its_own(lake, tmp_path):
    root, service, cloud, session = lake
    session.connect()
    first = service.base_sha256
    (root / "P/A.lean").write_text("def a := 10\n")
    service.requests.clear()
    session.sync()
    (root / "P/B.lean").unlink()
    session.submit("check", {"file": "P.lean"})
    session.connect()
    session.doctor()
    session.reconcile()
    assert sent(service, "/environments") == sent(service, "/environment-uploads") == []
    assert service.bases == {("p", "default"): first}
    # A connected project keeps its base until it disconnects.
    for options in ({"new_base": True}, {"base": "pr"}):
        with pytest.raises(SessionError, match=r"stop.*disconnect"):
            session.connect(**options)
    assert service.bases == {("p", "default"): first}
    # A new base, from the files as they are, moves only its own name.
    other = tmp_path / "other"
    shutil.copytree(root, other, ignore=shutil.ignore_patterns(".leanwarp"))
    ProjectSession(cloud, other).connect(base="pr", new_base=True)
    assert service.bases[("p", "default")] == first != service.bases[("p", "pr")]


def test_a_base_refusal_says_what_differs_and_what_to_do(lake, capsys, monkeypatch):
    from leanwarp_cloud import cli

    root, service, cloud, session = lake
    # Each command closes its client.
    monkeypatch.setattr(
        cli,
        "load_client",
        lambda **_: mock_cloud(service.handle),
    )
    session.connect()
    service.base_changes = ["lakefile.toml", "data/input.json"]
    session._forget(json.loads(session.path.read_text()))
    assert cli.main(["--project", str(root), "connect", "--no-build"]) == 2
    refused = json.loads(capsys.readouterr().out)
    assert refused["error"] == "base.changed" and refused["changed"] == service.base_changes
    # Perhaps another folder's base: a separate one, or replacing it for every folder.
    message = refused["message"]
    assert "base `default` of project `p` differs from this folder in lakefile.toml, " in message
    assert "another folder with this project's name" in message
    assert "`leanwarp connect --base NAME` builds a separate base" in message
    assert "`leanwarp connect --new-base` replaces it for every folder that uses it" in message
    assert "same --base NAME" not in message and "last connected" not in message
    # Only what LeanWarp builds with changed: an update, never the folder.
    service.base_changes = ["LeanWarp"]
    assert cli.main(["--project", str(root), "connect", "--no-build"]) == 2
    updated = json.loads(capsys.readouterr().out)
    assert updated["error"] == "base.changed" and updated["changed"] == ["LeanWarp"]
    message = updated["message"]
    assert message == (
        "LeanWarp was updated; this project needs rebuilding: `leanwarp connect --new-base` "
        "(`new_base` in MCP and Python), with every original --library flag"
    )
    service.base_changes = []
    # Not named by a connect, as from submit_environment: nothing was built.
    reply = httpx.Response(
        409,
        json={
            "error": {
                "code": "base_changed",
                "changed": ["x", "Q", "m"],
                "empty": ["Q"],
                "absent": ["m"],
            }
        },
    )
    cloud._client._transport = httpx.MockTransport(lambda request: reply)
    with pytest.raises(LeanWarpCloudError, match=r"^the project's base .*Nothing was built") as e:
        cloud.workspaces()
    # Where its build found nothing, the project only has something new.
    new = "Q (an empty folder when the base was built), m (not there when the base was built)"
    assert f"in x, {new}. It was" in str(e.value)
    separate = "--base NAME` builds a separate base.*--new-base`, with its --base NAME"
    for code, flag in (("base_too_large", "isagoge"), ("changes_too_large", separate)):
        detail = {"measure": "files", "limit": 5, "value": 6}
        reply = httpx.Response(413, json={"error": {"code": code, **detail}})
        cloud._client._transport = httpx.MockTransport(lambda request, reply=reply: reply)
        with pytest.raises(LeanWarpCloudError, match=f"files: 6, and the limit is 5.*{flag}") as e:
            cloud.workspaces()
        assert (e.value.code, e.value.details) == (code.replace("_", ".", 1), detail)


def test_a_refused_connect_names_the_base_the_folder_last_connected_with(lake):
    _, service, _, session = lake
    session.connect(base="pr")
    # Connected before the name was kept: the disconnect keeps it.
    session.last_base.unlink(missing_ok=True)
    session._forget(json.loads(session.path.read_text()))
    assert not session.automatic.exists()
    # Only named: a connect without --base still means the default base.
    with pytest.raises(LeanWarpCloudError, match=r"last connected with `--base pr`$") as error:
        session.connect(build=False)
    assert error.value.code == "base.missing" and list(service.bases) == [("p", "pr")]


def test_changed_configuration_reuses_or_builds_only_within_prior_permission(
    lake, monkeypatch, capsys
):
    from leanwarp_cloud import cli

    root, service, cloud, session = lake
    session.connect(base="branch")
    service.base_changes = ["lakefile.toml"]
    (root / "lakefile.toml").write_text('name = "p"\nversion = "1"\n')
    before = session.path.read_bytes()
    report = session.doctor()
    assert report["compatible"] and "leanwarp sync" in report["message"]
    assert "new-base" not in report["message"]
    service.requests.clear()

    def resources():
        return {
            "resources": [
                {"billing": "fixed_allocation_including_bursts", "hold_microusd": 1},
                {"billing": "elastic_consumption_v1", "hold_microusd": 500000},
            ]
        }

    monkeypatch.setattr(cloud, "resources", resources)
    # Too little credit or shared room, then each kind of workspace limit:
    # no paid selection, stopped worker, new workspace or submission.
    name = "auto-" + environment_module.project_inputs(root).digest[:48]
    for credit, room, reason in ((499999, None, "credit"), (1000000, 0, "shared")):
        service.credit, service.account_available = credit, room
        if room == 0:  # Even an earlier automatic base can have different recorded reads.
            service.bases[("p", name)] = service.bases[("p", "branch")]
        with pytest.raises(SessionError, match=reason):
            session.sync()
        assert session.path.read_bytes() == before
    del service.bases[("p", name)]
    service.account_available = None
    for cap, agent in ((1000000, True), (1000000, False)):
        service.max_spend_microusd, service.agent_managed = cap, agent
        with pytest.raises(SessionError, match=r"lakefile\.toml.*connect --new-base") as error:
            session.submit("check", {"file": "P.lean"})
        assert error.value.code == "base.changed" and session.path.read_bytes() == before
    assert {b["base_action"] for b in sent(service, "/environments")} == {"reuse"}
    assert service.workspace_count == 1 and not service.operation

    from .test_retries import Clock

    clock = Clock(monkeypatch)

    def stop(workspace, *, generation, require_idle):
        assert workspace == "w" and generation == 1 and require_idle
        if not clock.sleeps:
            raise LeanWarpCloudError(409, "workspace_busy", "busy")
        return {"workspace_id": workspace, "generation": generation, "state": "stopping"}

    monkeypatch.setattr(cloud, "stop", stop)
    deleted, notes = [], []

    def delete(workspace, *, generation, revision):
        # Only once its replacement exists, and only as it was stopped: one another
        # checkout used since is kept, and the command goes on.
        deleted.append((workspace, generation, revision, service.workspace_count))
        raise LeanWarpCloudError(409, "workspace_changed", "used")

    monkeypatch.setattr(cloud, "delete", delete)
    session._warning = notes.append
    service.max_spend_microusd = None
    # Another checkout built the same configuration under a different name.
    service.base_changes = []
    service.environment["environment_id"] = "ready"
    cloud.connect_environment(root, base="other")
    service.other_environments = [
        {**service.environment, "base": service.environment_bases["ready"]}
    ]
    del service.bases[("p", "branch")]
    # A folder that attached to the workspace, rather than creating it, keeps it.
    mark = session.automatic.read_bytes()
    session.automatic.unlink()
    session.submit("check", {"file": "P.lean"})
    assert clock.sleeps == [1]
    assert sent(service, "/environments")[-1]["confirm_environment_id"] == "ready"
    assert sent(service, "/workspaces")[-1]["environment_id"] == "ready"
    assert service.workspace_count == 2 and service.operation["kind"] == "check"
    assert deleted == [] and "Replaced workspace" in notes[-2] and "Kept" in notes[-1]
    # The folder that created it deletes it once its replacement exists.
    session.automatic.write_bytes(mark)
    (root / "lakefile.toml").write_text('name = "p"\nversion = "2"\n')
    service.environment["environment_id"] = "again"
    cloud.connect_environment(root, base="other")
    service.other_environments = [
        {**service.environment, "base": service.environment_bases["again"]}
    ]
    service.bases.pop(("p", "branch"), None)
    session.submit("check", {"file": "P.lean"})
    assert sent(service, "/workspaces")[-1]["environment_id"] == "again"
    assert service.workspace_count == 3 and deleted == [("w", 1, 0, 3)]
    assert notes[-1] == "Kept the replaced workspace w: another checkout used it."

    # No shared limit is required. Recover a lost workspace response without
    # selecting the build or paying twice.
    (root / "lean-toolchain").write_text("leanprover/lean4:v4.27.0")
    service.base_changes = ["lean-toolchain"]
    mark = session.automatic.read_bytes()
    session.automatic.unlink()  # An older or --no-build connection has no permission.
    with pytest.raises(SessionError, match="connect --new-base"):
        session.sync()
    session.automatic.write_bytes(mark)
    service.environment.update(environment_id="built", state="building")
    client = mock_cloud(service.handle, retries=0)
    monkeypatch.setattr(client, "resources", resources)
    monkeypatch.setattr(cli, "load_client", lambda **_: client)
    assert cli.main(["--project", str(root), "check", "P.lean", "--wait", "2"]) == 3
    output = capsys.readouterr()
    timeout = json.loads(output.out)
    assert timeout["error"] == "connect_timeout" and clock.sleeps[-1] == 2
    assert "continues" in timeout["message"]
    assert "leanwarp sync" in timeout["message"] and "leanwarp environments" in output.err
    assert "dependencies changed. A rebuild has started" in output.err
    assert session._running_build() == {"environment_id": "built", "attempt_id": "a"}
    assert service.workspace_count == 3
    selection = sent(service, "/environments")[-1]
    assert selection["base_action"] == "first" and selection["base"].startswith("auto-")
    service.environment["state"] = "ready"
    service.credit = 0  # Rejoining the finished build needs no further build hold.
    service.base_changes = []
    service.lose = "/workspaces"
    with pytest.raises(LeanWarpTransportError):
        session.sync()
    assert sent(service, "/environments")[-1]["base_action"] == "reuse"
    pending = session._read()["pending"]
    assert pending["method"] == "create_workspace"
    service.receipts["workspaces:" + pending["idempotency_key"]][1]["workspace_id"] = "new"
    ProjectSession(cloud, root).sync()
    assert service.workspace_count == 4 and session._read()["environment"][0] == "built"
    # The creation's response was lost: the old workspace stays as it was.
    assert deleted == [("w", 1, 0, 3)]
    assert json.loads(session.automatic.read_bytes()) == {"workspace_id": "new", "base": "branch"}


def test_sync_reports_replacement_and_a_new_checkout_reuses_it(lake, monkeypatch, capsys):
    from leanwarp_cloud import cli

    root, service, cloud, session = lake
    session.connect()
    (root / "lakefile.toml").write_text('name = "p"\nversion = "2"\n')
    automatic = environment_module.project_inputs(root).automatic_base
    # The change broke two of the project's modules: the new base is built without them.
    failed = ["P/A.lean", "P/B.lean"]
    service.environment["project"] = {"modules": 4, "built": 2, "readers": 0, "failed": failed}
    monkeypatch.setattr(session_module, "build_hold", lambda _: 1)

    def handle(request):
        if request.method == "POST" and request.url.path.endswith("/environments"):
            service.base_changes = (
                ["lakefile.toml"] if json.loads(request.content)["base"] == "default" else []
            )
        return service.handle(request)

    cloud._client._transport = httpx.MockTransport(handle)
    monkeypatch.setattr(cli, "load_client", lambda **_: contextlib.nullcontext(cloud))
    monkeypatch.setattr(
        cloud, "stop", lambda *a, **kw: {"workspace_id": "w", "generation": 1, "state": "stopped"}
    )
    deleted = []
    monkeypatch.setattr(cloud, "delete", lambda workspace, **kw: deleted.append(workspace))
    assert cli.main(["--project", str(root), "sync"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["revision"] == 0
    assert "Prepared a new environment" in output.err and "Replaced workspace w" in output.err
    assert "Deleted the previous workspace w" in output.err and deleted == ["w"]
    # As a first connect says it.
    assert (
        "leanwarp: the base holds 2 of the project's 4 modules. 2 failed to build "
        "(P/A.lean, P/B.lean): run `leanwarp check-files` on them to see the errors\n"
    ) in output.err

    other = write_project(root.parent / "other")
    shutil.copyfile(root / "lakefile.toml", other / "lakefile.toml")
    assert cli.main(["--project", str(other), "connect", "--base", "default"]) == 2
    refused = capsys.readouterr()
    assert json.loads(refused.out)["error"] == "base.changed" and "A base build" not in refused.err
    assert cli.main(["--project", str(other), "connect"]) == 0
    reused = capsys.readouterr()
    assert json.loads(reused.out)["environment"]["base"]["name"] == automatic
    assert sent(service, "/environments")[-1]["base_action"] == "reuse"
    assert "A base build" not in reused.err


def test_explicit_rebuild_keeps_only_uncommitted_workspace_spending(lake, monkeypatch):
    root, service, cloud, session = lake
    session.connect(base="branch", max_spend_microusd=2000000)
    service.charged, service.held = 500000, 100000
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"p","packages":[],"x":1}')
    monkeypatch.setattr(
        cloud, "stop", lambda *a, **kw: {"workspace_id": "w", "generation": 1, "state": "stopped"}
    )
    session.connect(new_base=True)
    assert sent(service, "/environments")[-1]["base"] == "branch"
    assert sent(service, "/workspaces")[-1]["max_spend_microusd"] == 1400000


def test_a_rejected_run_learns_the_changes_it_committed(lake):
    root, service, _, session = lake
    session.connect()
    (root / "P/A.lean").write_text("def a := 10\n")
    session.sync()
    (root / "P/A.lean").write_text(FILES["P/A.lean"])
    (root / "P/B.lean").unlink()
    service.reject_submission = True
    with pytest.raises(LeanWarpCloudError):
        session.submit("check", {"file": "P.lean"})
    journal = json.loads(session.path.read_text())
    assert journal["files"] == {"P/B.lean": None} == service.sources
    assert (journal["revision"], journal["pending"]) == (service.revision, None)
    # One that committed nothing: the file stays deleted there until a later sync.
    (root / "P/B.lean").write_text(FILES["P/B.lean"])
    service.reject = True
    with pytest.raises(LeanWarpCloudError):
        session.submit("check", {"file": "P.lean"})
    assert json.loads(session.path.read_text())["files"] == {"P/B.lean": None}
    # One whose folder moved as the service was asked: that ends it, the read saved.
    manifest = session._manifest

    def moved(*args: Any) -> Any:
        raise ProjectError("the project's folder moved")

    session._manifest, service.reject = moved, True
    with pytest.raises(ProjectError, match="folder moved"):
        session.submit("check", {"file": "P.lean"})
    assert json.loads(session.path.read_text())["pending"]["method"] == "reconcile_upload"
    session._manifest = manifest
    session.sync()
    assert service.sources == {}


def test_what_a_base_lists(tmp_path):
    root = write_project(tmp_path / "project")
    (root / "lake-manifest.json").write_text(
        json.dumps(
            {
                "version": "1.1.0",
                "name": "p",
                "packages": [{"type": "path", "name": "dep", "dir": "dep/inner"}],
            }
        )
    )
    unlisted = [".lake/X.lean", ".hidden/X.lean", "dep/inner/X.lean", "lakefile.lean", "Out.lean"]
    listed = ["vendor/X.lean", "sub/lakefile.lean", "dep/Y.lean", "Ünïcode.lean", "Mathlib/X.lean"]
    for name in (*unlisted, *listed):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("-- x\n")
    (root / "Latin1.lean").write_bytes(b"-- caf\xe9\n")
    (root / ".gitignore").write_text("/Out.lean\n")
    (root / "link.txt").symlink_to(root / "P.lean")
    assert set(read_sources(root).files) == {*FILES, *listed, "Latin1.lean"}


def test_a_lake_project_connected_before_bases_reconnects(lake):
    _, service, _, session = lake
    session.connect()
    state = json.loads(session.path.read_text())
    del state["base"]
    session.path.write_text(json.dumps(state))
    service.requests.clear()
    with pytest.raises(SessionError, match=r"stop.*disconnect.*connect"):
        session.sync()
    assert service.requests == []


def test_connect_refuses_what_a_sync_would_and_names_a_shared_bases_missing_files(lake, tmp_path):
    root, service, cloud, session = lake
    (root / "P/Big.lean").write_bytes(b"a" * (sources_module.MAX_FILE_BYTES + 1))
    # Before a worker starts: every sync would refuse it.
    with pytest.raises(ProjectError, match="larger than"):
        session.connect()
    assert service.workspace_count == 0
    (root / "P/Big.lean").unlink()
    assert "note" not in session.connect()
    # Another folder with the same package and lakefile joins that base, which says so.
    twin = write_project(tmp_path / "twin")
    (twin / "P/B.lean").unlink()
    note = ProjectSession(cloud, twin).connect()["note"]
    assert note.startswith("the base `default` has 1 file(s) this folder does not (P/B.lean)")
    assert "`leanwarp connect --base NAME`" in note


def test_connect_names_data_files_before_the_build_and_in_its_answer(lake):
    root, service, cloud, _ = lake
    (root / "P/Data.lean").write_text('def a := include_str "a.txt"\n')
    told = []

    def progress(environment):
        # Refused for its missing files alone: no build has started.
        told.append((environment["phase"], environment.get("notes"), service.built))

    service.built = 0
    warned: list[str] = []
    session = ProjectSession(cloud, root, warn=warned.append)
    note = session.connect(progress=progress)["note"]
    assert note.startswith("1 file(s) read a data file") and "(P/Data.lean)" in note
    assert told[1] == ("uploading", (note,), 0)
    assert warned == []
    # With its base built there is no build to say it: a worker's start waits for it.
    session.path.unlink()

    def broken(note: str) -> None:
        warned.append(note)
        raise OSError("closed")

    ProjectSession(cloud, root, warn=broken).connect()
    assert warned == [note]


def test_a_lakefile_toml_that_changes_only_in_comments_keeps_its_base(lake):
    root, service, _, session = lake
    session.connect()
    body = sent(service, "/environments")[-1]
    (root / "lakefile.toml").write_text('# the project\nname   =   "p" # its package\n')
    # Not `base.changed`: the same configuration, sent as it connected, also by a
    # later connect.
    assert session.sync()["revision"] == 0
    kept = session._connected_lakefile()
    assert kept == b'name = "p"\n'
    request = environment_module.project_inputs(root, lakefile_like=kept).request
    assert request["lakefile"] == body["lakefile"]
    # Its types count: `true` is no `1`.
    assert not environment_module._same_toml(b"x = true\n", b"x = 1\n")
    # A folder connected before it kept its lakefile.toml keeps it at its next command.
    session.lakefile.unlink()
    (root / "lakefile.toml").write_text('name = "p"\n')
    session.sync()
    assert session._connected_lakefile() == b'name = "p"\n'
    session.connect(build=False)
    (root / "lakefile.toml").write_text('name = "q"\n')
    service.base_changes = ["lakefile.toml"]
    with pytest.raises(SessionError) as changed:
        session.sync()
    assert changed.value.code == "base.changed"
