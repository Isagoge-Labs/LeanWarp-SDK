from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from leanwarp_cloud import (
    LeanWarpCloud,
    LeanWarpCloudError,
    LeanWarpTransportError,
    OperationOutcome,
    OperationTimeout,
    ProjectSession,
    SessionError,
)
from leanwarp_cloud import session as session_module
from leanwarp_cloud.mcp_server import create_server
from leanwarp_cloud.outcome import reported
from leanwarp_cloud.project import ProjectError
from leanwarp_cloud.session import UsageError

REJECTED = {"status": "rejected", "failure": {"kind": "axioms"}, "diagnostics": []}
BUSY = {
    "code": "workspace_busy",
    "message": "Another operation is running in this workspace. Wait for it or cancel it first.",
}
TOOLCHAIN = "leanprover/lean4:v4.26.0"


CHECK = {"file": "Main.lean"}


def uploaded(content: bytes) -> dict[str, bytes]:
    """The files of one upload request: each a line with its digest and size, then its
    bytes."""
    files = {}
    while content:
        line, content = content.split(b"\n", 1)
        name, size = line.decode().split(" ")
        files[name], content = content[: int(size)], content[int(size) :]
    return files


def mock_cloud(handler: Callable[[httpx.Request], httpx.Response], **options: Any) -> LeanWarpCloud:
    """A client whose every request `handler` answers, at the fake services' host."""
    return LeanWarpCloud(
        "secret", base_url="https://api.example", transport=httpx.MockTransport(handler), **options
    )


class Service:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.receipts: dict[str, tuple[bytes, dict[str, Any]]] = {}
        # The workspace's own files: over a base, its changes, None for a deleted one.
        self.sources: dict[str, str | None] = {}
        # Each project's bases by name, as the listing digest one is built from.
        self.bases: dict[tuple[str, str], str] = {}
        self.base_sha256: str | None = None
        # The names a connect finds changed since its base was built.
        self.base_changes: list[str] = []
        self.revision = 0
        self.operation: dict[str, Any] = {}
        self.lose = ""
        self.reject = False
        # What the next writes meet before the service reads them.
        self.faults: list[Exception | httpx.Response] = []
        # Refuse the next combined request's submission after committing its update.
        self.reject_submission = False
        self.workspace_count = 0
        # What a workspace read says, asked for, of the checks it holds at once.
        self.capacity_note: str | None = None
        self.max_spend_microusd: int | None = None
        # Whether an agent set the workspace's limit (`budget set`): the owner's otherwise.
        self.agent_managed = False
        # What the workspace has charged and its worker holds, and the account's credit.
        self.charged = self.held = 0
        self.credit = 10**9
        # What the account's shared limit leaves, when the owner set a total.
        self.account_available: int | None = None
        # What the workspace's worker reserves when it starts, when the service says.
        self.startup_hold: int | None = None
        self.final_hold: int | None = None
        # Operation reads before a submitted operation completes; zero completes on submit.
        self.pending_polls = 0
        self.fail_operation_reads = 0
        self._completion: dict[str, Any] = {}
        # Where a submitted operation's time went, when the service says.
        self.timing: dict[str, int] = {}
        # The result a submitted operation completes with, built from its request.
        self.result_for: Any = lambda body: dict(REJECTED)
        # The project's environment, as the service reports it, and what built it.
        self.environment: dict[str, Any] = {
            "environment_id": "e",
            "attempt_id": "a",
            "state": "ready",
            "lean_toolchain": TOOLCHAIN,
            "dependencies": [],
        }
        self.environment_requests: list[dict[str, Any]] = []
        # The account's other environments, as its listing names them.
        self.other_environments: list[dict[str, Any]] = []
        # The base of each environment a submission answered with, by its ID, and the
        # configuration it was submitted with.
        self.environment_bases: dict[str, dict[str, Any]] = {}
        self.environment_configurations: dict[str, dict[str, Any]] = {}
        self.blobs: dict[str, bytes] = {}
        # What a single workspace's read names as its check identity, and what an
        # operation's worker named, when not the same.
        self.check_identity: str | None = None
        # What a workspace's read names as its change limits; none, as before them.
        self.change_limits: dict[str, int] | None = None
        self.source_reads: dict[str, list[str]] | None = None
        # The source directories a workspace's read names; none, as an older API.
        self.source_dirs: list[str] | None = None
        self.worker_identity: str | None = None

    def _budget(self, request: httpx.Request) -> httpx.Response:
        """`GET /budget` and `PUT /workspaces/w/budget`, as the service answers them."""
        if request.method == "PUT":
            body = json.loads(request.content)
            if self.max_spend_microusd is not None and not self.agent_managed:
                return httpx.Response(403, json={"error": {"code": "limit_protected"}})
            if body["expected_limit_microusd"] != self.max_spend_microusd:
                return httpx.Response(409, json={"error": {"code": "limit_conflict"}})
            self.max_spend_microusd = body["limit_microusd"]
            self.agent_managed = self.max_spend_microusd is not None
        cap, named = self.max_spend_microusd, request.url.params.get("workspace_id")
        workspace = {
            "workspace_id": "w",
            "limit_microusd": cap,
            "charged_microusd": str(self.charged),
            "available_microusd": None
            if cap is None
            else str(max(cap - self.charged - self.held, 0)),
            "editable_by": "agent" if self.agent_managed else "owner",
            "startup_hold_microusd": None if self.startup_hold is None else str(self.startup_hold),
            "final_hold_microusd": None if self.final_hold is None else str(self.final_hold),
        }
        return httpx.Response(
            200,
            json={
                "as_of": "2026-12-14T00:00:00Z",
                "account": {
                    "chosen": False,
                    "limit_microusd": None,
                    "since": None,
                    "charged_microusd": str(self.charged),
                    "available_microusd": None
                    if self.account_available is None
                    else str(self.account_available),
                    "editable_by": "owner",
                },
                "credit": {"available_microusd": str(self.credit - self.held)},
                "workspace": workspace if request.method == "PUT" or named else None,
            },
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/account"):
            return httpx.Response(200, json={"owner_id": "owner-a"})
        if path.endswith("/resources"):
            return httpx.Response(
                200,
                json={
                    "default_resource_profile": "elastic-v1",
                    "resources": [{"name": "elastic-v1"}],
                },
            )
        if path.endswith("/budget"):
            return self._budget(request)
        if path.endswith("/versions"):
            return httpx.Response(
                200,
                json={
                    "toolchains": [
                        {"lean_toolchain": TOOLCHAIN, "public_mathlib_commits": ["a" * 40]}
                    ]
                },
            )
        if path.endswith("/environment-uploads"):
            blobs = json.loads(request.content)["blobs"]
            return httpx.Response(
                201,
                json={
                    "upload_id": "u",
                    "expires_at": "2026-09-16T01:00:00Z",
                    "missing": sorted(blobs.keys() - self.blobs.keys()),
                },
            )
        if "/environment-uploads/" in path:
            self.blobs |= uploaded(request.content)
            return httpx.Response(204)
        if path.endswith("/environments") and request.method == "POST":
            body = json.loads(request.content)
            needed = {
                *([body["lakefile"]["sha256"]] if "lakefile" in body else []),
                *(tree["sha256"] for tree in body.get("path_trees", [])),
            }
            view: dict[str, Any] = {}
            configuration = {
                key: value
                for key, value in body.items()
                if key
                not in ("project", "base", "base_action", "confirm_environment_id", "new_workspace")
            }
            if (confirm := body.get("confirm_environment_id")) is not None:
                # Only that environment, with its configuration and its base; no name
                # moves, and anything else is not found.
                known = self.environment_bases.get(confirm)
                if (
                    known is None
                    or known["sha256"] != body["project"]["sha256"]
                    or self.environment_configurations.get(confirm) != configuration
                ):
                    return httpx.Response(404, json={"error": {"code": "not_found"}})
                if self.base_changes:
                    # A read of that environment's build differs.
                    error = {"code": "base_changed", "changed": self.base_changes}
                    return httpx.Response(409, json={"error": error})
                if known["sha256"] not in self.blobs:
                    # Its listing lost: asked for again, as the service asks.
                    error = {"code": "upload_required", "blobs": [known["sha256"]]}
                    return httpx.Response(409, json={"error": error})
                self.base_sha256 = known["sha256"]
                self.environment_requests.append(body)
                # Labeled, as the service labels it, by the base name asked under.
                named = {**known, "name": body["base"]}
                confirmed = {**self.environment, "environment_id": confirm, "base": named}
                return httpx.Response(200, json=confirmed)
            if project := body.get("project"):
                pointer = project["name"], body["base"]
                pointed = None if body["base_action"] == "new" else self.bases.get(pointer)
                if pointed is None and body["base_action"] == "reuse":
                    return httpx.Response(404, json={"error": {"code": "base_missing"}})
                if pointed is not None and self.base_changes:
                    error = {"code": "base_changed", "changed": self.base_changes}
                    return httpx.Response(409, json={"error": error})
                if pointed is None:
                    if request.url.params.get("check_build") == "true":
                        return httpx.Response(409, json={"error": {"code": "build_required"}})
                    needed.add(project["sha256"])
            if needed - set(self.blobs):
                return httpx.Response(409, json={"error": {"code": "upload_required"}})
            if project:
                self.base_sha256 = pointed or project["sha256"]
                self.bases[pointer] = self.base_sha256
                # The public view, which names no path dependency.
                view["base"] = {
                    "name": body["base"],
                    "sha256": self.base_sha256,
                    "project": project["name"],
                }
                self.environment_bases[self.environment["environment_id"]] = view["base"]
                self.environment_configurations[self.environment["environment_id"]] = configuration
            self.environment_requests.append(body)
            return httpx.Response(200, json={**self.environment, **view})
        if path.endswith("/base"):
            return httpx.Response(200, content=self.blobs[str(self.base_sha256)])
        if "/environments/" in path and path.endswith("/cancel"):
            # Only the attempt that still builds is cancelled, as the service does.
            if self.environment["state"] != "building" or (
                json.loads(request.content)["attempt_id"] != self.environment["attempt_id"]
            ):
                return httpx.Response(409, json={"error": {"code": "attempt_finished"}})
            # While it retires, cancelling changes nothing it shows.
            if self.environment.get("phase") != "retiring":
                self.environment = {**self.environment, "state": "cancelled", "phase": "cancelled"}
            return httpx.Response(200, json=self.environment)
        if "/environments/" in path and path.endswith("/retry"):
            # A finished attempt is built again: here, at once.
            self.environment = {**self.environment, "state": "ready", "phase": None}
            return httpx.Response(202, json=self.environment)
        if path.endswith("/environments") and request.method == "GET":
            return httpx.Response(
                200, json={"environments": [self.environment, *self.other_environments]}
            )
        if "/environments/" in path and request.method == "GET":
            served = path.rsplit("/", 1)[-1]
            if (known := self.environment_bases.get(served)) is not None:
                return httpx.Response(
                    200, json={**self.environment, "environment_id": served, "base": known}
                )
            # As asked for: the project's environment, under whatever ID was read.
            return httpx.Response(200, json={**self.environment, "environment_id": served})
        combined = (
            request.url.params.get("check_inputs") == "true" and self.source_reads is not None
        )
        if request.method == "GET" and (path.endswith("/files") or combined):
            digests = {
                name: None if text is None else hashlib.sha256(text.encode()).hexdigest()
                for name, text in self.sources.items()
            }
            manifest = {
                "workspace_id": "w",
                "revision": self.revision,
                "files": digests,
                "base_sha256": self.base_sha256,
            }
            if combined:
                return httpx.Response(
                    200,
                    json={
                        "workspace_id": "w",
                        "environment_id": "e",
                        "revision": self.revision,
                        "check_identity": self.check_identity,
                        "source_dirs": self.source_dirs,
                        "check_inputs": {
                            "project": self.environment["project"],
                            "source_reads": self.source_reads,
                            "base_sha256": self.base_sha256,
                            "files": digests,
                        },
                    },
                )
            return httpx.Response(200, json=manifest)
        if request.method == "GET":
            if "/operations/" in path and self.fail_operation_reads:
                self.fail_operation_reads -= 1
                raise httpx.ConnectError("connection reset", request=request)
            if "/operations/" in path and self.pending_polls:
                self.pending_polls -= 1
                if not self.pending_polls:
                    self.operation = self._completion
            value = (
                self.operation
                if "/operations/" in path
                else {
                    "workspace_id": "w",
                    "environment_id": "e",
                    "revision": self.revision,
                    "max_spend_microusd": self.max_spend_microusd,
                    "generation": 1,
                    "check_identity": self.check_identity,
                    "source_dirs": self.source_dirs,
                    "capacity_note": (
                        self.capacity_note
                        if request.url.params.get("capacity_note") == "true"
                        else None
                    ),
                    **({} if self.change_limits is None else {"change_limits": self.change_limits}),
                }
            )
            return httpx.Response(200, json=value)
        if self.faults:
            # Nothing of the request was read.
            fault = self.faults.pop(0)
            if isinstance(fault, Exception):
                raise fault
            return fault
        # Updates and submissions keep separate idempotency records, as the service does.
        key = path.rsplit("/", 1)[-1] + ":" + request.headers.get("Idempotency-Key", "")
        if key in self.receipts:
            body, result = self.receipts[key]
            assert body == json.loads(request.content)
            return httpx.Response(200, json=result)
        body = json.loads(request.content)
        if self.reject:
            self.reject = False
            return httpx.Response(409, json={"error": {"code": "revision_conflict"}})
        if path.endswith("/workspaces"):
            self.workspace_count += 1
            self.max_spend_microusd, self.agent_managed = body.get("max_spend_microusd"), False
            result = {
                "workspace_id": "w",
                "revision": 0,
                "max_spend_microusd": self.max_spend_microusd,
            }
        elif path.endswith("/files"):
            if self.operation.get("state") in ("queued", "running"):
                return httpx.Response(409, json={"error": BUSY})
            result = self._commit(body)
        elif path.endswith("/run"):
            # The combined request: an update when sources changed, then the submission.
            changes = ("files", "delete_paths", "restore_paths")
            if any(body.get(name) for name in changes):
                update = {
                    name: body[name] for name in ("expected_revision", *changes) if name in body
                }
                self.receipts["files:" + key.split(":", 1)[1]] = update, self._commit(update)
            if self.reject_submission:
                self.reject_submission = False
                return httpx.Response(409, json={"error": {"code": "operation_limit_exceeded"}})
            body = {**body, "expected_revision": self.revision}
            operation = self._submit(body)
            if self.pending_polls and float(request.url.params.get("wait_seconds", 0)) > 0:
                # Held as a held read is: the last poll ends the operation within it.
                self.pending_polls -= 1
                if not self.pending_polls:
                    self.operation = operation = self._completion
            # Its submission is the separate request's, under the same key.
            submission = {name: value for name, value in body.items() if name not in changes}
            self.receipts["operations:" + key.split(":", 1)[1]] = submission, operation
            result = {"workspace_id": "w", "revision": self.revision, "operation": operation}
        else:
            assert path.endswith("/operations")
            result = self._submit(body)
        self.receipts[key] = json.loads(request.content), result
        if self.lose and path.endswith(self.lose):
            self.lose = ""
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, json=result)

    def _commit(self, body: dict[str, Any]) -> dict[str, Any]:
        assert body["expected_revision"] == self.revision
        before = dict(self.sources)
        if self.base_sha256 is not None:
            base = json.loads(self.blobs[self.base_sha256])["files"]
            # Only a file the base has is deleted, and no file is sent as the base has it.
            assert set(body["delete_paths"]) <= base.keys()
            for name, text in body["files"].items():
                assert base.get(name, [None])[0] != hashlib.sha256(text.encode()).hexdigest()
        self.sources.update(body["files"])
        for name in body["delete_paths"]:
            if self.base_sha256 is None:
                del self.sources[name]
            else:
                self.sources[name] = None
        for name in body.get("restore_paths", ()):
            del self.sources[name]
        self.revision += self.sources != before
        return {"workspace_id": "w", "revision": self.revision}

    def _submit(self, body: dict[str, Any]) -> dict[str, Any]:
        assert body["expected_revision"] == self.revision
        self.operation = {
            "operation_id": f"op-{len(self.receipts)}",
            "workspace_id": "w",
            "kind": body["kind"],
            "state": "completed",
            "revision": self.revision,
            "base_sha256": self.base_sha256,
            "check_identity": self.worker_identity or self.check_identity,
            **({"timing": self.timing} if self.timing else {}),
            "result": {
                "operation_id": f"op-{len(self.receipts)}",
                "revision": self.revision,
                "generation": 1,
                "result": self.result_for(body),
            },
        }
        if self.pending_polls:
            self._completion = self.operation
            self.operation = {**self.operation, "state": "queued", "result": None}
        return self.operation


@pytest.fixture
def project(tmp_path: Path):
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.26.0\n")
    (tmp_path / "lake-manifest.json").write_text('{"version":"1.1.0","packages":[]}')
    (tmp_path / "Main.lean").write_text("theorem candidate : True := by trivial\n")
    service = Service()
    with LeanWarpCloud(
        "secret",
        base_url="https://api.example",
        retries=0,
        transport=httpx.MockTransport(service.handle),
    ) as cloud:
        yield tmp_path, service, cloud, ProjectSession(cloud, tmp_path)


@pytest.mark.parametrize("kind", ["workspaces", "files", "operations", "run"])
def test_lost_response_recovers_exact_intent_after_restart(project, kind):
    root, service, cloud, session = project
    if kind != "workspaces":
        session.connect()
    if kind == "operations":
        session.sync()
    service.lose = "/" + kind
    with pytest.raises(LeanWarpTransportError):
        if kind == "workspaces":
            session.connect()
        elif kind == "files":
            session.sync()
        else:
            session.submit(
                "verify_target",
                {
                    "file": "Main.lean",
                    "candidate_declaration": "candidate",
                    "target_statement": "True",
                },
            )
    journal = json.loads((root / ".leanwarp/session.json").read_text())
    assert journal["pending"] and "secret" not in json.dumps(journal)
    (root / "Main.lean").write_text("theorem candidate : False := by sorry\n")
    resumed = ProjectSession(cloud, root)
    count = len(service.receipts)
    recovered = resumed.recover()
    assert len(service.receipts) == count
    if kind in {"operations", "run"}:
        # A recovered submission is its operation, however it was sent.
        assert recovered["operation_id"] == service.operation["operation_id"]
    assert service.workspace_count == 1
    assert json.loads((root / ".leanwarp/session.json").read_text())["pending"] is None
    if kind in {"files", "run"}:
        assert "True" in service.sources["Main.lean"]
        resumed.sync()
        assert "False" in service.sources["Main.lean"]


def test_a_busy_workspace_waits_for_own_and_other_operations(project, monkeypatch):
    root, service, _, session = project
    session.connect()
    session.sync()
    service.pending_polls, service.lose = 2, "/operations"
    with pytest.raises(LeanWarpTransportError):
        session.submit("check", {"file": "Main.lean"})
    (root / "Main.lean").write_text("theorem candidate : True := ⟨⟩\n")
    # The sync sends the check again first, which then holds the workspace.
    own = service.operation["operation_id"]
    assert session.sync()["revision"] == 2
    assert service.operation["operation_id"] == own and service.operation["state"] == "completed"
    # Another client's operation: wait without reading or cancelling it.
    from .test_retries import Clock

    clock = Clock(monkeypatch)
    service.faults = [httpx.Response(409, json={"error": BUSY})] * 2
    before = len(service.requests)
    service.pending_polls = 1
    result = session.submit_and_wait("check", CHECK, wait_seconds=2.5)
    assert result["state"] == "completed"
    writes = [r for r in service.requests[before:] if r.method == "POST"]
    assert len(writes) == 3 and all(r.url.path.endswith("/run") for r in writes)
    assert len({(r.headers["Idempotency-Key"], r.content) for r in writes}) == 1
    assert clock.sleeps == [1, 1]
    # The last half second can be held, with time to receive its response.
    assert writes[-1].url.params["wait_seconds"] == "0.500"
    assert writes[-1].extensions["leanwarp_deadline"] is None
    service.faults = [httpx.Response(409, json={"error": BUSY})] * 3
    with pytest.raises(LeanWarpCloudError, match="timed out waiting") as busy:
        session.submit_and_wait("check", CHECK, wait_seconds=1.5)
    assert clock.sleeps[-2:] == [1, 0.5] and len(service.faults) == 1
    assert busy.value.code == "workspace_busy"
    assert session._read()["pending"] is None


def test_changed_sources_deletions_and_proof_rejection_preserve_workspace(project):
    root, service, _, session = project
    session.connect()
    (root / "Helper.lean").write_text("def n := 1")
    session.submit("check", {"file": "Main.lean"})
    revision = service.revision
    session.sync()
    assert service.revision == revision
    (root / "Helper.lean").unlink()
    (root / "Main.lean").write_text("theorem candidate : False := by sorry")
    result = session.submit(
        "verify_target",
        {"file": "Main.lean", "candidate_declaration": "candidate", "target_statement": "True"},
    )
    assert not OperationOutcome(result).verified
    assert "Helper.lean" not in service.sources
    assert service.workspace_count == 1
    assert service.revision == revision + 1


def test_pending_request_owns_nested_payload_and_recovers_exact_snapshot(project, monkeypatch):
    root, service, cloud, session = project
    session.connect()
    session.sync()
    tactics = ["simp"]
    submit = cloud.submit

    def mutate_caller_then_submit(**arguments):
        tactics.append("omega")
        return submit(**arguments)

    monkeypatch.setattr(cloud, "submit", mutate_caller_then_submit)
    service.lose = "/operations"
    with pytest.raises(LeanWarpTransportError):
        session.submit("try_tactics", {"file": "Main.lean", "tactics": tactics})
    pending = json.loads((root / ".leanwarp/session.json").read_text())["pending"]
    assert pending["arguments"]["payload"]["tactics"] == ["simp"]
    wire, _ = service.receipts["operations:" + pending["idempotency_key"]]
    assert wire["payload"] == pending["arguments"]["payload"]
    count = len(service.receipts)
    ProjectSession(cloud, root).recover()
    assert len(service.receipts) == count
    assert json.loads((root / ".leanwarp/session.json").read_text())["pending"] is None


def test_definite_rejection_does_not_poison_next_request(project):
    _, service, _, session = project
    session.connect()
    service.reject = True
    with pytest.raises(LeanWarpCloudError):
        session.sync()
    session.sync()
    assert service.revision == 1


@pytest.mark.parametrize("kind", ["files", "run"])
@pytest.mark.parametrize("earlier", ["none", "lost", "accepted", "accepted-unchanged"])
def test_a_request_the_service_stopped_reading_does_not_hold_the_project(project, kind, earlier):
    """The next command sends the files as they are, unless an earlier attempt of the
    same request may have started work."""
    root, service, _, session = project
    session.connect()
    send = session.sync if kind == "files" else lambda: session.submit("check", CHECK)
    if earlier == "accepted-unchanged":
        # Another checkout sent these files: accepting them again moves no revision.
        service.sources = {"Main.lean": (root / "Main.lean").read_text()}
    if earlier == "lost":
        service.faults.append(httpx.ReadError("connection lost"))
    if earlier.startswith("accepted"):
        service.lose = "/" + kind
    if earlier != "none":
        with pytest.raises(LeanWarpTransportError):
            send()
    (root / "Main.lean").write_text("def edited := 1\n")
    slow = {"code": "request_body_timeout", "message": "The request body arrived too slowly"}
    service.faults.append(httpx.Response(408, json={"error": slow}))
    with pytest.raises(LeanWarpCloudError, match="too slowly") as refused:
        send()
    assert refused.value.retryable is True and service.faults == []
    journal = json.loads(session.path.read_text())
    if kind == "run" and earlier != "none":
        # Its work may run, so it stays to be resent, and is then this project's own.
        assert journal["pending"]["method"] == "run"
        assert session.recover()["operation_id"] == service.operation["operation_id"]
    else:
        assert journal["pending"] is None
    assert json.loads(session.path.read_text())["revision"] == service.revision
    session.sync()
    assert service.sources["Main.lean"] == "def edited := 1\n"


def test_plain_files_may_connect_with_retry(project):
    root, service, _, session = project
    # Plain files have no base: a retry is only of a failed toolchain environment.
    (root / "lake-manifest.json").unlink()
    session.connect(retry=True)
    assert service.workspace_count == 1


def test_lock_prevents_two_local_clients_from_mutating(project, monkeypatch):
    root, service, cloud, session = project
    session.connect()
    monkeypatch.setattr(session_module, "_LOCK_WAIT_SECONDS", 0)
    with session._locked(), pytest.raises(SessionError, match="another") as raised:
        ProjectSession(cloud, root).sync()
    assert raised.value.code == "project_busy" and raised.value.retryable is True
    assert service.revision == 0


def test_changed_environment_never_silently_upgrades(project):
    root, service, _, session = project
    session.connect()
    (root / "lean-toolchain").write_text("leanprover/lean4:v4.27.0")
    for command in (session.sync, session.connect):
        with pytest.raises(SessionError, match="changed since it was connected"):
            command()
    assert service.workspace_count == 1


def test_work_is_never_resent_once_the_project_changed(project):
    root, service, _, _ = project
    sent = []

    def flaky(request):
        # The first submission never reaches the service; the project changes during
        # the backoff before the automatic resend.
        if request.url.path.endswith("/run") and not sent:
            sent.append(request)
            (root / "lean-toolchain").write_text("leanprover/lean4:v4.27.0")
            raise httpx.ConnectError("unreachable", request=request)
        return service.handle(request)

    with LeanWarpCloud(
        "secret", base_url="https://api.example", retries=2, transport=httpx.MockTransport(flaky)
    ) as cloud:
        session = ProjectSession(cloud, root)
        session.connect()
        with pytest.raises(SessionError, match="changed since it was connected"):
            session.submit("check", {"file": "Main.lean"})
    assert len(sent) == 1 and service.operation == {}
    # A deliberate recovery still resends exactly what was saved.
    with LeanWarpCloud(
        "secret", base_url="https://api.example", retries=0, transport=httpx.MockTransport(flaky)
    ) as cloud:
        assert ProjectSession(cloud, root).recover()["kind"] == "check"
    # A resend runs the innermost check its own client installed, never another's.
    calls = []
    failed = set()

    def once(request):
        if request.url.host not in failed:
            failed.add(request.url.host)
            raise httpx.ConnectError("unreachable", request=request)
        return httpx.Response(200, json={})

    with (
        LeanWarpCloud(
            "secret", base_url="https://a.example", retries=1, transport=httpx.MockTransport(once)
        ) as first,
        LeanWarpCloud(
            "secret", base_url="https://b.example", retries=1, transport=httpx.MockTransport(once)
        ) as second,
        first.resends_checked(lambda: calls.append("first")),
        second.resends_checked(lambda: calls.append("second")),
    ):
        first._request("POST", "/v1/leanwarp/x", retry=True)
        second._request("POST", "/v1/leanwarp/x", retry=True)
    assert calls == ["first", "second"]


def test_unresolved_pre_environment_create_is_preserved_and_never_replayed(project):
    root, service, cloud, session = project
    path = root / ".leanwarp/session.json"
    path.parent.mkdir()
    state = {
        "schema": 1,
        "base_url": cloud.base_url,
        "owner_id": "owner",
        "environment": [TOOLCHAIN, "0" * 64],
        "files": {},
        "pending": {
            "method": "create_workspace",
            "arguments": {"bundle_id": "lean426", "max_spend_microusd": None},
            "idempotency_key": "a" * 32,
            "hashes": None,
        },
    }
    path.write_text(json.dumps(state))
    before = path.read_bytes()
    count = len(service.requests)
    with pytest.raises(SessionError, match="unfinished workspace creation from an older SDK"):
        session.recover()
    assert path.read_bytes() == before
    assert len(service.requests) == count


def test_malformed_journal_is_not_overwritten(project):
    root, _, _, session = project
    session.connect()
    journal = root / ".leanwarp/session.json"
    journal.write_text("{broken")
    with pytest.raises(SessionError, match="damaged"):
        session.sync()
    assert journal.read_text() == "{broken"


def _verified_operation(revision: int = 2) -> dict[str, Any]:
    """A completed verify_target whose receipt names the checker's policy."""
    return {
        "operation_id": "op",
        "revision": revision,
        "state": "completed",
        "kind": "verify_target",
        "result": {
            "operation_id": "op",
            "revision": revision,
            "generation": 1,
            "result": {
                "status": "ok",
                "receipt": {
                    "policy": "fixed_target_kernel_check_v2",
                    "candidate_declaration": "proof",
                },
            },
        },
    }


def test_proof_acceptance_requires_matching_runtime_receipt():
    op = _verified_operation()
    del op["result"]["result"]["receipt"]
    assert not OperationOutcome(op).verified
    # Only the checker's policies are a verification.
    op["result"]["result"]["receipt"] = {"policy": "fixed_target_kernel_check_v1"}
    assert not OperationOutcome(op).verified
    op["result"]["result"]["receipt"] = {
        "policy": "fixed_target_kernel_check_v2",
        "candidate_declaration": "proof",
    }
    assert OperationOutcome(op).verified
    op["result"]["result"]["receipt"]["policy"] = "fixed_target_kernel_check_v3"
    assert OperationOutcome(op).verified
    op["result"]["revision"] = 1
    assert not OperationOutcome(op).verified
    # Nor does a response pass for a batch this SDK split, which has no receipt.
    assert not OperationOutcome({**op, "operations": []}).verified
    op["result"]["revision"] = 2
    op["state"] = "cancelled"
    assert not OperationOutcome(op).verified


def test_invalid_timeout_never_persists_an_unsendable_request(project):
    root, _, _, session = project
    session.connect()
    with pytest.raises(ValueError):
        session.submit("check", {"file": "Main.lean"}, timeout_seconds=0)
    assert json.loads((root / ".leanwarp/session.json").read_text())["pending"] is None
    session.submit("check", {"file": "Main.lean"})


@pytest.mark.parametrize(
    "field,value",
    [
        ("operation_id", None),
        ("operation_id", ""),
        ("operation_id", " "),
        ("revision", None),
        ("revision", True),
        ("revision", -1),
        ("revision", "2"),
    ],
)
def test_missing_or_malformed_identity_never_verifies(field, value):
    op = _verified_operation()
    op[field] = value
    op["result"][field] = value
    assert not OperationOutcome(op).verified
    del op[field]
    del op["result"][field]
    assert not OperationOutcome(op).verified


def test_boolean_envelope_revision_does_not_match_integer_revision():
    op = _verified_operation(revision=1)
    assert OperationOutcome(op).verified
    op["result"]["revision"] = True
    assert not OperationOutcome(op).verified


@pytest.mark.parametrize("command", ["wait", "status", "cancel"])
def test_saved_submission_revision_rejects_a_coherently_wrong_receipt(
    project, monkeypatch, command
):
    root, service, cloud, session = project
    session.connect()
    submitted = session.submit("verify_target", {"file": "Main.lean"})
    journal = root / ".leanwarp/session.json"
    saved = journal.read_bytes()
    assert json.loads(saved)["operation_revision"] == submitted["revision"]
    service.operation["revision"] = 999
    service.operation["result"]["revision"] = 999
    monkeypatch.setattr(cloud, "cancel", lambda _operation: service.operation)
    restarted = ProjectSession(cloud, root)
    with pytest.raises(SessionError, match="different operation"):
        getattr(restarted, command)()
    assert journal.read_bytes() == saved


def test_operation_revision_survives_later_sync_and_legacy_journals_still_read(project):
    root, _, cloud, session = project
    session.connect()
    submitted = session.submit("check", {"file": "Main.lean"})
    (root / "Main.lean").write_text("theorem changed : True := by trivial\n")
    synced = session.sync()
    assert synced["revision"] > submitted["revision"]
    assert ProjectSession(cloud, root).wait()["revision"] == submitted["revision"]
    journal = root / ".leanwarp/session.json"
    previous = json.loads(journal.read_text())
    del previous["operation_revision"]
    journal.write_text(json.dumps(previous))
    assert ProjectSession(cloud, root).wait()["operation_id"] == submitted["operation_id"]


def test_submit_and_wait_returns_the_result_that_completes_within_the_wait(project):
    """Held until its operation ends, the submission answers with the result: nothing is
    read after it. The hold is the wait, up to a few seconds: it is sent under the
    project's lock, which another command may be waiting for."""
    _, service, _, session = project
    session.connect()
    service.pending_polls = 1
    before = len(service.requests)
    result = session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=30)
    assert result["state"] == "completed"
    assert OperationOutcome(result).result == REJECTED
    assert _sent(service, before) == [("POST", "run")]
    assert service.requests[-1].url.params["wait_seconds"] == "3.000"
    service.pending_polls = 1
    session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=2)
    assert service.requests[-1].url.params["wait_seconds"] == "2.000"


def test_submit_and_wait_returns_running_work_without_losing_the_submission(project, monkeypatch):
    """Still running when its hold ends, it is waited for once, for what is left. The
    wait starts at the send: time before it, as for the project's lock, takes none."""
    root, service, cloud, session = project
    session.connect()
    clock = [0.0]
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "leanwarp_cloud.client.time.sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    sent, run, wait, holds, waits = ProjectSession._sent, cloud.run, cloud.wait, [], []

    def late(*args: Any, **kwargs: Any) -> dict[str, Any]:
        clock[0] += 5  # Waiting for the lock, or reading sources, before the send.
        return sent(*args, **kwargs)

    def held(*args: Any, wait_seconds: float = 0, **kwargs: Any) -> dict[str, Any]:
        holds.append(wait_seconds)
        clock[0] += wait_seconds  # The service held it that long.
        return run(*args, wait_seconds=wait_seconds, **kwargs)

    def waiting(operation_id: str, *, timeout: float) -> dict[str, Any]:
        waits.append(timeout)
        return wait(operation_id, timeout=timeout)

    monkeypatch.setattr(ProjectSession, "_sent", late)
    monkeypatch.setattr(cloud, "run", held)
    monkeypatch.setattr(cloud, "wait", waiting)
    service.pending_polls = 1_000
    pending = session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=6)
    assert pending["state"] == "queued" and pending["result"] is None
    assert (holds, waits) == ([3], [3])
    submissions = [r for r in service.requests if r.url.path.endswith(("/operations", "/run"))]
    assert len(submissions) == 1
    service.pending_polls = 1
    completed = ProjectSession(cloud, root).wait(timeout=1)
    assert completed["operation_id"] == pending["operation_id"]
    assert completed["state"] == "completed"


def test_failed_poll_after_submission_reports_running_work_not_a_failed_submit(
    project, monkeypatch
):
    root, service, cloud, session = project
    session.connect()
    clock = [0.0]
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "leanwarp_cloud.client.time.sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    service.pending_polls = 1_000
    service.fail_operation_reads = 1
    pending = session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=5)
    assert pending["state"] == "queued"
    assert json.loads((root / ".leanwarp/session.json").read_text())["pending"] is None
    service.pending_polls = 1
    assert ProjectSession(cloud, root).wait(timeout=1)["state"] == "completed"


def test_inline_wait_does_not_contend_for_the_project_lock(project, monkeypatch):
    _, service, _, session = project
    monkeypatch.setattr("leanwarp_cloud.client.time.sleep", lambda _seconds: None)
    session.connect()
    service.pending_polls = 2
    result = session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=5)
    assert result["state"] == "completed"
    # The owner was read once, when connecting; one client's key never changes owner,
    # so neither the submission nor the wait reads it again.
    assert sum(r.url.path.endswith("/account") for r in service.requests) == 1


def test_a_pending_wait_uses_its_deadline_and_preserves_the_operation(project, monkeypatch):
    _, service, cloud, session = project
    session.connect()
    service.pending_polls = 100  # Never finishes within the wait.
    clock = [0.0]
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "leanwarp_cloud.client.time.sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    operation = session.submit("check", {"file": "Main.lean"})
    before = len(service.requests)
    with pytest.raises(OperationTimeout) as caught:
        cloud.wait(operation["operation_id"], timeout=3.5)
    reads = [r for r in service.requests[before:] if "/operations/" in r.url.path]
    # Reads at 0, 1, 2 and 3 seconds, then the final sleep ends at the deadline.
    assert len(reads) == 4
    assert all(request.method == "GET" for request in reads)
    assert reads[-1].extensions["timeout"]["read"] == pytest.approx(0.5 / 3)
    assert clock[0] == 3.5
    assert caught.value.operation_id == operation["operation_id"]
    assert caught.value.operation == service.operation
    assert service.operation["state"] == "queued"


@pytest.mark.parametrize("stall", ["read", "connect"])
def test_inline_wait_returns_within_its_budget_when_polling_stalls(tmp_path, monkeypatch, stall):
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.26.0\n")
    (tmp_path / "lake-manifest.json").write_text('{"version":"1.1.0","packages":[]}')
    (tmp_path / "Main.lean").write_text("theorem candidate : True := by trivial\n")
    service = Service()
    clock = [1000.0]
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "leanwarp_cloud.client.time.sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    polls: list[float] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/operations/" in request.url.path:
            # A stalled dependency: nothing arrives until this phase's timeout.
            polls.append(request.extensions["timeout"][stall])
            clock[0] += request.extensions["timeout"][stall]
            error = httpx.ReadTimeout if stall == "read" else httpx.ConnectTimeout
            raise error("stalled", request=request)
        return service.handle(request)

    # The production retry policy, not the fixture's zero-retry client.
    with LeanWarpCloud(
        "secret", base_url="https://api.example", transport=httpx.MockTransport(handle)
    ) as cloud:
        session = ProjectSession(cloud, tmp_path)
        session.connect()
        service.pending_polls = 1_000
        started = clock[0]
        pending = session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=20)
    assert clock[0] - started <= 20
    assert polls and all(timeout < 20 for timeout in polls)
    assert pending["state"] == "queued"
    assert (
        pending["operation_id"]
        == json.loads((tmp_path / ".leanwarp/session.json").read_text())["operation_id"]
    )


def test_zero_wait_submits_without_polling(project):
    _, service, _, session = project
    session.connect()
    service.pending_polls = 1_000
    reads_before = len(service.requests)
    pending = session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=0)
    assert pending["state"] == "queued"
    operation_reads = [
        r
        for r in service.requests[reads_before:]
        if r.method == "GET" and "/operations/" in r.url.path
    ]
    assert operation_reads == []
    assert not any("wait_seconds" in r.url.params for r in service.requests[reads_before:])
    before = len(service.requests)
    with pytest.raises(SessionError, match="timed out waiting"):
        session.submit_and_wait("check", CHECK, wait_seconds=0)
    assert _sent(service, before) == [("GET", pending["operation_id"])]


@pytest.mark.parametrize("failure", ["cut", "busy", "unreached", "lost"])
def test_a_held_submission_that_fails_is_resent_at_once_without_its_hold(project, failure):
    """With the same key, so as the same operation, paid once. A hold cut short is never
    asked for again by this client; a refused hold, or a connection never made, costs
    only this submission its hold. Neither the journal nor any resend names a hold."""
    _, service, _, session = project
    session.connect()
    session.sync()
    if failure == "cut":
        service.lose = "/run"
    elif failure == "busy":
        busy = {"error": {"code": "ingress_busy", "message": "busy"}}
        service.faults = [httpx.Response(503, json=busy)]
    elif failure == "unreached":
        service.faults = [httpx.ConnectTimeout("no connection")]
    else:
        service.faults = [httpx.ReadTimeout("lost"), httpx.ReadTimeout("lost")]

    def submitted() -> list[tuple[str, bool]]:
        posts = [r for r in service.requests[before:] if r.method == "POST"]
        assert len({r.headers["Idempotency-Key"] for r in posts}) == 1
        return [(r.url.path.rsplit("/", 1)[-1], "wait_seconds" in r.url.params) for r in posts]

    before = len(service.requests)
    with pytest.raises(LeanWarpTransportError) if failure == "lost" else contextlib.nullcontext():
        session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=5)
    assert submitted() == [("run", True), ("operations", False)]
    pending = json.loads(session.path.read_text())["pending"]
    assert (pending is None) is (failure != "lost")
    assert "wait_seconds" not in json.dumps(pending)
    before = len(service.requests)
    session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=5)
    # The saved request is resent and is what the same command asks for.
    held_again = failure in {"busy", "unreached"}
    assert submitted() == [("run", True) if held_again else ("operations", False)]


@pytest.mark.parametrize("wait_seconds", [-1, 40.5, True, float("nan")])
def test_invalid_inline_wait_is_rejected_before_any_submission(project, wait_seconds):
    root, service, _, session = project
    session.connect()
    with pytest.raises(ValueError, match="inline wait"):
        session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=wait_seconds)
    assert not any(
        r.method == "POST" and r.url.path.endswith(("/run", "/operations"))
        for r in service.requests
    )
    assert json.loads((root / ".leanwarp/session.json").read_text())["pending"] is None


def test_wrong_account_cannot_recover_a_pending_create(project):
    root, service, _, session = project
    service.lose = "/workspaces"
    with pytest.raises(LeanWarpTransportError):
        session.connect()
    before = (root / ".leanwarp/session.json").read_bytes()

    def other_account(request):
        assert request.url.path.endswith("/account")
        return httpx.Response(200, json={"owner_id": "owner-b"})

    with (
        LeanWarpCloud(
            "other-key",
            base_url="https://api.example",
            transport=httpx.MockTransport(other_account),
        ) as other,
        pytest.raises(SessionError, match="another account"),
    ):
        ProjectSession(other, root).recover()
    assert (root / ".leanwarp/session.json").read_bytes() == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("revision", None),
        ("files", None),
        ("environment", []),
        ("owner_id", None),
        # A list is no method: refused as damaged, never a TypeError.
        ("pending", {"method": [], "arguments": {}, "idempotency_key": "a" * 32, "hashes": None}),
    ],
)
def test_invalid_journal_fields_never_reach_network(project, field, value):
    root, service, _, session = project
    session.connect()
    path = root / ".leanwarp/session.json"
    state = json.loads(path.read_text())
    state[field] = value
    path.write_text(json.dumps(state))
    count = len(service.requests)
    with pytest.raises(SessionError, match="damaged"):
        session.recover()
    assert len(service.requests) == count
    assert json.loads(path.read_text()) == state


@pytest.mark.parametrize(
    "receipt",
    [
        {"workspace_id": "w", "revision": None},
        {"workspace_id": "w", "revision": 2**31},
        {"workspace_id": "x" * 257, "revision": 0},
    ],
)
def test_invalid_success_receipt_retains_recoverable_creation(project, monkeypatch, receipt):
    root, _, cloud, session = project
    original = cloud._request

    def malformed(method, route, **kwargs):
        return (
            receipt
            if method == "POST" and route == "workspaces"
            else original(method, route, **kwargs)
        )

    monkeypatch.setattr(cloud, "_request", malformed)
    with pytest.raises(SessionError, match="response was incomplete"):
        session.connect()
    state = json.loads((root / ".leanwarp" / "session.json").read_text())
    assert state["pending"] is not None
    assert "workspace_id" not in state
    monkeypatch.setattr(cloud, "_request", original)
    assert ProjectSession(cloud, root).recover()["workspace_id"] == "w"


def test_local_state_is_left_out_of_git(project, monkeypatch):
    root, _, _, session = project

    def git(*argv: str) -> str:
        return subprocess.run(  # noqa: S603
            ["git", "-C", str(root), *argv],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    git("init", "-q")
    # A write that fails leaves nothing behind, and the next command writes it whole.
    (root / ".leanwarp").mkdir()

    def refuse(*_args):
        raise OSError("no space left")

    with monkeypatch.context() as failing:
        failing.setattr(session_module.os, "link", refuse)
        session_module._ignore_in_git(root / ".leanwarp")
    assert list((root / ".leanwarp").iterdir()) == []
    # Where the filesystem has no hard links, it is created in place.
    for code in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS):
        unlinked = root / f"unlinked-{code}"
        unlinked.mkdir()

        def unsupported(*_args, code=code):
            raise OSError(code, "hard links are not supported")

        with monkeypatch.context() as exfat:
            exfat.setattr(session_module.os, "link", unsupported)
            session_module._ignore_in_git(unlinked)
        assert [path.name for path in unlinked.iterdir()] == [".gitignore"]
        assert (unlinked / ".gitignore").read_text().endswith("\n*\n")
    # A write interrupted there leaves nothing for later commands to keep.
    interrupted = root / "interrupted"
    interrupted.mkdir()

    def stop(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as exfat:
        exfat.setattr(session_module.os, "fdopen", stop)
        with pytest.raises(KeyboardInterrupt):
            session_module._create_whole(interrupted / ".gitignore")
    assert list(interrupted.iterdir()) == []
    session.connect()
    assert (root / ".leanwarp" / ".gitignore").read_text().endswith("\n*\n")
    # Its requests can hold whole source files: git never offers it for a commit.
    listed = git("status", "--porcelain", "--untracked-files=all")
    assert (root / ".leanwarp" / "session.json").exists()
    assert ".leanwarp" not in listed and "Main.lean" in listed
    # One of the user's own is kept as it is.
    (root / ".leanwarp" / ".gitignore").write_text("session.json\n")
    session.status()
    assert (root / ".leanwarp" / ".gitignore").read_text() == "session.json\n"


def test_disconnect_requires_confirmed_stop_and_allows_new_dependencies(project, monkeypatch):
    _, _, cloud, session = project
    session.connect(ephemeral=True)
    with pytest.raises(SessionError, match="run `leanwarp stop`"):
        session.disconnect()
    # Right after a stop, disconnect waits for it; past its wait, waiting is the
    # instruction, not another stop.
    # Each disconnect reads it first to see that it exists; the last connect reads its
    # capacity note.
    states = iter(["stopping", "stopping", "stopping", "stopping", "stopped", "stopped"])
    monkeypatch.setattr(session_module, "_STOPPING_POLL_SECONDS", 0)
    monkeypatch.setattr(
        cloud,
        "workspace",
        lambda *_, **__: {"workspace_id": "w", "state": next(states), "generation": 1},
    )
    monkeypatch.setattr(session_module, "_STOPPING_WAIT_SECONDS", 0)
    with pytest.raises(SessionError, match="still stopping; wait until") as stopping:
        session.disconnect()
    assert "run `leanwarp stop`" not in str(stopping.value)
    monkeypatch.setattr(session_module, "_STOPPING_WAIT_SECONDS", 60)
    monkeypatch.setattr(
        cloud,
        "stop",
        lambda _, generation, require_idle: {
            "workspace_id": "w",
            "state": "stopped",
            "generation": generation,
        },
    )
    assert session.ephemeral.exists()
    assert session.disconnect()["workspace_id"] == "w"
    assert not session.ephemeral.exists()
    assert session.connect()["workspace_id"] == "w"


@pytest.mark.parametrize("state", ["queued", "running", "cancel_requested"])
def test_disconnect_preserves_nonterminal_operation_on_stopped_workspace(
    project, monkeypatch, state
):
    _, service, cloud, session = project
    session.connect()
    session.submit("check", {"file": "Main.lean"})
    service.operation["state"] = state
    monkeypatch.setattr(
        cloud, "workspace", lambda _: {"workspace_id": "w", "state": "stopped", "generation": 1}
    )
    before = session.path.read_bytes()
    with pytest.raises(SessionError, match="still running"):
        session.disconnect()
    assert session.path.read_bytes() == before


def test_disconnect_retains_connection_when_server_has_other_device_work(project, monkeypatch):
    _, _, cloud, session = project
    session.connect()
    monkeypatch.setattr(
        cloud, "workspace", lambda _: {"workspace_id": "w", "state": "stopped", "generation": 1}
    )

    def busy(_, *, generation, require_idle):
        assert require_idle
        raise LeanWarpCloudError(409, "workspace_busy", "operation is active")

    monkeypatch.setattr(cloud, "stop", busy)
    before = session.path.read_bytes()
    with pytest.raises(LeanWarpCloudError, match="active"):
        session.disconnect()
    assert session.path.read_bytes() == before


@pytest.mark.parametrize(
    "kind,payload,error",
    [
        # A CLI command name is not an operation kind; nothing is journaled or sent.
        ("verify", {"file": "Main.lean"}, UsageError),
        ("check", {"file": "Main.lean", "oversized": "x" * (8 * 1024 * 1024)}, SessionError),
    ],
)
def test_invalid_submission_preserves_readable_journal_without_sending(
    project, kind, payload, error
):
    root, service, cloud, session = project
    session.connect()
    session.sync()
    journal = session.path.read_bytes()
    service.lose = "/operations"
    with pytest.raises(error):
        session.submit(kind, payload)
    assert session.path.read_bytes() == journal
    assert not any(request.url.path.endswith("/operations") for request in service.requests)
    recovered = ProjectSession(cloud, root)
    recovered.status()
    service.lose = ""
    assert recovered.submit("check", {"file": "Main.lean"})["state"] == "completed"


@pytest.mark.parametrize("field", ["resource_profile", "max_resource_profile"])
@pytest.mark.parametrize("value", ["", "x" * 257])
def test_invalid_connect_profile_does_not_poison_first_connection(project, field, value):
    root, service, cloud, session = project
    with pytest.raises(SessionError):
        session.connect(**{field: value})
    assert not session.path.exists()
    assert service.workspace_count == 0
    assert ProjectSession(cloud, root).connect()["workspace_id"] == "w"


def test_connect_names_a_lean_release_written_without_its_v(project, monkeypatch):
    root, _, cloud, session = project
    (root / "lean-toolchain").write_text("leanprover/lean4:4.37.0\n")

    def refused(*_: Any, **__: Any) -> Any:
        raise LeanWarpCloudError(422, "unsupported_toolchain", "LeanWarp doesn't serve it.")

    monkeypatch.setattr(cloud, "connect_environment", refused)
    with pytest.raises(LeanWarpCloudError) as error:
        session.connect()
    assert error.value.code == "unsupported_toolchain"
    assert error.value.message == (
        "LeanWarp doesn't serve it. Lean's releases are named with a `v`: write "
        "leanprover/lean4:v4.37.0 in lean-toolchain"
    )


def test_a_cap_below_the_workers_hold_is_refused_before_anything_is_built(project, monkeypatch):
    _, service, cloud, session = project
    catalog = {"default_resource_profile": "standard", "resources": [
        {"name": "standard", "hold_microusd": 222_672, "minute_microusd": 11_898}]}  # fmt: skip
    monkeypatch.setattr(cloud, "resources", lambda: catalog)
    with pytest.raises(UsageError) as refused:
        session.connect(max_spend_microusd=50_000)
    assert str(refused.value).startswith(
        "a spending limit of $0.05 is below the worker's hold of $0.222672"
    )
    # The cap it names leaves room for restarts: the hold and an hour of the worker.
    assert str(refused.value).endswith(
        "limit just above the hold also refuses restarts once the workspace has charged the "
        "difference. Pass a limit with room for work, such as $0.94 (the hold and an hour of "
        "the worker at its starting price), or none"
    )
    # Without a price, as much again as the hold.
    del catalog["resources"][0]["minute_microusd"]
    with pytest.raises(UsageError, match=r"such as \$0\.45 \(the hold and as much again\)"):
        session.connect(max_spend_microusd=50_000)
    assert not any(r.method == "POST" for r in service.requests)
    # A cap that fits one hold is allowed, and said to leave little room; with that hold
    # taken, too little is left.
    service.startup_hold = 222_672
    connected = session.connect(max_spend_microusd=222_672)
    assert service.max_spend_microusd == 222_672
    assert connected["spending_note"] == (
        "a spending limit of $0.222672 leaves little room beside the worker's hold of "
        "$0.222672: each worker start needs its hold free under the limit, so a limit just "
        "above the hold also refuses restarts once the workspace has charged the difference. "
        "A limit with room for work is such as $0.45 (the hold and as much again)"
    )
    assert connected["budget"].startswith("Shared limit: Unlimited")
    service.held, service.final_hold = 222_672, 89_069
    # As the dashboard may change it: what is left beyond the hold, never as minutes.
    service.max_spend_microusd = 300_000
    # Something is held for its worker: what a running one can still spend, not what a
    # start would need. A hold is no proof that it runs: a stopped one's lasts until its
    # charge settles.
    assert session.spending_note() == (
        "$0.222672 is held for this workspace's worker. Running, it can spend $0.210931 "
        "more before it stops, when less than $0.089069 is left; stopped, it keeps the hold "
        "until its charge settles. Starting it again needs $0.222672, and $0.077328 is "
        "available, set by the workspace's limit. A check stopped then keeps the files it "
        "finished. Only the account owner changes this workspace's limit, in the dashboard."
    )
    # What work can spend before the worker stops, when less than its final hold is
    # left: the running worker's hold is already out of what is available; a stopped
    # one's next start takes it.
    running = session.budget()
    assert running["usable_microusd"] == "210931"
    # Said beside what new work can commit, so the two figures add up.
    assert (
        "New work can commit at most $0.077328 now, set by the workspace's limit, besides the "
        "$0.222672 held for this workspace's worker." in running["summary"]
    )
    assert running["summary"].endswith(
        "so the worker holding it can spend at least $0.210931 before it stops."
    )
    service.held = 0
    budget = session.budget()
    assert (budget["available_microusd"], budget["usable_microusd"]) == ("300000", "210931")
    # None running: what a start needs.
    service.max_spend_microusd = 77_328
    assert session.spending_note() == (
        "only $0.077328 is available for new work, set by the workspace's limit. Starting "
        "this workspace's worker needs $0.222672; a worker already running holds up to that "
        "already, and stops when less than $0.089069 is left. A check stopped then keeps the "
        "files it finished. Only the account owner changes this workspace's limit, in the "
        "dashboard."
    )
    service.max_spend_microusd = 300_000
    assert budget["summary"].endswith(
        "A worker needs $0.222672 to start and keeps up to that much reserved while it runs "
        "(its next few minutes at its highest rate): it stops when less than $0.089069 is "
        "left, so a worker can spend at least $0.210931 before it stops."
    )
    # Less than the hold, with no worker running: none can start, and it says so.
    service.max_spend_microusd = 200_000
    refused = session.budget()
    assert refused["usable_microusd"] == "0"
    assert refused["summary"].endswith(
        "it stops when less than $0.089069 is left, so no new worker can start: that needs "
        "$0.022672 more than is available."
    )
    # Credit is a limit as well.
    service.max_spend_microusd, service.credit, service.held = None, 300_000, 222_672
    assert "set by prepaid credit" in str(session.spending_note())
    service.credit = 10**9
    for cap in (3 * 222_672, None):
        service.max_spend_microusd = cap
        assert session.spending_note() is None


def test_a_connect_says_when_its_workspace_holds_fewer_checks_at_once_than_usual(
    tmp_path: Path,
):
    import fcntl

    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.26.0\n")
    (tmp_path / "Main.lean").write_text("theorem candidate : True := by trivial\n")
    service, failing, held = Service(), [], []
    usage: dict[str, Any] = {}

    def note(request: httpx.Request) -> bool:
        return "capacity_note" in request.url.params or request.url.path.endswith(
            ("/budget", "/usage")
        )

    def handle(request: httpx.Request) -> httpx.Response:
        if not note(request):
            return service.handle(request)
        # Each note is read once the connect has let the project go.
        with (tmp_path / ".leanwarp/lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(request.url.path)
        if not failing:
            if request.url.path.endswith("/usage") and usage:
                service.requests.append(request)
                return httpx.Response(200, json=usage)
            return service.handle(request)
        service.requests.append(request)
        return httpx.Response(
            503, headers={"Retry-After": "11"}, json={"error": {"code": "unavailable"}}
        )

    with LeanWarpCloud(
        "secret", base_url="https://api.example", retries=3, transport=httpx.MockTransport(handle)
    ) as cloud:
        session = ProjectSession(cloud, tmp_path)
        assert session.connect().get("capacity_note") is None
        assert session.capacity_note() is None
        service.capacity_note = "fewer checks at once"
        assert session.connect()["capacity_note"] == "fewer checks at once"
        assert session.capacity_note() == "fewer checks at once"
        # Of an account near its workspaces' limit, as the CLI says it.
        assert "workspaces_note" not in session.connect()
        usage["account_workspaces"] = {"used": 98, "limit": 100}
        assert session.connect()["workspaces_note"] == (
            "this account can hold 2 more workspace(s); `leanwarp workspaces` lists them and "
            "`leanwarp delete --confirm ID` deletes one no longer needed"
        )
        # One attempt each, and no note when it fails.
        failing.append(True)
        before = len(service.requests)
        connected = session.connect()
        assert connected.get("capacity_note") is None
        assert not {"budget", "spending_note", "workspaces_note"} & connected.keys()
        reads = [r.url.path.rsplit("/", 1)[1] for r in service.requests[before:] if note(r)]
        assert sorted(reads) == ["budget", "usage", "w"]
    assert held == []


def test_a_money_stops_budget_read_is_one_attempt_and_says_when_its_limit_was_cleared(
    tmp_path: Path,
):
    from leanwarp_cloud.budget import money_stop

    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.26.0\n")
    service, failing = Service(), []

    def handle(request: httpx.Request) -> httpx.Response:
        if failing and request.url.path.endswith("/budget"):
            service.requests.append(request)
            return httpx.Response(503, json={"error": {"code": "unavailable"}})
        return service.handle(request)

    stop = money_stop("leanwarp_budget_exceeded", "account")
    assert stop is not None
    with LeanWarpCloud(
        "secret", base_url="https://api.example", retries=3, transport=httpx.MockTransport(handle)
    ) as cloud:
        session = ProjectSession(cloud, tmp_path)
        # A result waits on this read: one attempt, and the stop as it is when it fails.
        failing.append(True)
        assert session.priced(stop, "w") == stop
        assert len(service.requests) == 1
        # A shared limit cleared since the stop is said as Unlimited, not left out.
        failing.clear()
        now = session.priced(stop, "w")["now"]
    assert (now["available_microusd"], now["summary"]) == (
        None,
        "As of 2026-12-14T00:00:00Z, the shared limit is Unlimited.",
    )


def test_budget_reads_without_the_projects_lock_and_names_the_connected_workspace(
    project, monkeypatch
):
    _, service, _, session = project
    alone = session.budget()
    assert "workspace_id" not in service.requests[-1].url.params
    assert (alone["workspace"], alone["limited_by"]) == (None, "credit")
    assert alone["summary"].startswith(
        "Shared limit: Unlimited, until the account owner chooses a limit. Prepaid credit:"
    )
    session.connect()
    # As while a build holds the project's lock: the budget reads the journal alone.
    import fcntl

    monkeypatch.setattr(session_module, "_LOCK_WAIT_SECONDS", 0)
    with (session.directory / "lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert session.budget()["workspace"]["workspace_id"] == "w"
    assert service.requests[-1].url.params["workspace_id"] == "w"


def test_an_agent_edits_its_own_task_limit_and_never_the_owners(project):
    _, service, _, session = project
    session.connect()
    # No limit: an agent may set one, then change or clear it.
    assert session.set_budget(2_000_000)["workspace"]["editable_by"] == "agent"
    assert session.set_budget(3_000_000)["workspace"]["limit_microusd"] == 3_000_000
    # `--max-spend` protects a limit only the owner set; it never adopts an agent's.
    with pytest.raises(SessionError, match="set by an agent"):
        session.connect(max_spend_microusd=3_000_000)
    assert session.set_budget(None)["workspace"]["limit_microusd"] is None
    # An edit made on a stale read is refused, and the limit as it is now stands.
    original = service._budget

    def raced(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            service.max_spend_microusd, service.agent_managed = 5_000_000, True
        return original(request)

    service._budget = raced  # type: ignore[method-assign]
    with pytest.raises(LeanWarpCloudError) as stale:
        session.set_budget(1_000_000)
    assert stale.value.code == "limit_conflict" and service.max_spend_microusd == 5_000_000
    service._budget = original  # type: ignore[method-assign]
    # The owner's limit: a reconnect may name it, and no key changes it.
    service.max_spend_microusd, service.agent_managed = 4_000_000, False
    assert session.connect(max_spend_microusd=4_000_000)["max_spend_microusd"] == 4_000_000
    with pytest.raises(SessionError, match="different spending limit"):
        session.connect(max_spend_microusd=5_000_000)
    with pytest.raises(LeanWarpCloudError) as protected:
        session.set_budget(9_000_000)
    assert protected.value.code == "limit_protected" and service.max_spend_microusd == 4_000_000
    # The amount and who set it come from one answer: here the owner changes the limit
    # between the workspace's read and the budget's.
    original = service._budget

    def changed(request: httpx.Request) -> httpx.Response:
        service.max_spend_microusd = 5_000_000
        return original(request)

    service._budget = changed  # type: ignore[method-assign]
    with pytest.raises(SessionError, match="different spending limit"):
        session.connect(max_spend_microusd=4_000_000)


@pytest.mark.parametrize("cap", [0, 2_000_001, 10**12])
def test_capped_connection_recovers_exact_creation_intent(project, cap):
    root, service, cloud, session = project
    service.lose = "/workspaces"
    with pytest.raises(LeanWarpTransportError):
        session.connect(
            max_spend_microusd=cap, resource_profile="standard", max_resource_profile="standard"
        )
    journal = json.loads(session.path.read_text())
    assert journal["pending"]["arguments"]["max_spend_microusd"] == cap
    resumed = ProjectSession(cloud, root)
    resumed.recover()
    assert resumed.connect(max_spend_microusd=cap)["max_spend_microusd"] == cap
    assert resumed.connect()["max_spend_microusd"] == cap
    assert service.workspace_count == 1
    posts = [
        r for r in service.requests if r.method == "POST" and r.url.path.endswith("/workspaces")
    ]
    assert len(posts) == 2
    assert posts[0].content == posts[1].content
    assert posts[0].headers["Idempotency-Key"] == posts[1].headers["Idempotency-Key"]


@pytest.mark.parametrize("saved, requested", [(None, 0), (2_000_000, 0), (2_000_000, 3_000_000)])
def test_reconnect_rejects_conflicting_cap_without_mutation(project, saved, requested):
    _, service, _, session = project
    session.connect(max_spend_microusd=saved)
    journal = session.path.read_bytes()
    with pytest.raises(SessionError, match="different spending limit"):
        session.connect(max_spend_microusd=requested)
    assert session.path.read_bytes() == journal
    assert service.workspace_count == 1
    assert service.max_spend_microusd == saved


@pytest.mark.parametrize("cap", [-1, 10**12 + 1, True, 1.5, "2000000"])
def test_invalid_cap_starts_no_request_and_creates_no_journal(project, cap):
    _, service, _, session = project
    with pytest.raises(ValueError, match="max_spend_microusd"):
        session.connect(max_spend_microusd=cap)
    assert service.requests == []
    assert not session.directory.exists()


def test_recovery_keeps_server_default_selection_omitted(project):
    root, service, _, session = project
    service.lose = "workspaces"
    with pytest.raises(LeanWarpTransportError):
        session.connect()
    assert ProjectSession(session.cloud, root).recover()["workspace_id"] == "w"
    posts = [
        r for r in service.requests if r.method == "POST" and r.url.path.endswith("/workspaces")
    ]
    assert len(posts) == 2
    assert posts[0].content == posts[1].content
    assert posts[0].headers["Idempotency-Key"] == posts[1].headers["Idempotency-Key"]
    body = json.loads(posts[0].content)
    assert body["max_spend_microusd"] is None
    assert "resource_profile" not in body and "max_resource_profile" not in body


def test_connection_keeps_explicit_profile_selection(project):
    _, service, _, session = project
    session.connect(resource_profile="standard", max_resource_profile="large")
    body = json.loads(
        next(
            r.content
            for r in service.requests
            if r.method == "POST" and r.url.path.endswith("/workspaces")
        )
    )
    assert body["resource_profile"] == "standard"
    assert body["max_resource_profile"] == "large"


def test_connected_project_survives_root_rename_and_formatting(project):
    root, _, _, session = project
    before = session.connect()
    (root / "lake-manifest.json").write_text(
        '{ "name": "my_research", "packages": [], "version": "1.1.0" }\n'
    )
    after = session.connect()
    assert after["workspace_id"] == before["workspace_id"]
    session.sync()


class PruningService(Service):
    """A service that has removed finished history, as LeanWarp's window does."""

    def __init__(self) -> None:
        super().__init__()
        self.removed: set[str] = set()
        self.expired_keys: set[str] = set()

    def handle(self, request: httpx.Request) -> httpx.Response:
        operation = request.url.path.split("/operations/")[-1].removesuffix("/cancel")
        if "/operations/" in request.url.path and operation in self.removed:
            self.requests.append(request)
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "gone"}})
        if request.headers.get("Idempotency-Key") in self.expired_keys:
            self.requests.append(request)
            return httpx.Response(
                409, json={"error": {"code": "operation_expired", "message": "expired"}}
            )
        return super().handle(request)


@pytest.fixture
def pruned(tmp_path: Path):
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.26.0\n")
    (tmp_path / "lake-manifest.json").write_text('{"version":"1.1.0","packages":[]}')
    (tmp_path / "Main.lean").write_text("theorem candidate : True := by trivial\n")
    service = PruningService()
    with LeanWarpCloud(
        "secret",
        base_url="https://api.example",
        retries=0,
        transport=httpx.MockTransport(service.handle),
    ) as cloud:
        yield tmp_path, service, ProjectSession(cloud, tmp_path)


def test_a_removed_last_operation_does_not_strand_the_project(pruned):
    root, service, session = pruned
    session.connect()
    first = session.submit("check", {"file": "Main.lean"})
    service.removed.add(first["operation_id"])

    assert session.status()["operation_expired"] is True
    assert "operation" not in session.status()
    with pytest.raises(SessionError, match="no longer stores"):
        session.wait(timeout=1)
    with pytest.raises(SessionError, match="no longer stores"):
        session.cancel()
    # A new operation is submitted normally and becomes the project's last one.
    second = session.submit("check", {"file": "Main.lean"})
    assert second["operation_id"] != first["operation_id"]
    assert session.status()["operation"]["operation_id"] == second["operation_id"]
    # Disconnecting gets past the removed operation to its own workspace check.
    service.removed.add(second["operation_id"])
    with pytest.raises(SessionError, match="leanwarp stop"):
        session.disconnect()
    journal = json.loads((root / ".leanwarp/session.json").read_text())
    assert journal["operation_id"] == second["operation_id"]


def test_other_operation_read_failures_still_stop_submission(pruned):
    _, service, session = pruned
    session.connect()
    session.submit("check", {"file": "Main.lean"})
    service.fail_operation_reads = 1
    count = len(service.receipts)
    with pytest.raises(LeanWarpTransportError):
        session.submit("check", {"file": "Main.lean"})
    assert len(service.receipts) == count


def test_recovering_an_expired_submission_never_runs_it_again(pruned):
    root, service, session = pruned
    session.connect()
    session.sync()
    service.lose = "/operations"
    with pytest.raises(LeanWarpTransportError):
        session.submit("check", {"file": "Main.lean"})
    pending = json.loads((root / ".leanwarp/session.json").read_text())["pending"]
    service.expired_keys.add(pending["idempotency_key"])
    count = len(service.receipts)
    with pytest.raises(LeanWarpCloudError) as error:
        session.recover()
    assert error.value.code == "operation_expired"
    assert len(service.receipts) == count
    assert json.loads((root / ".leanwarp/session.json").read_text())["pending"] is None


class SharedWorkspace(Service):
    """A workspace another client also writes to, with real revision conflicts."""

    def __init__(self) -> None:
        super().__init__()
        self.denied_submissions = 0
        # Drop the next upload's connection before the service receives it.
        self.drop_upload = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "PUT" and path.endswith("/files") and self.drop_upload:
            self.drop_upload = False
            self.requests.append(request)
            raise httpx.ConnectError("connection reset", request=request)
        if request.method == "GET" and path.endswith("/files"):
            self.requests.append(request)
            return httpx.Response(
                200,
                json={
                    "workspace_id": "w",
                    "revision": self.revision,
                    "files": {
                        name: hashlib.sha256(text.encode()).hexdigest()
                        for name, text in self.sources.items()
                    },
                },
            )
        if (
            request.method == "PUT"
            and path.endswith("/files")
            and json.loads(request.content)["expected_revision"] != self.revision
        ):
            self.requests.append(request)
            return httpx.Response(409, json={"error": {"code": "revision_conflict"}})
        if path.endswith("/stop"):
            self.requests.append(request)
            return httpx.Response(200, json={"workspace_id": "w", "state": "stopped"})
        if path.endswith(("/operations", "/run")) and self.denied_submissions:
            self.denied_submissions -= 1
            self.requests.append(request)
            return httpx.Response(
                403, json={"error": {"code": "leanwarp_key_scope_denied", "message": "denied"}}
            )
        return super().handle(request)


@pytest.fixture
def shared(tmp_path: Path):
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.26.0\n")
    (tmp_path / "lake-manifest.json").write_text('{"version":"1.1.0","packages":[]}')
    (tmp_path / "Main.lean").write_text("theorem candidate : True := by trivial\n")
    service = SharedWorkspace()
    with LeanWarpCloud(
        "secret",
        base_url="https://api.example",
        retries=0,
        transport=httpx.MockTransport(service.handle),
    ) as cloud:
        yield tmp_path, service, ProjectSession(cloud, tmp_path)


def test_stop_does_not_wait_for_an_unresolved_submission(shared):
    root, service, session = shared
    session.connect()
    session.sync()
    # A key without execute permission is refused, and the SDK keeps the request
    # for recovery because it cannot know the refusal was final.
    service.denied_submissions = 1
    with pytest.raises(LeanWarpCloudError):
        session.submit("check", {"file": "Main.lean"})
    pending = json.loads((root / ".leanwarp/session.json").read_text())["pending"]
    assert pending is not None
    stopped = session.stop()
    assert stopped["recovery_required"] is True
    assert service.requests[-1].url.path.endswith("/w/stop")
    # The unresolved request stays recorded for recovery.
    assert json.loads((root / ".leanwarp/session.json").read_text())["pending"] == pending
    # The next command resends it; asking for the same work returns what that started.
    assert session.submit("check", {"file": "Main.lean"})["kind"] == "check"
    assert json.loads((root / ".leanwarp/session.json").read_text())["pending"] is None


def test_stop_with_an_unresolved_creation_has_nothing_to_stop(shared):
    _, service, session = shared
    service.lose = "/workspaces"
    with pytest.raises(LeanWarpTransportError):
        session.connect()
    before = len(service.requests)
    assert session.stop() == {"status": "no_worker", "recovery_required": True}
    assert len(service.requests) == before


def test_reconcile_adopts_another_clients_revision_explicitly(shared):
    root, service, session = shared
    session.connect()
    session.sync()
    # Another client changes the workspace.
    service.sources["Other.lean"] = "def other := 1"
    service.sources["Main.lean"] = "theorem candidate : True := trivial"
    service.revision += 1
    (root / "Helper.lean").write_text("def helper := 2")
    with pytest.raises(LeanWarpCloudError) as conflict:
        session.sync()
    assert conflict.value.code == "revision_conflict"
    # Recovery cannot help: the refused sync has no accepted effect to replay.
    assert session.recover()["recovery_required"] is False
    with pytest.raises(LeanWarpCloudError):
        session.sync()

    report = session.reconcile()
    assert report == {
        "workspace_id": "w",
        "revision": service.revision,
        "previous_revision": service.revision - 1,
        "upload": ["Helper.lean", "Main.lean"],
        "delete": [],
        "remote_only": ["Other.lean"],
    }
    synced = session.sync()
    assert synced["revision"] == service.revision
    assert set(service.sources) == {"Main.lean", "Helper.lean", "Other.lean"}
    assert "by trivial" in service.sources["Main.lean"]
    # A file this project tracked and then removed is still removed.
    (root / "Helper.lean").unlink()
    service.sources["Main.lean"] = "theorem candidate : True := True.intro"
    service.revision += 1
    assert session.reconcile()["delete"] == ["Helper.lean"]
    session.sync()
    assert set(service.sources) == {"Main.lean", "Other.lean"}


def test_failed_reconcile_preserves_revision_fence(shared):
    root, service, session = shared
    session.connect()
    session.sync()
    service.sources["Other.lean"] = "def other := 1"
    service.revision += 1
    (root / "Helper.lean").write_text("def helper := 2")
    before = session.path.read_bytes()
    invalid = root / "Invalid.lean"
    invalid.write_bytes(b"\xff")

    with pytest.raises(ProjectError, match="not UTF-8"):
        session.reconcile()
    assert session.path.read_bytes() == before
    invalid.unlink()
    # Fixing the local problem must not authorize overwriting another client's
    # changes without a successful reconciliation and its preview.
    with pytest.raises(LeanWarpCloudError) as conflict:
        session.sync()
    assert conflict.value.code == "revision_conflict"
    assert service.sources["Other.lean"] == "def other := 1"
    assert session.reconcile()["remote_only"] == ["Other.lean"]


class AccountWorkspaces(SharedWorkspace):
    """An account with a second workspace and stored operation history."""

    def __init__(self) -> None:
        super().__init__()
        self.history = [
            {"operation_id": f"op-{n}", "workspace_id": "w", "state": "completed"} for n in range(5)
        ]
        self.deleted: list[str] = []
        self.delete_error: tuple[int, str] | None = None
        self.usage_status: int | None = None
        self.usage_disconnect = False
        # What any request about a workspace answers, by its ID, except its deletion.
        self.unreadable: dict[str, tuple[int, str]] = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        named = path.partition("/workspaces/")[2].split("/")[0]
        if named in self.unreadable and request.method != "DELETE":
            self.requests.append(request)
            status, code = self.unreadable[named]
            return httpx.Response(status, json={"error": {"code": code}})
        if path.endswith("/usage") and self.usage_disconnect:
            self.requests.append(request)
            raise httpx.ReadTimeout("usage response lost", request=request)
        if path.endswith("/usage") and self.usage_status is not None:
            self.requests.append(request)
            return httpx.Response(self.usage_status, json={"error": {"code": "unavailable"}})
        if request.method == "DELETE":
            self.requests.append(request)
            workspace = path.rsplit("/", 1)[-1]
            error = self.delete_error or ((404, "not_found") if workspace in self.deleted else None)
            if error:
                status, code = error
                return httpx.Response(status, json={"error": {"code": code}})
            self.deleted.append(workspace)
            if self.lose == "/delete":
                self.lose = ""
                raise httpx.ReadTimeout("deletion response lost", request=request)
            return httpx.Response(204)
        if request.method == "GET" and path.endswith("/v1/leanwarp/workspaces"):
            self.requests.append(request)
            listed = [{"workspace_id": "w", "environment_id": "e"}, {"workspace_id": "x"}]
            return httpx.Response(200, json={"workspaces": listed})
        if request.method == "GET" and path.endswith("/operations"):
            self.requests.append(request)
            start = int(request.url.params.get("cursor", "0"))
            limit = int(request.url.params["limit"])
            page = self.history[start : start + 2][:limit]
            more = start + len(page) < len(self.history)
            return httpx.Response(
                200,
                json={
                    "operations": page,
                    "next_cursor": str(start + len(page)) if more else None,
                },
            )
        if request.method == "GET" and path.endswith("/workspaces/w"):
            self.requests.append(request)
            return httpx.Response(
                200,
                json={
                    "workspace_id": "w",
                    "environment_id": "e",
                    "revision": self.revision,
                    "max_spend_microusd": self.max_spend_microusd,
                },
            )
        return super().handle(request)


@pytest.fixture
def account(tmp_path: Path):
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.26.0\n")
    (tmp_path / "lake-manifest.json").write_text('{"version":"1.1.0","packages":[]}')
    (tmp_path / "Main.lean").write_text("theorem candidate : True := by trivial\n")
    service = AccountWorkspaces()
    # The workspace already holds this project's Main.lean, from another machine.
    service.sources = {
        "Main.lean": "theorem candidate : True := by trivial\n",
        "Old.lean": "def old := 0",
    }
    service.revision = 3
    with LeanWarpCloud(
        "secret",
        base_url="https://api.example",
        retries=0,
        transport=httpx.MockTransport(service.handle),
    ) as cloud:
        yield tmp_path, service, ProjectSession(cloud, tmp_path)


def test_connecting_to_an_existing_workspace_uploads_only_the_differences(account):
    root, service, session = account
    (root / "Helper.lean").write_text("def helper := 2")
    connected = session.connect(workspace_id="w")
    assert connected["connected_existing"] is True
    # It makes no workspace, so no workspace limit is asked about.
    submitted = next(r for r in service.requests if r.url.path.endswith("/environments"))
    assert "new_workspace" not in json.loads(submitted.content)
    assert connected["upload"] == ["Helper.lean"] and connected["delete"] == []
    assert connected["remote_only"] == ["Old.lean"]
    assert service.workspace_count == 0
    # Connecting again to the same workspace changes nothing.
    assert session.connect(workspace_id="w")["workspace_id"] == "w"
    synced = session.sync()
    assert synced["revision"] == 4
    upload = next(r for r in reversed(service.requests) if r.method == "PUT")
    assert upload.url.path.endswith("/workspaces/w/files")
    assert json.loads(upload.content) == {
        "expected_revision": 3,
        "files": {"Helper.lean": "def helper := 2"},
        "delete_paths": [],
    }
    with pytest.raises(SessionError, match="connected to workspace w"):
        session.connect(workspace_id="x")


def test_prune_deletes_only_the_list_that_was_confirmed(account):
    root, service, session = account
    session.connect(workspace_id="w")
    (root / "Local.lean").write_text("def local := 1")
    before = dict(service.sources)
    preview = session.prune()
    assert preview["status"] == "confirmation_required"
    assert preview["remote_only"] == ["Old.lean"]
    assert service.sources == before
    # Without a matching token, nothing is deleted.
    with pytest.raises(SessionError, match="changed since that list"):
        session.prune("wrong")
    assert service.sources == before
    pruned = session.prune(preview["confirm"])
    assert pruned["status"] == "pruned" and pruned["deleted"] == ["Old.lean"]
    assert "Old.lean" not in service.sources and "Local.lean" not in service.sources
    assert session.prune()["status"] == "nothing_to_prune"
    # The unsynced local file still uploads on the next sync.
    session.sync()
    assert "Local.lean" in service.sources


def test_a_prune_waits_for_a_reconcile_once_the_workspace_moved_ahead(account):
    _, service, session = account
    session.connect(workspace_id="w")
    token = session.prune()["confirm"]
    service.sources["Added.lean"] = "def added := 1"
    service.revision += 1
    # Neither the earlier token nor a new preview can delete at a stale revision.
    for confirm in (token, None):
        with pytest.raises(SessionError, match="run `leanwarp reconcile`, then `leanwarp prune`"):
            session.prune(confirm)
    assert "Old.lean" in service.sources
    session.reconcile()
    preview = session.prune()
    assert preview["revision"] == service.revision
    assert session.prune(preview["confirm"])["status"] == "pruned"


def test_prune_never_lists_a_tracked_file_removed_locally(project):
    root, _, _, session = project
    session.connect()
    session.sync()
    (root / "Main.lean").unlink()
    assert session.prune()["status"] == "nothing_to_prune"


def test_an_existing_workspace_must_be_in_the_projects_environment(account):
    root, service, session = account
    with pytest.raises(UsageError, match="keeps its own worker size"):
        session.connect(workspace_id="w", resource_profile="large")
    service.environment = {**service.environment, "environment_id": "other"}
    with pytest.raises(SessionError, match="another environment"):
        session.connect(workspace_id="w")
    assert not (root / ".leanwarp/session.json").exists()
    service.environment = {**service.environment, "environment_id": "e"}
    assert session.connect(workspace_id="w")["connected_existing"] is True


def test_failed_attach_does_not_save_an_unpreviewed_baseline(account):
    root, _, session = account
    invalid = root / "Invalid.lean"
    invalid.write_bytes(b"\xff")
    with pytest.raises(ProjectError, match="not UTF-8"):
        session.connect(workspace_id="w")
    assert not session.path.exists()
    invalid.unlink()
    assert session.connect(workspace_id="w")["remote_only"] == ["Old.lean"]


def test_workspaces_mark_this_project_and_history_reads_every_page(account, monkeypatch):
    _, service, session = account
    listed = session.workspaces()["workspaces"]
    assert [item["this_project"] for item in listed] == [False, False]
    with pytest.raises(SessionError, match="not connected"):
        list(session.history())
    session.connect(workspace_id="w")
    assert [item["this_project"] for item in session.workspaces()["workspaces"]] == [True, False]
    # Each names the Lake package its environment's base was built from, where it has
    # one, as the account's environments do.
    service.environment["base"] = {"name": "default", "sha256": "b", "project": "projects_gamma"}
    service.other_environments = [{"environment_id": "plain", "base": None}]
    listed = session.workspaces()["workspaces"]
    assert [item.get("project") for item in listed] == ["projects_gamma", None]
    assert "project" not in listed[1]
    # A workspace-only key cannot list environments: the workspaces come without it.
    # Any other failure to read them is the listing's.
    for status, code in ((403, "leanwarp_key_scope_denied"), (503, "unavailable")):

        def refused(status: int = status, code: str = code) -> dict[str, Any]:
            raise LeanWarpCloudError(status, code, "refused")

        monkeypatch.setattr(session.cloud, "environments", refused)
        if status == 403:
            assert "project" not in session.workspaces()["workspaces"][0]
        else:
            with pytest.raises(LeanWarpCloudError):
                session.workspaces()
    assert [item["operation_id"] for item in session.history()] == [f"op-{n}" for n in range(5)]
    first = session.history_page()
    assert first["next_cursor"] == "2" and len(first["operations"]) == 2
    service.history[3] = {**service.history[3], "workspace_id": "x"}
    with pytest.raises(SessionError, match="history was incomplete"):
        list(session.history())


def test_deleting_needs_the_workspace_named_and_disconnects_only_its_project(account):
    root, service, session = account
    service.lose = "/workspaces"
    with pytest.raises(LeanWarpTransportError):
        session.connect()
    # An unresolved create could be the workspace named, so it is resolved first.
    assert session.delete("w") == {"status": "deleted", "workspace_id": "w", "disconnected": True}
    assert service.deleted == ["w"]
    session.connect(workspace_id="w")
    assert session.delete("x") == {"status": "deleted", "workspace_id": "x", "disconnected": False}
    assert json.loads((root / ".leanwarp/session.json").read_text())["workspace_id"] == "w"
    # The fake already deleted w, so this deletion converges on its absence.
    assert session.delete("w") == {"status": "deleted", "workspace_id": "w", "disconnected": True}
    assert service.deleted == ["w", "x"]
    journal = json.loads((root / ".leanwarp/session.json").read_text())
    assert "workspace_id" not in journal and journal["files"] == {}
    assert journal["pending"] is None


@pytest.mark.parametrize("deleted_by", ["lost_response", "dashboard"])
def test_explicit_delete_recovers_an_already_deleted_connection(account, deleted_by):
    root, service, session = account
    session.connect(workspace_id="w")
    # A dashboard deletion may race a local request with an uncertain outcome.
    service.denied_submissions = 1
    with pytest.raises(LeanWarpCloudError):
        session.submit("check", {"file": "Main.lean"})
    before = session.path.read_bytes()
    assert json.loads(before)["pending"] is not None
    if deleted_by == "lost_response":
        service.lose = "/delete"
        with pytest.raises(LeanWarpTransportError):
            session.delete("w")
        assert session.path.read_bytes() == before
    else:
        service.deleted.append("w")

    resumed = ProjectSession(session.cloud, root)
    assert resumed.delete("w") == {"status": "deleted", "workspace_id": "w", "disconnected": True}
    journal = json.loads(session.path.read_text())
    assert "workspace_id" not in journal and journal["pending"] is None
    assert journal["files"] == {} and journal["owner_id"] == "owner-a"
    assert resumed.connect()["workspace_id"] == "w"
    assert service.workspace_count == 1


@pytest.mark.parametrize(
    ("workspace", "error"),
    [
        ("x", (404, "not_found")),
        ("w", (404, "unavailable")),
        ("w", (403, "leanwarp_key_scope_denied")),
        ("w", (503, "unavailable")),
    ],
)
def test_delete_keeps_connection_on_unconfirmed_absence(account, workspace, error):
    _, service, session = account
    session.connect(workspace_id="w")
    before = session.path.read_bytes()
    service.delete_error = error
    with pytest.raises(LeanWarpCloudError) as rejected:
        session.delete(workspace)
    assert (rejected.value.status, rejected.value.code) == error
    assert session.path.read_bytes() == before


def test_a_connection_to_a_deleted_workspace_is_named_and_disconnect_forgets_it(account):
    """Deleted elsewhere, as from the dashboard: status and stop say so and name
    disconnect, doctor does not call it connected, and disconnect forgets it, asking
    LeanWarp for nothing but reads, so that connect works again."""
    _, service, session = account
    session.connect(workspace_id="w")
    service.unreadable["w"] = (404, "not_found")
    submit = functools.partial(session.submit, "check", {"file": "Main.lean"})
    for command in (session.status, session.stop, submit, session.connect):
        with pytest.raises(SessionError, match=r"no longer exists.*`leanwarp disconnect`") as gone:
            command()
        assert gone.value.code == "workspace_gone"
    report = session.doctor()
    assert (report["connected"], report["workspace_gone"], report["compatible"]) == (
        False,
        True,
        False,
    )
    assert "`leanwarp disconnect`" in report["message"]
    sent = len(service.requests)
    assert session.disconnect() == {
        "status": "disconnected",
        "workspace_id": "w",
        "workspace_gone": True,
    }
    assert {request.method for request in service.requests[sent:]} == {"GET"}
    assert "workspace_id" not in json.loads(session.path.read_text())
    # A new workspace, which the fake names w too.
    del service.unreadable["w"]
    assert session.connect()["workspace_id"] == "w"


@pytest.mark.parametrize("saved", ["submission", "creation"])
def test_disconnect_forgets_a_deleted_workspace_with_a_saved_request(account, saved):
    """Nothing is resent to it, even a request the project no longer allows to run;
    and one whose creation it resends to learn its ID is forgotten too."""
    root, service, session = account
    if saved == "creation":
        service.lose = "/workspaces"
        with pytest.raises(LeanWarpTransportError):
            session.connect()
    else:
        session.connect(workspace_id="w")
        service.denied_submissions = 1
        with pytest.raises(LeanWarpCloudError):
            session.submit("check", {"file": "Main.lean"})
        (root / "lean-toolchain").write_text("leanprover/lean4:v4.27.0\n")
    service.unreadable["w"] = (404, "not_found")
    assert session.disconnect()["workspace_gone"] is True
    journal = json.loads(session.path.read_text())
    assert "workspace_id" not in journal and journal["pending"] is None


@pytest.mark.parametrize("error", [(404, "unavailable"), (503, "unavailable")])
def test_a_connection_stays_while_its_absence_is_unconfirmed(account, error):
    _, service, session = account
    session.connect(workspace_id="w")
    service.unreadable["w"] = error
    before = session.path.read_bytes()
    for command in (session.status, session.stop, session.disconnect, session.doctor):
        with pytest.raises(LeanWarpCloudError) as unread:
            command()
        assert (unread.value.status, unread.value.code) == error
    assert session.path.read_bytes() == before


def test_deleted_connection_still_requires_its_original_account(account):
    root, service, session = account
    session.connect(workspace_id="w")
    service.deleted.append("w")
    before = session.path.read_bytes()

    def other_account(request):
        if request.url.path.endswith("/account"):
            return httpx.Response(200, json={"owner_id": "owner-b"})
        return service.handle(request)

    with (
        LeanWarpCloud(
            "other-secret",
            base_url="https://api.example",
            retries=0,
            transport=httpx.MockTransport(other_account),
        ) as cloud,
        pytest.raises(SessionError, match="another account"),
    ):
        ProjectSession(cloud, root).delete("w")
    assert session.path.read_bytes() == before
    assert not any(request.method == "DELETE" for request in service.requests)


@pytest.mark.parametrize("status", [404, 503])
def test_status_and_recovery_do_not_depend_on_history_usage(account, status):
    _, service, session = account
    service.usage_status = status
    session.connect(workspace_id="w")
    report = session.status()
    assert report["workspace"]["workspace_id"] == "w" and "history_usage" not in report
    assert session.recover()["recovery_required"] is False


def test_status_and_recovery_survive_usage_transport_failure(account):
    _, service, session = account
    session.connect(workspace_id="w")
    service.usage_disconnect = True
    assert "history_usage" not in session.status()
    assert session.recover()["recovery_required"] is False


def _suggested(source: str, replacement: str = "omega") -> Any:
    start = source.encode().index(b"sorry")
    end = start + len("sorry")
    edited = (source.encode()[:start] + replacement.encode() + source.encode()[end:]).decode()

    def result(body: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "closed",
            "file": body["payload"]["file"],
            "tactic": replacement,
            "verification": "strict",
            "patch": {
                "start_utf8_offset": start,
                "end_utf8_offset": end,
                "replacement": replacement,
            },
            "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
            "patched_source_sha256": hashlib.sha256(edited.encode()).hexdigest(),
        }

    return result, edited


SORRY = "theorem t (a b : Nat) : a + b = b + a := by\n  sorry\n"


def _suggestion_for_apply(project: Any, **changes: Any) -> tuple[Path, Any, ProjectSession, str]:
    """Main.lean holds SORRY, and the session's last result is a suggestion to fill it,
    with these fields changed. Takes either fixture's tuple."""
    root, service, *_, session = project
    (root / "Main.lean").write_text(SORRY)
    result, edited = _suggested(SORRY)
    service.result_for = lambda body: {**result(body), **changes}
    session.connect()
    session.submit_and_wait(
        "suggest", {"file": "Main.lean", "line": 2, "column": 3}, wait_seconds=0
    )
    return root, service, session, edited


def test_apply_writes_a_suggestion_and_uploads_it_as_the_next_revision(project):
    root, service, _, session = project
    (root / "Main.lean").write_text(SORRY)
    service.result_for, edited = _suggested(SORRY)
    session.connect()
    suggested = session.submit_and_wait(
        "suggest", {"file": "Main.lean", "line": 2, "column": 3}, wait_seconds=0
    )
    assert OperationOutcome(suggested).successful
    revision = service.revision
    applied = session.apply()
    assert applied["status"] == "applied" and applied["file"] == "Main.lean"
    assert (root / "Main.lean").read_text() == edited
    assert service.sources["Main.lean"] == edited
    assert applied["revision"] == service.revision == revision + 1


def test_apply_refuses_a_file_edited_after_the_suggestion(project):
    root, _, session, _ = _suggestion_for_apply(project)
    (root / "Main.lean").write_text(SORRY + "-- edited\n")
    with pytest.raises(SessionError, match="changed locally"):
        session.apply()
    assert (root / "Main.lean").read_text() == SORRY + "-- edited\n"
    # Nor is it written into another checkout, the same file in it, put at the path
    # once the environment was checked.
    (root / "Main.lean").write_text(SORRY)
    gone, environment = root.with_name("gone"), session._environment

    def swapping(*args: Any, **kwargs: Any) -> Any:
        result = environment(*args, **kwargs)
        root.rename(gone)
        shutil.copytree(gone, root)
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session, "_environment", swapping)
        with pytest.raises(ProjectError, match="appeared, moved or went away"):
            session.apply()
    assert (root / "Main.lean").read_text() == (gone / "Main.lean").read_text() == SORRY
    shutil.rmtree(root)
    gone.rename(root)


def test_apply_refuses_a_result_computed_before_a_later_upload(project):
    root, _, session, _ = _suggestion_for_apply(project)
    (root / "Other.lean").write_text("theorem other : True := trivial\n")
    session.sync()
    with pytest.raises(SessionError, match="uploaded after"):
        session.apply()
    assert (root / "Main.lean").read_text() == SORRY


def test_apply_refuses_results_whose_hashes_do_not_bind_this_file(project):
    root, _, session, _ = _suggestion_for_apply(project, patched_source_sha256="0" * 64)
    with pytest.raises(SessionError, match="checksum"):
        session.apply()
    assert (root / "Main.lean").read_text() == SORRY


@pytest.mark.parametrize("kind", ["check", "holes", "check_files", "inspect"])
def test_apply_only_writes_editing_results(project, kind):
    root, service, _, session = project
    session.connect()
    payload = {"files": ["Main.lean"]} if kind == "check_files" else {"file": "Main.lean"}
    if kind == "inspect":
        payload.update(line=1, column=1)
    session.submit_and_wait(kind, payload, wait_seconds=0)
    before = (root / "Main.lean").read_bytes(), (service.revision, len(service.requests))
    with pytest.raises(SessionError, match=rf"latest operation is {kind} .*Rerun") as error:
        session.apply()
    assert service.operation["operation_id"] in str(error.value)
    assert (root / "Main.lean").read_bytes() == before[0]
    assert service.revision == before[1][0]
    assert not any(r.method in {"PUT", "POST"} for r in service.requests[before[1][1] :])


@pytest.mark.parametrize(
    ("kind", "status"),
    [
        ("sorry2lemma", "extracted"),
        ("have2lemma", "partial"),
        ("simplify_proofs", "simplified"),
        ("repair_proofs", "repaired"),
    ],
)
def test_apply_writes_a_file_rewrite(project, kind, status):
    root, service, _, session = project
    (root / "Main.lean").write_text(SORRY)
    transformed = "theorem obligation (a b : Nat) : a + b = b + a := by\n  sorry\n" + SORRY
    service.result_for = lambda body: {
        "status": status,
        "file": body["payload"]["file"],
        "source_changed": True,
        "targets": [],
        "source_sha256": hashlib.sha256(SORRY.encode()).hexdigest(),
        "transformed_source": transformed,
        "transformed_source_sha256": hashlib.sha256(transformed.encode()).hexdigest(),
    }
    session.connect()
    session.submit_and_wait(kind, {"file": "Main.lean"}, wait_seconds=0)
    assert session.apply()["status"] == "applied"
    assert (root / "Main.lean").read_text() == transformed


def test_apply_refuses_a_result_the_client_does_not_count_as_successful(project):
    # Closed, with hashes that bind, but no recheck verdict this client knows.
    root, _, session, _ = _suggestion_for_apply(project, verification="unchecked")
    with pytest.raises(SessionError, match="not a verified edit"):
        session.apply()
    assert (root / "Main.lean").read_text() == SORRY


def test_apply_after_a_refused_upload_uploads_the_edit_it_already_wrote(project):
    root, service, session, edited = _suggestion_for_apply(project)
    revision = service.revision
    service.reject = True  # The service refuses the upload once.
    with pytest.raises(LeanWarpCloudError):
        session.apply()
    assert (root / "Main.lean").read_text() == edited
    applied = session.apply()
    assert applied["status"] == "applied" and service.sources["Main.lean"] == edited
    assert applied["revision"] == service.revision == revision + 1


def test_apply_after_a_lost_upload_response_reports_the_edit_applied(project):
    root, service, session, edited = _suggestion_for_apply(project)
    revision = service.revision
    service.lose = "/files"  # The upload lands; its response does not.
    with pytest.raises(LeanWarpTransportError):
        session.apply()
    (root / "Helper.lean").write_text("def helper := 2")
    applied = session.apply()
    assert applied["status"] == "applied" and applied["file"] == "Main.lean"
    assert (root / "Main.lean").read_text() == service.sources["Main.lean"] == edited
    # Other changed files are still uploaded, as by sync.
    assert service.sources["Helper.lean"] == "def helper := 2"
    assert applied["revision"] == service.revision == revision + 2


def test_apply_after_another_client_changed_the_workspace_keeps_the_edit_for_reconcile(
    shared,
):
    root, service, session, edited = _suggestion_for_apply(shared)
    service.sources["Other.lean"] = "def other := 1"
    service.revision += 1
    for _ in range(2):  # Applying again meets the same conflict.
        with pytest.raises(LeanWarpCloudError, match="now holds the edit") as conflict:
            session.apply()
        assert conflict.value.code == "revision_conflict" and conflict.value.status == 409
        assert (root / "Main.lean").read_text() == edited
    session.reconcile()
    session.sync()
    assert service.sources["Main.lean"] == edited and "Other.lean" in service.sources
    assert session.apply()["revision"] == service.revision


def test_apply_after_a_dropped_upload_and_another_clients_change_keeps_the_edit(shared):
    root, service, session, edited = _suggestion_for_apply(shared)
    service.drop_upload = True
    with pytest.raises(LeanWarpTransportError):
        session.apply()
    assert (root / "Main.lean").read_text() == edited
    # Another client advances the workspace before the upload is resent.
    service.sources["Other.lean"] = "def other := 1"
    service.revision += 1
    for _ in range(2):  # The resent upload, then applying again, meet the conflict.
        with pytest.raises(LeanWarpCloudError, match="nothing was uploaded") as conflict:
            session.apply()
        assert conflict.value.code == "revision_conflict" and conflict.value.status == 409
        assert "reconcile and sync" in str(conflict.value)
        assert (root / "Main.lean").read_text() == edited
    session.reconcile()
    session.sync()
    assert service.sources["Main.lean"] == edited and "Other.lean" in service.sources


def test_apply_writes_nothing_when_the_environment_changed(project):
    root, _, session, _ = _suggestion_for_apply(project)
    (root / "lean-toolchain").write_text("leanprover/lean4:v4.27.0\n")
    with pytest.raises(SessionError, match="toolchain"):
        session.apply()
    assert (root / "Main.lean").read_text() == SORRY


def test_apply_never_overwrites_an_editor_save_made_while_it_runs(project, monkeypatch):
    root, _, session, _ = _suggestion_for_apply(project)
    real = tempfile.mkstemp

    def saved_meanwhile(*args: Any, **kwargs: Any) -> Any:
        (root / "Main.lean").write_text(SORRY + "-- saved by the editor\n")
        return real(*args, **kwargs)

    monkeypatch.setattr(session_module.tempfile, "mkstemp", saved_meanwhile)
    with pytest.raises(SessionError, match="changed while"):
        session.apply()
    assert (root / "Main.lean").read_text() == SORRY + "-- saved by the editor\n"
    assert not [path for path in root.iterdir() if path.name.startswith(".Main.lean.")]


def test_apply_refuses_read_only_and_hard_linked_files(project):
    root, _, session, _ = _suggestion_for_apply(project)
    target = root / "Main.lean"
    target.chmod(0o444)
    try:
        with pytest.raises(SessionError, match="read-only"):
            session.apply()
    finally:
        target.chmod(0o644)
    (root.parent / "linked.lean").unlink(missing_ok=True)
    os.link(target, root.parent / "linked.lean")
    with pytest.raises(SessionError, match="hard links"):
        session.apply()
    assert target.read_text() == SORRY


def test_a_journal_from_a_newer_client_stays_recoverable(project):
    _, service, _, session = project
    session.connect()
    session.sync()
    state = json.loads(session.path.read_text())
    # A newer client journaled a kind this one does not know, then lost the reply.
    state["pending"] = {
        "method": "submit",
        "arguments": {
            "workspace_id": "w",
            "kind": "future_tool",
            "expected_revision": service.revision,
            "payload": {"file": "Main.lean"},
        },
        "idempotency_key": "a" * 32,
        "hashes": None,
    }
    session.path.write_text(json.dumps(state))
    assert session.status()["recovery_required"] is True
    recovered = session.recover()
    assert recovered["kind"] == "future_tool"


def test_apply_edits_only_the_file_this_project_asked_about(project):
    # Written before the helper connects, so it is uploaded with Main.lean.
    (project[0] / "Other.lean").write_text(SORRY)
    # The server's result names another uploaded file with self-consistent hashes.
    root, _, session, _ = _suggestion_for_apply(project, file="Other.lean")
    with pytest.raises(SessionError, match="did not ask"):
        session.apply()
    assert (root / "Other.lean").read_text() == SORRY


@pytest.mark.parametrize("record", [None, "[]", "not json", '{"operation_id": "other"}'])
def test_apply_refuses_a_result_whose_submission_was_not_recorded(project, record):
    root, _, session, _ = _suggestion_for_apply(project)
    # None: submitted by a client that predates the record. Otherwise unusable.
    if record is None:
        session.submitted.unlink()
    else:
        session.submitted.write_text(record)
    with pytest.raises(SessionError, match="did not ask"):
        session.apply()
    assert (root / "Main.lean").read_text() == SORRY


@pytest.mark.parametrize("interrupted_write", ["binding", "journal"])
def test_submission_binding_recovers_without_submitting_paid_work_again(
    project, monkeypatch, interrupted_write
):
    root, service, cloud, session = project
    (root / "Main.lean").write_text(SORRY)
    service.result_for, edited = _suggested(SORRY)
    session.connect()
    session.sync()
    write = session._write

    def interrupt(path, raw):
        if interrupted_write == "binding" and path == session.submitted:
            raise OSError("interrupted binding write")
        if path == session.path and json.loads(raw)["pending"] is None:
            raise OSError("interrupted journal commit")
        write(path, raw)

    with monkeypatch.context() as patch:
        patch.setattr(session, "_write", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            session.submit("suggest", {"file": "Main.lean", "line": 2, "column": 3})
    pending = json.loads(session.path.read_text())["pending"]
    assert pending["method"] == "submit"
    accepted = service.operation["operation_id"]
    receipt_count = len(service.receipts)

    # A fresh process must finish the binding using the original accepted request.
    resumed = ProjectSession(cloud, root)
    assert resumed.recover()["operation_id"] == accepted
    assert len(service.receipts) == receipt_count
    submissions = [
        request
        for request in service.requests
        if request.method == "POST" and request.url.path.endswith("/operations")
    ]
    assert len(submissions) == 2
    assert submissions[0].content == submissions[1].content
    assert {request.headers["Idempotency-Key"] for request in submissions} == {
        pending["idempotency_key"]
    }
    assert json.loads(session.path.read_text())["pending"] is None
    assert resumed.apply()["status"] == "applied"
    assert (root / "Main.lean").read_text() == edited


def test_apply_preserves_editor_save_after_the_last_source_comparison(project, monkeypatch):
    root, service, session, _ = _suggestion_for_apply(project)
    source = root / "Main.lean"
    saved = SORRY + "-- editor saved after comparison\n"
    real_read = Path.read_bytes
    reads = 0

    def save_after_read(path: Path) -> bytes:
        nonlocal reads
        value = real_read(path)
        if path == source:
            reads += 1
            # Inject the save after _replace_file obtains its comparison bytes.
            if reads == 1:
                source.write_text(saved)
        return value

    monkeypatch.setattr(Path, "read_bytes", save_after_read)
    revision = service.revision
    with pytest.raises(SessionError, match="changed while"):
        session.apply()
    assert source.read_text() == saved
    backup = next((root / ".leanwarp/apply-backups").glob("*/original"))
    assert backup.read_text() == saved
    assert service.revision == revision and service.sources["Main.lean"] == SORRY
    for command in (session.apply, session.sync):
        with pytest.raises(SessionError, match="needs recovery"):
            command()
    assert session.recover()["recovery_required"] is True
    assert session.status()["apply_recovery"].endswith("apply-recovery.txt")
    # Explicit recovery leaves the editor's source as a new, unlinked inode.
    source.unlink()
    source.write_text(saved)
    (root / ".leanwarp/apply-recovery.txt").unlink()
    session.sync()
    assert service.sources["Main.lean"] == saved


def test_apply_does_not_overwrite_editor_atomic_save_during_publication(project, monkeypatch):
    root, service, session, _ = _suggestion_for_apply(project)
    source = root / "Main.lean"
    saved = SORRY + "-- atomic editor save\n"
    real_link = os.link

    def save_before_publication(src, dst, *args, **kwargs):
        if Path(dst) == source and Path(src).name.startswith("proposed-"):
            source.write_text(saved)
        return real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(session_module.os, "link", save_before_publication)
    with pytest.raises(SessionError, match="changed while"):
        session.apply()
    assert source.read_text() == saved
    assert service.sources["Main.lean"] == SORRY
    assert next((root / ".leanwarp/apply-backups").glob("*/original")).read_text() == SORRY


def test_apply_preserves_late_writes_through_an_editors_open_descriptor(project):
    root, service, session, edited = _suggestion_for_apply(project)
    source = root / "Main.lean"
    with source.open("r+") as editor:
        result = session.apply()
        editor.seek(0)
        editor.write(SORRY + "-- saved through old descriptor\n")
        editor.truncate()
        editor.flush()
    backups = Path(result["backup_directory"])
    assert (
        next(backups.glob("*/original")).read_text().endswith("-- saved through old descriptor\n")
    )
    assert str(source) in next(backups.glob("*/RECOVERY.txt")).read_text()
    assert source.read_text() == service.sources["Main.lean"] == edited
    assert not (root / ".leanwarp/apply-recovery.txt").exists()


def test_interrupted_apply_requires_explicit_recovery_before_hash_retry(project, monkeypatch):
    root, service, session, edited = _suggestion_for_apply(project)
    source = root / "Main.lean"
    real_link = os.link

    def interrupted_after_publication(src, dst, *args, **kwargs):
        result = real_link(src, dst, *args, **kwargs)
        if Path(dst) == source and Path(src).name.startswith("proposed-"):
            raise OSError("interrupted after publication")
        return result

    monkeypatch.setattr(session_module.os, "link", interrupted_after_publication)
    with pytest.raises(OSError, match="interrupted"):
        session.apply()
    assert source.read_text() == edited
    assert service.sources["Main.lean"] == SORRY
    with pytest.raises(SessionError, match="needs recovery"):
        session.apply()
    assert next((root / ".leanwarp/apply-backups").glob("*/original")).read_text() == SORRY


def test_apply_cross_device_failure_leaves_source_and_retry_intact(project, monkeypatch):
    import errno

    root, service, session, _ = _suggestion_for_apply(project)
    source = root / "Main.lean"
    real_rename = os.rename

    def cross_device(src, dst):
        if Path(src) == source:
            raise OSError(errno.EXDEV, "cross-device link")
        return real_rename(src, dst)

    monkeypatch.setattr(session_module.os, "rename", cross_device)
    with pytest.raises(OSError, match="cross-device"):
        session.apply()
    assert source.read_text() == SORRY and service.sources["Main.lean"] == SORRY
    assert not (root / ".leanwarp/apply-recovery.txt").exists()
    monkeypatch.setattr(session_module.os, "rename", real_rename)
    assert session.apply()["status"] == "applied"


def test_apply_preserves_permissions_and_handles_nested_sources(project):
    root, service, _, session = project
    source = root / "Nested/Example.lean"
    source.parent.mkdir()
    source.write_text(SORRY)
    source.chmod(0o640)
    service.result_for, edited = _suggested(SORRY)
    session.connect()
    session.submit_and_wait(
        "suggest", {"file": "Nested/Example.lean", "line": 2, "column": 3}, wait_seconds=0
    )
    result = session.apply()
    assert source.read_text() == edited
    assert source.stat().st_mode & 0o777 == 0o640 and source.stat().st_nlink == 1
    assert next(Path(result["backup_directory"]).glob("*/original")).read_text() == SORRY


def test_apply_preserves_atomic_editor_save_between_comparison_and_rename(project, monkeypatch):
    root, service, session, _ = _suggestion_for_apply(project)
    source = root / "Main.lean"
    saved = SORRY + "-- atomically saved before rename\n"
    real_rename = os.rename

    def save_before_displacement(src, dst):
        if Path(src) == source:
            editor_file = root / "editor-save"
            editor_file.write_text(saved)
            os.replace(editor_file, source)
        return real_rename(src, dst)

    monkeypatch.setattr(session_module.os, "rename", save_before_displacement)
    with pytest.raises(SessionError, match="changed while"):
        session.apply()
    assert source.read_text() == saved
    assert service.sources["Main.lean"] == SORRY
    assert next((root / ".leanwarp/apply-backups").glob("*/original")).read_text() == saved


def test_apply_detects_old_descriptor_save_while_publishing(project, monkeypatch):
    root, service, session, edited = _suggestion_for_apply(project)
    source = root / "Main.lean"
    real_link = os.link
    saved = SORRY + "-- editor saved during publish\n"
    with source.open("r+") as editor:

        def save_after_link(src, dst, *args, **kwargs):
            result = real_link(src, dst, *args, **kwargs)
            if Path(dst) == source and Path(src).name.startswith("proposed-"):
                editor.seek(0)
                editor.write(saved)
                editor.truncate()
                editor.flush()
            return result

        monkeypatch.setattr(session_module.os, "link", save_after_link)
        with pytest.raises(SessionError, match="changed while"):
            session.apply()
    assert source.read_text() == edited
    assert next((root / ".leanwarp/apply-backups").glob("*/original")).read_text() == saved
    assert service.sources["Main.lean"] == SORRY
    with pytest.raises(SessionError, match="needs recovery"):
        session.sync()


def test_apply_never_follows_a_symlink_installed_after_comparison(project, monkeypatch):
    root, service, session, _ = _suggestion_for_apply(project)
    source = root / "Main.lean"
    target = root / "editor-target"
    target.write_text("do not change this\n")
    real_rename = os.rename

    def replace_with_symlink(src, dst):
        if Path(src) == source:
            source.unlink()
            source.symlink_to(target)
        return real_rename(src, dst)

    monkeypatch.setattr(session_module.os, "rename", replace_with_symlink)
    with pytest.raises(SessionError, match="changed while"):
        session.apply()
    assert source.is_symlink()
    assert target.read_text() == "do not change this\n"
    assert service.sources["Main.lean"] == SORRY


def test_apply_interrupted_after_rename_preserves_recovery_before_python_records_it(
    project, monkeypatch
):
    root, service, session, _ = _suggestion_for_apply(project)
    source = root / "Main.lean"
    real_rename = os.rename

    def interrupt_after_rename(src, dst):
        real_rename(src, dst)
        if Path(src) == source:
            raise KeyboardInterrupt("interrupted after rename")

    monkeypatch.setattr(session_module.os, "rename", interrupt_after_rename)
    revision = service.revision
    with pytest.raises(KeyboardInterrupt, match="interrupted after rename"):
        session.apply()
    original = next((root / ".leanwarp/apply-backups").glob("*/original"))
    assert original.read_text() == SORRY
    assert (original.parent / "RECOVERY.txt").is_file()
    assert source.read_text() == SORRY
    assert (root / ".leanwarp/apply-recovery.txt").is_file()
    assert session.status()["recovery_required"] is True
    assert session.recover()["apply_recovery"].endswith("apply-recovery.txt")
    for command in (session.apply, session.sync):
        with pytest.raises(SessionError, match="needs recovery"):
            command()
    assert service.revision == revision and service.sources["Main.lean"] == SORRY


def test_history_exports_raised_account_history_beyond_two_thousand_pages(account, monkeypatch):
    _, _, session = account
    total = 50_001

    def operations(workspace_id, *, cursor=None):
        start = int(cursor or 0)
        end = min(start + 25, total)
        return {
            "operations": [
                {"operation_id": str(index), "workspace_id": workspace_id}
                for index in range(start, end)
            ],
            "next_cursor": str(end) if end < total else None,
        }

    monkeypatch.setattr(session.cloud, "operations", operations)
    assert sum(1 for _ in session.history("w")) == total


def test_history_refuses_repeated_cursor_before_yielding_duplicate_page(account, monkeypatch):
    _, _, session = account
    calls = []

    def operations(workspace_id, *, cursor=None):
        calls.append(cursor)
        return {"operations": [{"workspace_id": workspace_id}], "next_cursor": "same"}

    monkeypatch.setattr(session.cloud, "operations", operations)
    history = session.history("w")
    next(history)
    with pytest.raises(SessionError, match="repeated a cursor"):
        next(history)
    assert calls == [None, "same"]


def _sent(service: Service, since: int) -> list[tuple[str, str]]:
    return [(r.method, r.url.path.rsplit("/", 1)[-1]) for r in service.requests[since:]]


def test_changed_sources_travel_with_their_operation_in_one_request(project):
    root, service, _, session = project
    session.connect()
    before = len(service.requests)
    session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=5)
    # The operation completed on submission, so nothing is read afterwards.
    assert _sent(service, before) == [("POST", "run")]
    assert "True" in service.sources["Main.lean"]
    (root / "Main.lean").write_text("theorem candidate : False := by sorry\n")
    before = len(service.requests)
    session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=5)
    # The previous operation is known to have finished, so it is not read again.
    assert _sent(service, before) == [("POST", "run")]
    assert "False" in service.sources["Main.lean"]
    before = len(service.requests)
    # Held, with nothing changed, it is still one request: the hold is `run`'s.
    session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=5)
    assert _sent(service, before) == [("POST", "run")]
    assert "wait_seconds" in service.requests[-1].url.params
    before = len(service.requests)
    # Unheld, with nothing changed, it is a plain submission.
    session.submit_and_wait("check", {"file": "Main.lean"}, wait_seconds=0)
    assert _sent(service, before) == [("POST", "operations")]


def test_a_new_client_with_the_same_key_reuses_the_saved_account(project):
    root, service, _, session = project
    session.connect()
    session.submit("check", {"file": "Main.lean"})
    reads = sum(r.url.path.endswith("/account") for r in service.requests)
    for key, expected in (("secret", reads), ("another", reads + 1)):
        with LeanWarpCloud(
            key,
            base_url="https://api.example",
            retries=0,
            transport=httpx.MockTransport(service.handle),
        ) as cloud:
            ProjectSession(cloud, root).status()
        assert sum(r.url.path.endswith("/account") for r in service.requests) == expected
    cache = root / ".leanwarp/cache.json"
    assert "secret" not in cache.read_text()
    # A damaged cache only costs the read it would have saved.
    for damaged in ("{", '{"account": "\u00e9"}', '{"account": 7}'):
        cache.write_text(damaged)
        ProjectSession(session.cloud, root).status()


def test_a_refused_submission_keeps_the_sources_its_request_committed(project):
    _, service, _, session = project
    session.connect()
    before = len(service.requests)
    service.reject_submission = True
    with pytest.raises(LeanWarpCloudError):
        session.submit("check", {"file": "Main.lean"})
    # Adopted from the refusal, without writing the sources again.
    assert "PUT" not in [method for method, _ in _sent(service, before)]
    journal = json.loads(session.path.read_text())
    assert journal["pending"] is None
    assert journal["revision"] == service.revision == 1
    # The next submission builds on that revision instead of conflicting with it.
    before = len(service.requests)
    assert session.submit("check", {"file": "Main.lean"})["revision"] == 1
    assert _sent(service, before) == [("POST", "operations")]


def test_an_interrupted_settlement_of_a_refused_submission_stays_recoverable(project, monkeypatch):
    root, service, cloud, session = project
    session.connect()
    service.reject_submission = True

    def unreadable(_workspace_id):
        raise LeanWarpTransportError("could not reach LeanWarp")

    monkeypatch.setattr(cloud, "workspace_files", unreadable)
    with pytest.raises(LeanWarpCloudError):
        session.submit("check", {"file": "Main.lean"})
    # The committed update is still recorded, not forgotten with the refusal.
    assert json.loads(session.path.read_text())["pending"]["method"] == "reconcile_upload"
    monkeypatch.undo()
    ProjectSession(cloud, root).recover()
    journal = json.loads(session.path.read_text())
    assert journal["pending"] is None and journal["revision"] == service.revision == 1


def test_a_committed_upload_is_adopted_beside_files_only_the_workspace_has(account):
    root, service, session = account
    session.connect(workspace_id="w")
    (root / "Helper.lean").write_text("def helper := 2")
    service.reject_submission = True
    with pytest.raises(LeanWarpCloudError):
        session.submit("check", {"file": "Main.lean"})
    journal = json.loads(session.path.read_text())
    assert journal["pending"] is None
    assert journal["revision"] == service.revision
    assert "Old.lean" in service.sources and "Old.lean" not in journal["files"]


def test_a_rejection_that_committed_nothing_writes_nothing(project):
    _, service, _, session = project
    session.connect()
    before = len(service.requests)
    service.reject = True
    with pytest.raises(LeanWarpCloudError):
        session.submit("check", {"file": "Main.lean"})
    assert [method for method, _ in _sent(service, before) if method == "PUT"] == []
    journal = json.loads(session.path.read_text())
    assert journal["pending"] is None
    assert journal["revision"] == service.revision == 0


def test_a_rejection_on_a_removed_workspace_leaves_nothing_to_recover(project, monkeypatch):
    _, service, cloud, session = project
    session.connect()
    service.reject = True

    def removed(_workspace_id):
        raise LeanWarpCloudError(404, "workspace_not_found", "gone")

    monkeypatch.setattr(cloud, "workspace_files", removed)
    with pytest.raises(LeanWarpCloudError):
        session.submit("check", {"file": "Main.lean"})
    assert json.loads(session.path.read_text())["pending"] is None


def test_submissions_carry_the_options_of_the_library_that_holds_the_file(project, monkeypatch):
    root, service, _, session = project
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"p","packages":[]}')
    (root / "lakefile.toml").write_text(
        'name = "p"\n[leanOptions]\nmaxSynthPendingDepth = 3\nwarn.sorry = false\n'
        '[[lean_lib]]\nname = "Main"\nleanOptions = { autoImplicit = false }\n'
        '[[lean_lib]]\nname = "Q"\nleanOptions = { autoImplicit = true }\n'
    )
    for name in ("Q", "Loose"):
        (root / f"{name}.lean").write_text("theorem bar (x : a) : x = x := rfl\n")
    session.connect()
    shared, unsupported = {"maxSynthPendingDepth": 3}, ["warn.sorry"]
    for kind in ("check", "inspect", "try_tactics", "verify_target", "suggest", "repair_proofs"):
        for file, options, ignored in (
            ("Main.lean", {**shared, "autoImplicit": False}, unsupported),
            ("Q.lean", {**shared, "autoImplicit": True}, unsupported),
            ("Loose.lean", shared, ["autoImplicit", *unsupported]),
        ):
            operation = session.submit(kind, {"file": file})
            body = json.loads(service.requests[-1].content)
            assert body["payload"] == {"file": file, "lean_options": options}
            # The result says what the lakefile sets that it ran without, read again too.
            for shown in (operation, session.wait(timeout=5), session.status()["operation"]):
                assert shown["lean_options_ignored"] == ignored
    # Inline proofs are in no library.
    batch = session.submit("verify_batch", {"codes": [{"custom_id": "1", "proof": "x"}]})
    assert json.loads(service.requests[-1].content)["payload"]["lean_options"] == shared
    assert batch["lean_options_ignored"] == ["autoImplicit", *unsupported]
    # Those of the lakefile it was sent under, whatever becomes of the file meanwhile.
    lakefile, sent = (root / "lakefile.toml").read_text(), session.cloud.submit

    def edited(*args: Any, **kwargs: Any) -> Any:
        answer = sent(*args, **kwargs)
        (root / "lakefile.toml").write_text(lakefile.replace("warn.", "debug.x = 1\nwarn."))
        return answer

    with monkeypatch.context() as during:
        during.setattr(session.cloud, "submit", edited)
        operation = session.submit("check", {"file": "Main.lean"})
    (root / "lakefile.toml").write_text(lakefile)
    assert operation["lean_options_ignored"] == unsupported
    # The caller's own options are the ones it runs with.
    session.submit("check", {"file": "Q.lean", "lean_options": {"autoImplicit": False}})
    body = json.loads(service.requests[-1].content)
    assert body["payload"]["lean_options"] == {"autoImplicit": False}
    # Malformed ones are the service's to refuse.
    session.submit("check", {"file": "Q.lean", "lean_options": 1})
    # A solution and its challenge are read with one set, so theirs must agree.
    with pytest.raises(UsageError, match=r"its challenge Q\.lean different Lean options"):
        session.submit("verify_target", {"file": "Main.lean", "against": "Q.lean"})
    # A challenge the project does not hold is refused before anything is sent.
    with pytest.raises(ProjectError, match=r"Gone\.lean"):
        session.submit("verify_target", {"file": "Main.lean", "against": "Gone.lean"})


def test_a_warning_fails_a_check_where_the_files_library_sets_warning_as_error(
    project, monkeypatch
):
    root, service, cloud, session = project
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"p","packages":[]}')
    (root / "lakefile.toml").write_text(
        'name = "p"\n[[lean_lib]]\nname = "Strict"\nglobs = ["Strict", "Own", "Prose"]\n'
        'moreLeanArgs = ["-DwarningAsError=true"]\n[[lean_lib]]\nname = "Main"\n'
    )
    (root / "Strict.lean").write_text("theorem s : True := trivial\n")
    # A file that names the option may set it otherwise for itself.
    (root / "Own.lean").write_text("set_option warningAsError false\n")
    # One that only mentions it, in a comment or a string, sets nothing.
    (root / "Prose.lean").write_text(
        "-- This library sets warningAsError.\n/- so does `warningAsError` here -/\n"
        'def s := "warningAsError"\n'
    )
    session.connect()
    lint = {"severity": "warning", "message": "1:4: warning: unused variable `x`"}
    sorry = {"severity": "warning", "message": "1:8: declaration uses `sorry`"}
    # LeanWarp's checker's, which `lake build` never gives.
    unused = {
        "severity": "warning",
        "message": "1 imported declaration(s) are not proved; nothing checked here uses them: "
        "Dep.hole",
    }
    answer: dict[str, Any] = {}

    def answered(body: dict[str, Any]) -> dict[str, Any]:
        # Never sent to Lean, where a draft's `sorry` would become an error.
        assert "warningAsError" not in json.dumps(body["payload"])
        if body["kind"] == "check":
            return dict(answer)
        rows = [{"file": file, **answer} for file in body["payload"]["files"]]
        counts = dict.fromkeys(("failed", "unchecked_packages", "timed_out"), 0)
        counts |= {"infrastructure_failures": 0, "not_checked": 0}
        return {"status": "ok", "passed": len(rows), **counts, "results": rows}

    service.result_for = answered

    def judged(file: str, **payload: Any) -> tuple[Any, ...]:
        answer.clear()
        answer.update({"status": "ok", "diagnostics": [lint]}, **payload.pop("result", {}))
        shown = reported(
            session.submit_and_wait("check", {"file": file, **payload}, wait_seconds=5)
        )
        failure = shown["result"]["result"].get("failure") or {}
        return shown["success"], shown["decided"], failure.get("kind")

    failed = (False, True, "warning_as_error")
    assert judged("Prose.lean") == failed
    assert judged("Strict.lean") == failed
    # Read again, it still fails, says why, and names the option no longer.
    again = session.wait(timeout=5)
    assert reported(again)["success"] is False and "lean_options_ignored" not in again
    assert "`warningAsError`" in again["result"]["result"]["failure"]["message"]
    # History and export read it as `wait` does.
    page = {"operations": [service.operation], "next_cursor": None}
    with monkeypatch.context() as paged:
        paged.setattr(cloud, "operations", lambda *_, **__: page)
        (row,) = session.history_page()["operations"]
        assert (row["operation_id"], reported(row)["success"]) == (again["operation_id"], False)
        assert row["result"]["result"]["failure"]["kind"] == "warning_as_error"
        assert [reported(each)["success"] for each in session.history()] == [False]
    # Judged by its own submission's files: also when another is submitted before its
    # answer reaches its caller, and read again by its id after many more.
    wait, answers = cloud.wait, []

    def overtaken(operation_id: str, *, timeout: float) -> dict[str, Any]:
        answers.append(wait(operation_id, timeout=timeout))
        session.submit("check", {"file": "Main.lean"})
        return json.loads(json.dumps(answers[0]))

    with monkeypatch.context() as during:
        during.setattr(cloud, "wait", overtaken)
        service.pending_polls = 2  # One for its hold, then the poll ends it.
        first = session.submit_and_wait("check", {"file": "Strict.lean"}, wait_seconds=5)
        assert reported(first)["success"] is False
        for _ in range(9):
            session.submit("check", {"file": "Strict.lean"})
        during.setattr(cloud, "wait", lambda _id, *, timeout: answers[0])
        assert reported(session.wait(operation_id=first["operation_id"]))["success"] is False
        # Also once reconnected to the workspace, which still has it.
        with session._locked() as state:
            session._forget(state)
        session.connect(workspace_id="w")
        assert reported(session.wait(operation_id=first["operation_id"]))["success"] is False
        # Past the records kept, the oldest tenth goes, past any it cannot remove.
        during.setattr(session_module, "_WARNED_KEPT", 10)
        during.setattr(session_module, "_WARNED_SCANNED_ONE_IN", 1)
        (session.directory / "warned-0.json").mkdir()
        os.utime(session.directory / "warned-0.json", ns=(0, 0))
        latest = session.submit("check", {"file": "Strict.lean"})
        assert len(list(session.directory.glob("warned-*.json"))) == 10
        assert session._warned(latest["operation_id"]).is_file()
    assert judged("Main.lean") == judged("Own.lean") == (True, True, None)
    assert session.status()["operation"]["lean_options_ignored"] == ["warningAsError"]
    assert judged("Strict.lean", result={"diagnostics": []}) == (True, True, None)
    assert judged("Strict.lean", result={"diagnostics": [unused]}) == (True, True, None)
    assert judged("Strict.lean", result={"diagnostics": [unused, lint]}) == failed
    # A draft's own `sorry` is no such warning; another beside it is.
    draft = {"strict": False}
    assert judged("Strict.lean", **draft, result={"diagnostics": [sorry, unused]}) == (
        True,
        True,
        None,
    )
    assert judged("Strict.lean", result={"diagnostics": [sorry]}) == failed
    assert judged("Strict.lean", **draft, result={"diagnostics": [sorry, lint]}) == failed
    unchecked = {"status": "unchecked_packages", "unchecked_packages": {"packages": ["q"]}}
    assert judged("Strict.lean", result=unchecked) == failed
    # One the result left out may be a warning.
    assert judged("Strict.lean", result={"diagnostics": [], "diagnostics_omitted": 2}) == failed
    # A partial check stays one, refused.
    partial = {"status": "partial", "coverage": {}}
    assert judged("Strict.lean", **draft, result=partial) == failed
    assert judged("Strict.lean", result={**partial, "diagnostics": []}) == (False, False, None)
    # The batch's counters follow its rows, in one operation.
    answer.update(status="ok", diagnostics=[lint])
    before = len(service.requests)
    files = ["Strict.lean", "Main.lean", "Own.lean"]
    batch = session.submit_and_wait("check_files", {"files": files}, wait_seconds=5)
    result = batch["result"]["result"]
    assert [row["status"] for row in result["results"]] == ["rejected", "ok", "ok"]
    assert (result["status"], result["passed"], result["failed"]) == ("failed", 2, 1)
    assert (reported(batch)["success"], reported(batch)["decided"]) == (False, True)
    assert sum(request.method == "POST" for request in service.requests[before:]) == 1
    # MCP judges it the same.
    server = create_server(cloud, str(root))
    asked = asyncio.run(server.call_tool("check", {"file": "Strict.lean"}))[0][0].text
    assert json.loads(asked)["success"] is False


def test_status_names_options_the_service_will_not_apply(project):
    root, _, _, session = project
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","name":"p","packages":[]}')
    (root / "lakefile.toml").write_text('name = "p"\n[leanOptions]\nwarn.sorry = false\n')
    session.connect()
    status = session.status()
    assert status["lean_options"] == {}
    assert status["lean_options_ignored"] == ["warn.sorry"]


def test_recovery_after_a_rejection_never_uploads_what_was_rejected(project, monkeypatch):
    root, service, cloud, session = project
    session.connect()
    service.reject = True

    def unreadable(_workspace_id):
        raise LeanWarpTransportError("could not reach LeanWarp")

    monkeypatch.setattr(cloud, "workspace_files", unreadable)
    with pytest.raises(LeanWarpCloudError):
        session.submit("check", {"file": "Main.lean"})
    monkeypatch.undo()
    before = len(service.requests)
    ProjectSession(cloud, root).recover()
    assert _sent(service, before) == [("GET", "files")]
    journal = json.loads(session.path.read_text())
    assert journal["pending"] is None
    assert journal["revision"] == service.revision == 0


class EarlyStart(AccountWorkspaces):
    """Answers a connection's request for its worker with ``answer``."""

    answer: Any = (202, {"workspace_id": "w", "state": "starting", "generation": 1})

    def handle(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/workspaces/w/start"):
            response = super().handle(request)
            if request.url.path.endswith(("/workspaces", "/workspaces/w")) and response.is_success:
                return httpx.Response(
                    response.status_code,
                    json={**response.json(), "updated_at": "2026-12-04T00:00:00Z"},
                )
            return response
        self.requests.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        status, body = self.answer
        return httpx.Response(status, json=body)

    @property
    def starts(self) -> int:
        return sum(request.url.path.endswith("/start") for request in self.requests)


@pytest.fixture
def early(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A project outside CI, with nothing chosen about early starts."""
    monkeypatch.delenv("CI")
    monkeypatch.delenv("LEANWARP_EARLY_START", raising=False)
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.26.0\n")
    (tmp_path / "lake-manifest.json").write_text('{"version":"1.1.0","packages":[]}')
    (tmp_path / "Main.lean").write_text("theorem candidate : True := by trivial\n")
    service = EarlyStart()
    # Retries stay on: an early start must not use them.
    with LeanWarpCloud(
        "secret", base_url="https://api.example", transport=httpx.MockTransport(service.handle)
    ) as cloud:
        yield service, ProjectSession(cloud, tmp_path)


@pytest.mark.parametrize("workspace_id", [None, "w"])
def test_each_connect_asks_once_for_the_worker_and_operations_never_do(early, workspace_id):
    service, session = early
    connected = session.connect(workspace_id=workspace_id)
    assert service.starts == 1
    # What connect reports is the workspace as the start left it.
    assert (connected["state"], connected["generation"]) == ("starting", 1)
    assert connected.get("connected_existing", False) is (workspace_id is not None)
    # The worker is asked for once the connection is already made, and only the
    # budget's, capacity's and workspaces' words are read after it, so they never delay
    # the start.
    start, budget, capacity, usage = service.requests[-4:]
    assert (start.url.path.endswith("/start"), budget.url.path) == (True, "/v1/leanwarp/budget")
    assert capacity.url.params["capacity_note"] == "true"
    assert usage.url.path == "/v1/leanwarp/workspaces/w/usage"
    assert json.loads(start.content) == {"expected_updated_at": "2026-12-04T00:00:00Z"}
    session.connect()
    assert service.starts == 2
    session.submit("check", {"file": "Main.lean"})
    assert service.starts == 2
    # No worker for another folder put at the project's path as the workspace is read.
    root, gone, workspace = session.root, session.root.with_name("gone"), session.cloud.workspace

    def swapping(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = workspace(*args, **kwargs)
        root.rename(gone)
        shutil.copytree(gone, root)
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session.cloud, "workspace", swapping)
        with pytest.raises(ProjectError, match="appeared, moved or went away"):
            session.connect()
    assert service.starts == 2
    shutil.rmtree(root)
    gone.rename(root)
    # Nor one hidden as a failed start: the move the start request found is reported.
    request = session.cloud._request

    def moving(method: str, path: str, *args: Any, **kwargs: Any) -> Any:
        if path.endswith("/start"):
            root.rename(gone)
            shutil.copytree(gone, root)
        return request(method, path, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session.cloud, "_request", moving)
        with pytest.raises(ProjectError, match="appeared, moved or went away"):
            session.connect()
    assert service.starts == 2
    shutil.rmtree(root)
    gone.rename(root)
    # Nor for plain files that became a Lake project as the workspace is read.

    def becoming(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = workspace(*args, **kwargs)
        (root / "lakefile.toml").write_text('name = "p"\n')
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session.cloud, "workspace", becoming)
        with pytest.raises(ProjectError, match="appeared, moved or went away"):
            session.connect()
    assert service.starts == 2
    (root / "lakefile.toml").unlink()


@pytest.mark.parametrize(
    "answer",
    [
        (404, {"detail": "Not Found"}),  # an API without early starts
        (403, {"error": {"code": "leanwarp_key_scope_denied"}}),
        (409, {"error": {"code": "operation_limit_exceeded"}}),
        (503, {"error": {"code": "capacity_unavailable"}}),
        (202, ["not an object"]),
        httpx.ConnectError("connection reset"),
        httpx.ReadTimeout("response lost"),
    ],
)
def test_a_failed_early_start_never_fails_connect(early, answer):
    service, session = early
    service.answer = answer
    assert session.connect()["workspace_id"] == "w"
    # Asked once, and nothing is left for a later call to repeat.
    assert service.starts == 1
    assert session.submit("check", {"file": "Main.lean"})["state"] == "completed"
    assert service.starts == 1


@pytest.mark.parametrize(
    ("ci", "chosen", "default", "starts"),
    [
        ("true", None, "on", 0),
        ("1", "on", "on", 0),
        ("false", None, "on", 1),
        (None, "off", "on", 0),
        (None, "OFF ", "on", 0),
        (None, "on", "off", 1),
        (None, None, "off", 0),
    ],
)
def test_early_starts_are_off_in_ci_and_where_switched_off(
    early, monkeypatch, ci, chosen, default, starts
):
    service, session = early
    for name, value in (("CI", ci), ("LEANWARP_EARLY_START", chosen)):
        if value is not None:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr("leanwarp_cloud.config.EARLY_START_DEFAULT", default)
    session.connect()
    assert service.starts == starts
