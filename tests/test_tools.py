from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest
from leanwarp_cloud import OperationOutcome
from leanwarp_cloud.compact import compact
from leanwarp_cloud.config import load_client
from leanwarp_cloud.outcome import Judgement, reported
from leanwarp_cloud.session import SessionError

from .test_session import AccountWorkspaces, Service

TEST_KEY = f"lw_test_{'a' * 32}.{'s' * 43}"
# Test keys reach the service this names: here, the local fixture. Installed
# users authenticate with a live key alone; no URL-setting CLI is needed.
TEST_ORIGIN_VARIABLE = "LEANWARP_TEST_API_ORIGIN"


@contextmanager
def local_api():
    service = Service()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.respond()

        def do_PUT(self):
            self.respond()

        def respond(self):
            if self.path.endswith("/stop"):
                body = {"workspace_id": "w", "state": "stopped", "revision": service.revision}
                response = httpx.Response(200, json=body)
            else:
                request = httpx.Request(
                    self.command,
                    f"http://127.0.0.1{self.path}",
                    headers=dict(self.headers),
                    content=self.rfile.read(int(self.headers.get("Content-Length", "0"))),
                )
                assert request.headers["Authorization"] == f"Bearer {TEST_KEY}"
                response = service.handle(request)
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield service, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def project(root):
    (root / "lean-toolchain").write_text("leanprover/lean4:v4.26.0\n")
    (root / "lake-manifest.json").write_text('{"version":"1.1.0","packages":[]}')
    (root / "Main.lean").write_text("theorem candidate : True := by trivial\n")


@pytest.mark.parametrize(
    "arguments,heading",
    [((), "name: leanwarp"), (("--reference",), "# LeanWarp reference")],
)
def test_cli_guidance_works_without_credentials_or_project(tmp_path, arguments, heading):
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"LEANWARP_BASE_URL", "LEANWARP_API_KEY"}
    }
    environment["XDG_CONFIG_HOME"] = str(tmp_path / "config")
    run = subprocess.run(  # noqa: S603 -- fixed module and test arguments
        [sys.executable, "-I", "-m", "leanwarp_cloud.cli", "skill", *arguments],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert run.returncode == 0, run.stderr + run.stdout
    assert heading in run.stdout
    assert not run.stderr
    assert not (tmp_path / ".leanwarp").exists()
    assert not (tmp_path / "config").exists()


def test_cli_installed_project_workflow_and_skill(tmp_path):
    project(tmp_path)
    with local_api() as (service, origin):
        environment = {
            **os.environ,
            TEST_ORIGIN_VARIABLE: origin,
            "LEANWARP_API_KEY": TEST_KEY,
            # So connect finds no record of this machine's own skills.
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
        }

        def command(*args, expected=0):
            run = subprocess.run(  # noqa: S603 -- fixed module and test arguments
                [sys.executable, "-m", "leanwarp_cloud.cli", "--project", str(tmp_path), *args],
                env=environment,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            assert TEST_KEY not in run.stdout + run.stderr
            assert run.returncode == expected, run.stderr + run.stdout
            return run.stdout

        assert "name: leanwarp" in command("skill")
        diagnosis = json.loads(command("doctor"))
        assert diagnosis["compatible"] is True
        # The versions it serves are `versions`' to list.
        assert diagnosis["project"]["lean_toolchain"] and "toolchains" not in diagnosis
        assert diagnosis["worker"] == {"usage_based": False}
        assert "resources" not in diagnosis and "default_resource_profile" not in diagnosis
        # The service's address only on request.
        assert "base_url" not in diagnosis
        assert json.loads(command("doctor", "--show-url"))["base_url"] == origin
        # As a workspace stores it.
        source_bytes = len(json.dumps({"Main.lean": (tmp_path / "Main.lean").read_text()}))
        assert diagnosis["upload"] == {
            "file_count": 1,
            "total_bytes": source_bytes,
            "problems": [],
        }
        upload = json.loads(command("files"))
        assert [file["path"] for file in upload["files"]] == ["Main.lean"]
        assert json.loads(command("connect", "--max-spend", "2.000001"))["workspace_id"] == "w"
        creation = next(
            r for r in service.requests if r.method == "POST" and r.url.path.endswith("/workspaces")
        )
        assert json.loads(creation.content)["max_spend_microusd"] == 2_000_001
        assert json.loads(command("connect"))["max_spend_microusd"] == 2_000_001
        mismatch = json.loads(command("connect", "--max-spend", "3", expected=2))
        assert "different spending limit" in mismatch["message"]
        assert json.loads(command("versions"))["toolchains"]
        assert json.loads(command("resources")) == {"worker": {"usage_based": False}}
        assert json.loads(command("sync"))["revision"] == 1
        first = json.loads(command("check", "Main.lean", expected=1))
        assert first["kind"] == "check"
        # Results lead with whether they passed; the full server receipt follows.
        assert next(iter(first)) == "success" and first["success"] is False
        assert json.loads(command("wait", expected=1))["operation_id"] == first["operation_id"]

        def submitted() -> dict:
            posted = (r for r in reversed(service.requests) if r.method == "POST")
            return json.loads(next(posted).content)["payload"]

        assert submitted() == {"file": "Main.lean", "strict": True}
        command("check", "Main.lean", "--draft", expected=1)
        assert submitted() == {"file": "Main.lean", "strict": False}
        invalid = json.loads(command("check", "Main.lean", "--wait", "99", expected=2))
        assert invalid["error"] == "invalid_arguments"
        assert "between 0 and 40 seconds" in invalid["message"]
        service.pending_polls = 1_000
        running = json.loads(command("check", "Main.lean", "--wait", "0.2", expected=3))
        assert running["state"] == "queued" and running["success"] is None
        service.pending_polls = 1
        assert json.loads(command("wait", expected=1))["state"] == "completed"
        (tmp_path / "Main.lean").write_text("theorem candidate : True := True.intro\n")
        command("verify", "Main.lean", "--declaration", "candidate", "--target", "True", expected=1)
        assert service.workspace_count == 1
        assert service.revision == 2
        assert "True.intro" in service.sources["Main.lean"]
        body = json.loads(next(r.content for r in reversed(service.requests) if r.method == "POST"))
        assert body["payload"]["execution_mode"] == "reusable"
        assert json.loads(command("stop"))["state"] == "stopped"


def test_mcp_stdio_uses_same_project_session_without_key_arguments(tmp_path, mcp_errlog):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    project(tmp_path)
    with local_api() as (service, origin):

        async def exercise():
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "leanwarp_cloud.cli", "--project", str(tmp_path), "mcp"],
                env={
                    TEST_ORIGIN_VARIABLE: origin,
                    "LEANWARP_API_KEY": TEST_KEY,
                    "XDG_CONFIG_HOME": str(tmp_path / "config"),
                },
            )
            async with (
                stdio_client(parameters, errlog=mcp_errlog) as (read, write),
                ClientSession(read, write) as client,
            ):
                initialized = await client.initialize()
                assert "leanwarp://reference" in initialized.instructions
                available = await client.list_resources()
                assert {str(resource.uri) for resource in available.resources} == {
                    "leanwarp://guide",
                    "leanwarp://reference",
                }
                for uri, heading in (
                    ("leanwarp://guide", "# LeanWarp"),
                    ("leanwarp://reference", "# LeanWarp reference"),
                ):
                    resource = await client.read_resource(uri)
                    assert heading in resource.contents[0].text
                    assert TEST_KEY not in resource.contents[0].text
                assert not (tmp_path / ".leanwarp").exists()
                catalog = await client.list_tools()
                assert {
                    "connect",
                    "verify_target",
                    "recover",
                    "stop",
                    "workspaces",
                    "history",
                    "delete",
                } <= {t.name for t in catalog.tools}
                hints = {t.name: t.annotations for t in catalog.tools}
                assert hints["delete"].destructiveHint is True
                # A check is not confirmed on each call: notices announce a replacement.
                assert hints["check"].destructiveHint is False
                assert hints["history"].readOnlyHint is True
                assert "api_key" not in json.dumps([t.inputSchema for t in catalog.tools])
                connect_schema = next(t.inputSchema for t in catalog.tools if t.name == "connect")
                assert "max_spend_microusd" in connect_schema["properties"]
                assert "profile" not in json.dumps([t.inputSchema for t in catalog.tools])
                resources = await client.call_tool("resources", {})
                assert not resources.isError, resources
                assert json.loads(resources.content[0].text) == {"worker": {"usage_based": False}}
                connected = await client.call_tool("connect", {"max_spend_microusd": 2_000_001})
                assert not connected.isError, connected
                body = json.loads(
                    next(
                        r.content
                        for r in service.requests
                        if r.method == "POST" and r.url.path.endswith("/workspaces")
                    )
                )
                assert body["max_spend_microusd"] == 2_000_001
                conflict = await client.call_tool("connect", {"max_spend_microusd": 3_000_000})
                assert conflict.isError
                assert "different spending limit" in conflict.content[0].text
                submitted = await client.call_tool("check", {"file": "Main.lean"})
                assert not submitted.isError, submitted
                # The default inline wait returns the finished result in the same call.
                assert json.loads(submitted.content[0].text)["state"] == "completed"
                result = await client.call_tool("wait", {"timeout": 1})
                assert not result.isError, result
                stopped = await client.call_tool("stop")
                assert not stopped.isError, stopped

        asyncio.run(exercise())
        assert service.workspace_count == 1
        assert (tmp_path / ".leanwarp" / "session.json").is_file()


def test_mcp_redacts_unexpected_transport_details(tmp_path):
    from leanwarp_cloud import LeanWarpCloud
    from leanwarp_cloud.mcp_server import create_server

    def fail(_request):
        raise httpx.ConnectError("Authorization: Bearer should-never-leak")

    with LeanWarpCloud(
        "should-never-leak",
        base_url="https://api.example",
        retries=0,
        transport=httpx.MockTransport(fail),
    ) as cloud:
        server = create_server(cloud, str(tmp_path))

        async def call():
            with pytest.raises(Exception) as raised:
                await server.call_tool("account", {})
            assert "should-never-leak" not in str(raised.value)
            assert "transport_error" in str(raised.value)

        asyncio.run(call())


@pytest.mark.parametrize(
    "kind,result,success",
    [
        ("inspect", {"status": "available", "goal_contexts": [{"target": "True"}]}, True),
        ("inspect", {"status": "proof_state", "goal_contexts": [{"target": "True"}]}, True),
        (
            "inspect",
            {
                "status": "metadata_only",
                "goal_contexts": [{"target": "True"}],
                "retained_proof_state": False,
                "observation_only": True,
            },
            True,
        ),
        (
            "inspect",
            {
                "status": "metadata_only",
                "goal_status": "available",
                "goal_contexts": [{"target": "True"}],
            },
            True,
        ),
        (
            "inspect",
            {
                "status": "metadata_only",
                "goal_status": "unavailable",
                "goal_contexts": [{"target": "True"}],
            },
            False,
        ),
        ("inspect", {"status": "metadata_only", "goal_contexts": []}, False),
        ("inspect", {"status": "available", "goal_contexts": [{}]}, False),
        ("try_tactics", {"results": [{"status": "failed"}]}, True),
    ],
)
def test_engine_outcomes_do_not_confuse_trial_execution_with_proof(kind, result, success):
    outcome = _completed(kind, result)
    assert outcome.successful is success
    assert not outcome.verified


@pytest.mark.parametrize("value", ["nan", "1.0000001", "1000000.000001", "-1"])
def test_cli_cap_rejects_invalid_amounts_before_loading_credentials(value, monkeypatch, capsys):
    from leanwarp_cloud import cli

    def not_loaded(*, interface):
        pytest.fail("invalid cap must not load credentials or contact the service")

    monkeypatch.setattr(cli, "load_client", not_loaded)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["connect", "--max-spend", value])
    assert stopped.value.code == 2
    output = json.loads(capsys.readouterr().out)
    assert output["error"] == "invalid_arguments"


@pytest.mark.parametrize("cap", [-1, 10**12 + 1, True, 1.0, 1.5, "2000000"])
def test_mcp_rejects_invalid_cap_before_contacting_service(tmp_path, cap):
    from leanwarp_cloud import LeanWarpCloud
    from leanwarp_cloud.mcp_server import create_server

    requests: list[httpx.Request] = []
    with LeanWarpCloud(
        TEST_KEY,
        base_url="https://api.example",
        transport=httpx.MockTransport(lambda request: requests.append(request)),
    ) as cloud:
        server = create_server(cloud, str(tmp_path))

        async def call():
            with pytest.raises(Exception, match="max_spend_microusd"):
                await server.call_tool("connect", {"max_spend_microusd": cap})

        asyncio.run(call())
    assert requests == []
    assert not (tmp_path / ".leanwarp").exists()


def test_credentials_require_key_and_reject_public_readable_file(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("LEANWARP_API_KEY", raising=False)
    monkeypatch.setenv(TEST_ORIGIN_VARIABLE, "https://test-api.example")
    with pytest.raises(SessionError, match="auth login"):
        load_client()
    path = tmp_path / "leanwarp" / "credentials.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"api_key": TEST_KEY}))
    path.chmod(0o644)
    with pytest.raises(SessionError, match="readable only by you"):
        load_client()
    path.chmod(0o600)
    with load_client() as client:
        assert client.base_url == "https://test-api.example"


def test_cli_reports_its_version(capsys):
    from leanwarp_cloud import __version__
    from leanwarp_cloud.cli import parser

    with pytest.raises(SystemExit) as exited:
        parser().parse_args(["--version"])
    assert exited.value.code == 0
    assert capsys.readouterr().out.strip() == f"leanwarp {__version__}"


def test_cli_reports_argument_mistakes_as_json(capsys):
    from leanwarp_cloud.cli import main

    with pytest.raises(SystemExit) as exited:
        main(["inspect", "Main.lean", "--line", "1"])
    assert exited.value.code == 2
    error = json.loads(capsys.readouterr().out)
    assert error["error"] == "invalid_arguments"
    assert "--column" in error["message"]


@pytest.mark.parametrize(
    ("arguments", "option"),
    [
        (["check", "--all", "--file-timeout", "600"], "--file-timeout"),
        (["check-files", "Main.lean", "--file-timeout", "0"], "--file-timeout"),
        (["verify-batch", "proofs.jsonl", "--proof-timeout", "1.5"], "--proof-timeout"),
    ],
)
def test_cli_refuses_a_per_entry_time_out_of_range_before_any_request(
    arguments, option, monkeypatch, capsys
):
    from leanwarp_cloud import cli

    def never(**_: object) -> None:
        raise AssertionError("no client is made for a refused argument")

    monkeypatch.setattr(cli, "load_client", never)
    with pytest.raises(SystemExit) as exited:
        cli.main(arguments)
    assert exited.value.code == 2
    error = json.loads(capsys.readouterr().out)
    assert error["error"] == "invalid_arguments"
    assert (
        f"argument {option}: must be a whole number of seconds from 1 to 300" in (error["message"])
    )


def test_cli_explains_a_malformed_key(monkeypatch, capsys, tmp_path):
    from leanwarp_cloud.cli import main

    monkeypatch.setenv("LEANWARP_API_KEY", "lw_live_fake")
    (tmp_path / "Main.lean").write_text("example : True := trivial")
    assert main(["--project", str(tmp_path), "doctor"]) == 2
    error = json.loads(capsys.readouterr().out)
    assert "not a LeanWarp API key" in error["message"]


def test_mcp_starts_and_explains_sign_in_before_credentials_exist(tmp_path, monkeypatch):
    from leanwarp_cloud.mcp_server import create_server

    def not_signed_in():
        raise SessionError("not signed in; run `leanwarp auth login` or set LEANWARP_API_KEY")

    server = create_server(not_signed_in, str(tmp_path))

    async def call():
        guide = await server.read_resource("leanwarp://guide")
        assert "# LeanWarp" in next(iter(guide)).content
        tools = {tool.name: tool for tool in await server.list_tools()}
        assert {"doctor", "environments", "connect", "verify_target", "files"} <= set(tools)
        assert "draft" in tools["check"].inputSchema["properties"]
        with pytest.raises(Exception, match="auth login"):
            await server.call_tool("doctor", {})
        # Listing the upload reads only local files, so it works before sign-in.
        listing = await server.call_tool("files", {})
        assert '"file_count": 0' in listing[0][0].text

    asyncio.run(call())


def test_cli_exports_history_without_overwriting_and_deletes_only_when_named(
    tmp_path, monkeypatch, capsys
):
    from leanwarp_cloud import LeanWarpCloud, cli

    project(tmp_path)
    service = AccountWorkspaces()
    monkeypatch.setattr(
        cli,
        "load_client",
        lambda *, interface: LeanWarpCloud(
            TEST_KEY,
            base_url="https://api.example",
            transport=httpx.MockTransport(service.handle),
            interface=interface,
        ),
    )

    def run(*arguments: str) -> tuple[int, dict]:
        code = cli.main(["--project", str(tmp_path), *arguments])
        return code, json.loads(capsys.readouterr().out.splitlines()[-1])

    assert run("connect", "--workspace", "w")[0] == 0
    output = tmp_path / "history.jsonl"
    assert run("export", "--output", str(output)) == (
        0,
        {"status": "exported", "operations": 5, "output": str(output)},
    )
    lines = output.read_text().splitlines()
    assert [json.loads(line)["operation_id"] for line in lines] == [f"op-{n}" for n in range(5)]
    code, refused = run("export", "--output", str(output))
    assert code == 2 and "exists" in refused["message"]
    assert output.read_text().splitlines() == lines
    # A failure part-way leaves no file that could pass for a complete export.
    service.history[4] = {**service.history[4], "workspace_id": "x"}
    partial = tmp_path / "partial.jsonl"
    assert run("export", "--output", str(partial))[0] == 2
    assert not partial.exists()

    with pytest.raises(SystemExit):
        cli.main(["--project", str(tmp_path), "delete"])
    capsys.readouterr()
    assert service.deleted == []
    assert run("delete", "--confirm", "w") == (
        0,
        {"status": "deleted", "workspace_id": "w", "disconnected": True},
    )
    assert TEST_KEY not in output.read_text()


def test_doctor_checks_a_project_against_the_public_catalog_before_sign_in(
    tmp_path, monkeypatch, capsys
):
    from leanwarp_cloud import LeanWarpCloud, cli, endpoints

    project(tmp_path)
    monkeypatch.delenv("LEANWARP_API_KEY", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    service = Service()
    monkeypatch.setattr(endpoints, "_LIVE_ORIGIN", "https://public.example")
    monkeypatch.setattr(
        cli,
        "LeanWarpCloud",
        lambda key, *, interface: LeanWarpCloud(
            key, transport=httpx.MockTransport(service.handle), interface=interface
        ),
    )
    assert cli.main(["--project", str(tmp_path), "doctor"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["compatible"] is True and report["signed_in"] is False
    assert report["project"]["lean_toolchain"] and "toolchains" not in report
    assert "auth login" in report["next"] and "base_url" not in report
    (request,) = service.requests
    assert request.url == "https://public.example/v1/leanwarp/versions"
    assert "Authorization" not in request.headers
    assert not (tmp_path / ".leanwarp").exists()
    # A source the first sync would refuse makes the project not ready.
    oversized = tmp_path / "Big.lean"
    oversized.write_bytes(b"x" * (8 * 1024 * 1024 + 1))
    assert cli.main(["--project", str(tmp_path), "doctor"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["compatible"] is False
    assert report["message"] == report["upload"]["problems"][0]
    assert report["message"].startswith("Big.lean is larger than")
    oversized.unlink()
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.99.0\n")
    assert cli.main(["--project", str(tmp_path), "doctor", "--show-url"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert "does not serve" in report["message"] and "`v`" not in report["message"]
    assert report["base_url"] == "https://public.example"
    # A release written without its `v` is named as Lean names it.
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:4.26.0\n")
    assert cli.main(["--project", str(tmp_path), "doctor"]) == 1
    assert json.loads(capsys.readouterr().out)["message"].endswith(
        "Lean's releases are named with a `v`: write leanprover/lean4:v4.26.0 in lean-toolchain"
    )
    # The catalog is public: listing it needs no key either.
    service.requests.clear()
    assert cli.main(["versions"]) == 0
    assert json.loads(capsys.readouterr().out)["toolchains"]
    (request,) = service.requests
    assert "Authorization" not in request.headers


_DEP = {"unchecked_packages": {"packages": ["dep"], "message": "not independently checked"}}


def _batch(status: str, entries: list[str]) -> dict[str, Any]:
    """A well-formed batch result whose counters count `entries`."""
    return {
        "status": status,
        "passed": entries.count("ok"),
        "failed": entries.count("error") + entries.count("rejected"),
        "unchecked_packages": entries.count("unchecked_packages"),
        "timed_out": entries.count("timeout"),
        "infrastructure_failures": entries.count("infrastructure_failure"),
        "not_checked": entries.count("not_checked"),
        "results": [{"status": entry} for entry in entries],
    }


def _completed(kind: str, result: dict[str, Any]) -> OperationOutcome:
    return OperationOutcome(
        {
            "operation_id": "o",
            "revision": 1,
            "state": "completed",
            "kind": kind,
            "result": {"operation_id": "o", "revision": 1, "generation": 1, "result": result},
        }
    )


MISSING = {"declaration": "missing", "status": "unavailable", "reason": "declaration_not_found"}


@pytest.mark.parametrize(
    ("kind", "result", "success"),
    [
        ("suggest", {"status": "closed", "verification": "strict", "patch": {}}, True),
        ("suggest", {"status": "closed", "verification": "declaration", "patch": {}}, True),
        # A tier this client does not know is never taken for a proof.
        ("suggest", {"status": "closed", "verification": "no_new_errors", "patch": {}}, False),
        # A closing tactic without a recheck verdict or patch is not a usable suggestion.
        ("suggest", {"status": "closed", "patch": {}}, False),
        ("suggest", {"status": "closed", "verification": "strict"}, False),
        ("holes", {"status": "ok", "holes": []}, True),
        ("proof_states", {"status": "error", "rows": []}, True),
        # An environment that cannot list them gave no answer.
        ("proof_states", {"status": "unsupported", "file": "Main.lean"}, False),
        ("extract_decls", {"status": "ok", "declarations": []}, True),
        ("extract_decls", {"status": "error", "declarations": []}, True),
        ("extract_decls", {"status": "timeout", "declarations": []}, False),
        # A name asked for that the file does not declare fails it.
        ("extract_decls", {"status": "ok", "declarations": [], "axiom_audits": [MISSING]}, False),
        ("sorry2lemma", {"status": "extracted", "targets": [], "source_changed": True}, True),
        ("sorry2lemma", {"status": "no_targets", "targets": [], "source_changed": False}, True),
        ("sorry2lemma", {"status": "failed", "targets": [], "source_changed": False}, False),
        ("check_files", _batch("ok", ["ok"]), True),
        # Every file must pass, whatever an inconsistent summary claims.
        ("verify_batch", _batch("ok", ["ok", "rejected"]), False),
    ],
)
def test_source_tool_outcomes_report_success_only_for_usable_results(kind, result, success):
    outcome = _completed(kind, result)
    assert outcome.successful is success
    assert not outcome.verified
    if "axiom_audits" in result:
        # Decided, and naming what is missing, also once shortened for MCP.
        assert outcome.judgement == Judgement(success=False, decided=True)
        assert compact(reported(outcome.operation))["not_found"] == ["missing"]


PROOFS = [
    {"custom_id": "p1", "proof": "example : True := ⟨⟩ -- a\u2028b\u0085c"},
    {"custom_id": "p2", "proof": "import Mathlib\nexample : 2 + 2 = 4 := by norm_num"},
]


@pytest.mark.parametrize(
    ("arguments", "kind", "payload"),
    [
        (
            ["suggest", "Main.lean", "--line", "2", "--column", "3"],
            "suggest",
            {"file": "Main.lean", "line": 2, "column": 3},
        ),
        (
            [
                "suggest",
                "Main.lean",
                "--line",
                "2",
                "--column",
                "3",
                "--tactic",
                "omega",
                "--tactic",
                "simp",
                "--tactic-timeout",
                "500",
            ],
            "suggest",
            {
                "file": "Main.lean",
                "line": 2,
                "column": 3,
                "tactics": ["omega", "simp"],
                "timeout_ms": 500,
            },
        ),
        (["holes", "Main.lean"], "holes", {"file": "Main.lean", "goals": True}),
        (["holes", "Main.lean", "--no-goals"], "holes", {"file": "Main.lean", "goals": False}),
        (
            ["holes", "Main.lean", "--at", "2:3", "--at", "5:1"],
            "holes",
            {
                "file": "Main.lean",
                "goals": True,
                "at": [{"line": 2, "column": 3}, {"line": 5, "column": 1}],
            },
        ),
        (
            ["check", "Main.lean", "--draft", "--through", "edit", "--file-timeout", "90"],
            "check",
            {"file": "Main.lean", "strict": False, "through": "edit", "timeout": 90},
        ),
        (
            ["check", "Main.lean", "--draft", "--through", "12"],
            "check",
            {"file": "Main.lean", "strict": False, "through": 12},
        ),
        (["declarations", "Main.lean"], "extract_decls", {"file": "Main.lean"}),
        (
            ["declarations", "Main.lean", "--name", "a", "--name", "b"],
            "extract_decls",
            {"file": "Main.lean", "names": ["a", "b"]},
        ),
        (
            [
                *("try-tactics", "Main.lean", "--line", "2", "--column", "3"),
                *("--tactic", "simp", "--tactic-timeout", "500", "--goals"),
            ],
            "try_tactics",
            {
                "file": "Main.lean",
                "line": 2,
                "column": 3,
                "tactics": ["simp"],
                "goals": True,
                "timeout_ms": 500,
            },
        ),
        (
            ["sorry2lemma", "Main.lean", "--max", "3", "--prefix", "goal"],
            "sorry2lemma",
            {
                "file": "Main.lean",
                "max_extractions": 3,
                "strict_final_check": False,
                "name_prefix": "goal",
            },
        ),
        (
            ["have2lemma", "Main.lean", "--max", "2", "--prefix", "step"],
            "have2lemma",
            {"file": "Main.lean", "max_extractions": 2, "name_prefix": "step"},
        ),
        (
            ["simplify-proofs", "Main.lean", "--tactic", "simp", "--min-saving", "4"],
            "simplify_proofs",
            # Without --tactic-timeout, each tactic keeps its own budget.
            {
                "file": "Main.lean",
                "max_simplifications": 16,
                "min_reduction_bytes": 4,
                "tactics": ["simp"],
            },
        ),
        (
            ["repair-proofs", "Main.lean", "--max", "4", "--tactic-timeout", "2000"],
            "repair_proofs",
            {"file": "Main.lean", "timeout_ms": 2000, "max_repairs": 4},
        ),
        (
            ["check-files", "Main.lean", "Other.lean", "--file-timeout", "30"],
            "check_files",
            {"files": ["Main.lean", "Other.lean"], "strict": True, "timeout": 30},
        ),
        (
            ["check-files", "Main.lean", "--draft"],
            "check_files",
            {"files": ["Main.lean"], "strict": False},
        ),
        (
            ["check-files", "Main.lean", "--recheck-libraries"],
            "check_files",
            {"files": ["Main.lean"], "strict": True, "recheck_libraries": True},
        ),
        (
            ["check", "Main.lean", "--recheck-libraries"],
            "check",
            {"file": "Main.lean", "strict": True, "recheck_libraries": True},
        ),
        (
            ["verify-batch", "PROOFS", "--proof-timeout", "20"],
            "verify_batch",
            {"codes": PROOFS, "strict": True, "timeout": 20},
        ),
        (["verify-batch", "PROOFS", "--draft"], "verify_batch", {"codes": PROOFS, "strict": False}),
    ],
)
def test_cli_source_tools_submit_exactly_their_payload(
    tmp_path, monkeypatch, capsys, arguments, kind, payload
):
    from leanwarp_cloud import LeanWarpCloud, cli

    project(tmp_path)
    (tmp_path / "Other.lean").write_text("theorem other : True := trivial\n")
    service = Service()
    monkeypatch.setattr(
        cli,
        "load_client",
        lambda *, interface: LeanWarpCloud(
            TEST_KEY,
            base_url="https://api.example",
            transport=httpx.MockTransport(service.handle),
            interface=interface,
        ),
    )
    assert cli.main(["--project", str(tmp_path), "connect"]) == 0
    jsonl = tmp_path / "proofs.jsonl"
    jsonl.write_text("\n".join(json.dumps(code, ensure_ascii=False) for code in PROOFS) + "\n\n")
    arguments = [str(jsonl) if argument == "PROOFS" else argument for argument in arguments]
    cli.main(["--project", str(tmp_path), *arguments, "--wait", "0"])
    submit = next(request for request in reversed(service.requests) if request.method == "POST")
    body = json.loads(submit.content)
    assert body["kind"] == kind and body["payload"] == payload
    assert "retention" not in body
    assert TEST_KEY not in capsys.readouterr().out
    if kind == "holes":
        # Only check, inspect and try-tactics take a retention.
        cli.main(["--project", str(tmp_path), "check", "Main.lean", "--retention", "short"])
        submit = next(request for request in reversed(service.requests) if request.method == "POST")
        assert json.loads(submit.content)["retention"] == "short"


def _batch_cli(tmp_path, monkeypatch, service):
    from leanwarp_cloud import LeanWarpCloud, cli

    project(tmp_path)
    monkeypatch.setattr(
        cli,
        "load_client",
        lambda *, interface: LeanWarpCloud(
            TEST_KEY,
            base_url="https://api.example",
            transport=httpx.MockTransport(service.handle),
            interface=interface,
        ),
    )
    assert cli.main(["--project", str(tmp_path), "connect"]) == 0
    return cli


def test_cli_verify_batch_reads_proofs_from_standard_input(tmp_path, monkeypatch, capsys):
    import io

    service = Service()
    cli = _batch_cli(tmp_path, monkeypatch, service)
    capsys.readouterr()
    lines = "".join(json.dumps(code, ensure_ascii=False) + "\r\n" for code in PROOFS).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(lines)))
    # Lean refuses every proof: the batch did not pass, and that is a verdict.
    service.result_for = lambda body: {
        "status": "failed",
        "passed": 0,
        "failed": 2,
        "unchecked_packages": 0,
        "timed_out": 0,
        "infrastructure_failures": 0,
        "not_checked": 0,
        "results": [{"status": "error"}, {"status": "error"}],
    }
    assert cli.main(["--project", str(tmp_path), "verify-batch", "-", "--wait", "0"]) == 1
    submit = next(request for request in reversed(service.requests) if request.method == "POST")
    assert json.loads(submit.content)["payload"] == {"codes": PROOFS, "strict": True}
    assert json.loads(capsys.readouterr().out)["success"] is False


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("", "1 to 64 proofs"),
        ("\n".join(json.dumps({"custom_id": f"p{i}", "proof": "p"}) for i in range(65)), "1 to 64"),
        ('{"custom_id": "a", "proof": "p"}\nnot json\n', "line 2"),
        ('{"custom_id": "a"}\n', "line 1"),
        ('{"custom_id": "a", "proof": 1}\n', "line 1"),
        ('["a", "p"]\n', "line 1"),
        ('{"custom_id": "a", "proof": "p", "timeout": 3}\n', "line 1"),
    ],
)
def test_cli_verify_batch_refuses_malformed_jsonl_before_submitting(
    tmp_path, monkeypatch, capsys, content, message
):
    service = Service()
    cli = _batch_cli(tmp_path, monkeypatch, service)
    capsys.readouterr()
    before = len(service.requests)
    jsonl = tmp_path / "proofs.jsonl"
    jsonl.write_text(content)
    assert cli.main(["--project", str(tmp_path), "verify-batch", str(jsonl)]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["error"] == "local_error" and message in report["message"]
    assert not any(
        request.method == "POST" and request.url.path.endswith("/operations")
        for request in service.requests[before:]
    )


def test_cli_verifies_a_file_against_a_challenge(tmp_path, monkeypatch, capsys):
    service = Service()
    cli = _batch_cli(tmp_path, monkeypatch, service)
    (tmp_path / "Challenge.lean").write_text("theorem t : True := sorry\n")
    refused = {**_REFUSED, "line": 7, "failure": {"kind": "axioms", "message": "u uses choice"}}
    service.result_for = lambda body: {
        "status": "rejected",
        "counts": {"targets": 3, "verified": 1, "rejected": 1, "not_checked": 1},
        "targets": [_PROVED, refused, _UNREAD],
        "proved_in_challenge": ["helper"],
    }
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    capsys.readouterr()
    verify = ["--project", str(tmp_path), "verify", "Main.lean"]
    against = [*verify, "--against", "Challenge.lean"]
    named = ["--theorem", "t", "--theorem", "u", "--stop-at-first-rejection"]
    assert cli.main([*against, *named]) == 1
    # What stopping left unchecked is counted, not listed.
    assert capsys.readouterr().out.splitlines() == [
        "Verify target — failed",
        "1 of 3 theorems verified, 1 rejected, 1 not checked",
        "u, line 7 of the challenge  rejected",
        "u uses choice",
        "Proved in the challenge: helper",
    ]
    body = json.loads(next(r.content for r in reversed(service.requests) if r.method == "POST"))
    late = {**_UNREAD, "failure": {"kind": "time_limit", "message": "Out of time."}}
    service.result_for = lambda body: {
        "status": "incomplete",
        "counts": {"targets": 3, "verified": 1, "rejected": 0, "not_checked": 2},
        "targets": [_PROVED, late, late],
    }
    assert cli.main(against) == 4
    assert capsys.readouterr().out.splitlines() == [
        "Verify target — no verdict",
        "1 of 3 theorems verified, 2 not checked",
        "Out of time.",
    ]
    assert body["payload"] == {
        "file": "Main.lean",
        "against": "Challenge.lean",
        "theorems": ["t", "u"],
        "stop_at_first_rejection": True,
        "execution_mode": "reusable",
    }
    assert "Challenge.lean" in service.sources
    sent = len(service.requests)
    for arguments, reason in (
        ([*verify, "--declaration", "t"], "--declaration with --target, or --against"),
        ([*verify, "--declaration", "t", "--target", "True", *named], "apply with --against"),
        ([*against, "--target", "True"], "--against states every theorem itself"),
    ):
        with pytest.raises(SystemExit):
            cli.main(arguments)
        assert reason in capsys.readouterr().out
    assert len(service.requests) == sent


def test_mcp_exposes_apply_and_source_tool_schemas(tmp_path):
    from leanwarp_cloud.mcp_server import create_server

    server = create_server(lambda: None, str(tmp_path))  # type: ignore[arg-type, return-value]

    async def names() -> dict[str, Any]:
        return {tool.name: tool for tool in await server.list_tools()}

    tools = asyncio.run(names())
    assert "apply" in tools
    assert tools["holes"].annotations.readOnlyHint is False
    assert set(tools["check_files"].inputSchema["required"]) == {"files"}
    assert set(tools["verify_batch"].inputSchema["required"]) == {"codes"}
    assert "tactics" in tools["suggest"].inputSchema["properties"]


def test_edits_apply_only_to_the_exact_source_and_promised_result():
    import hashlib

    from leanwarp_cloud.edits import EditError, edited_source

    source = "theorem t : True := by\n  sorry\n"
    start = source.index("sorry")
    edited = source.replace("sorry", "trivial")
    result = {
        "status": "closed",
        "verification": "declaration",
        "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
        "patched_source_sha256": hashlib.sha256(edited.encode()).hexdigest(),
        "patch": {
            "start_utf8_offset": start,
            "end_utf8_offset": start + 5,
            "replacement": "trivial",
        },
    }
    assert edited_source("suggest", result, source) == edited
    for broken, message in (
        ({**result, "source_sha256": "0" * 64}, "changed"),
        ({**result, "patched_source_sha256": "0" * 64}, "checksum"),
        ({**result, "status": "not_closed"}, "closed no hole"),
        # Only a recheck tier this client knows makes a suggestion usable.
        ({**result, "verification": "no_new_errors"}, "closed no hole"),
        ({**result, "patch": {**result["patch"], "end_utf8_offset": 10_000}}, "malformed"),
    ):
        with pytest.raises(EditError, match=message):
            edited_source("suggest", broken, source)
    wide = "theorem t : True := by\n  sorry -- ∀\n"
    split = {
        **result,
        "source_sha256": hashlib.sha256(wide.encode()).hexdigest(),
        "patch": {
            "start_utf8_offset": wide.encode().index("∀".encode()) + 1,
            "end_utf8_offset": wide.encode().index("∀".encode()) + 2,
            "replacement": "",
        },
    }
    with pytest.raises(EditError, match="splits a character"):
        edited_source("suggest", split, wide)
    with pytest.raises(EditError, match="no edit"):
        edited_source("check", result, source)
    with pytest.raises(EditError, match="unchanged"):
        edited_source(
            "sorry2lemma",
            {
                "status": "extracted",
                "source_sha256": result["source_sha256"],
                "source_changed": False,
            },
            source,
        )
    with pytest.raises(EditError, match="changed nothing to apply"):
        edited_source(
            "sorry2lemma",
            {"status": "failed", "source_sha256": result["source_sha256"], "source_changed": True},
            source,
        )


V2 = {"policy": "fixed_target_kernel_check_v2", "candidate_declaration": "t"}
V3 = {**V2, "policy": "fixed_target_kernel_check_v3"}
V4 = {**V2, "policy": "fixed_target_kernel_check_v4"}
_PROVED = {"declaration": "t", "status": "verified", "receipt": V4}
_REFUSED = {"declaration": "u", "status": "rejected", "failure": {"kind": "axioms"}}
_UNREAD = {"declaration": "v", "status": "not_checked", "failure": {"kind": "stopped"}}
# A tactic search that closed nothing, having tried each of its two candidates.
_SEARCH = {
    "status": "not_closed",
    "tried": 2,
    "candidates": 2,
    "rejections": [],
    "timed_out_tactics": [],
    "exhausted": "portfolio",
}
_ERROR = {"severity": "error", "message": "unsolved goals"}


@pytest.mark.parametrize(
    ("kind", "result", "successful", "decided"),
    [
        ("check", {"status": "ok", "diagnostics": []}, True, True),
        ("inspect", {"status": "unavailable"}, False, True),
        ("try_tactics", {"results": []}, True, True),
        ("try_tactics", {"results": [{"tactic": "t", "state": "timed_out"}]}, True, True),
        ("try_tactics", {"results": [{"tactic": "t", "state": "unavailable"}]}, False, False),
        ("try_tactics", {"status": "error", "unavailable": "no hole is there"}, False, False),
        # A partial check never passes; an error in what it covered still refuses.
        ("check", {"status": "partial", "diagnostics": [], "coverage": {}}, False, False),
        ("check", {"status": "partial", "diagnostics": [_ERROR], "coverage": {}}, False, True),
        ("check", {"status": "partial", "diagnostics": [_ERROR]}, False, False),
        ("verify_batch", _batch("failed", ["ok", "rejected", "timeout"]), False, True),
        ("check", {"status": "error", "diagnostics": []}, False, True),
        (
            "check",
            {"status": "rejected", "failure": {"kind": "axioms"}, "diagnostics": []},
            False,
            True,
        ),
        ("check", {"status": "timeout", "failure": {"kind": "timeout"}}, False, False),
        ("check", {"status": "infrastructure_failure"}, False, False),
        ("check", {"status": "not_checked"}, False, False),
        ("verify_target", {"status": "ok", "receipt": V2}, True, True),
        ("verify_target", {"status": "ok", "receipt": V3}, True, True),
        # An ok without the checker's receipt is no evidence either way: not a
        # wrong proof, and not an acceptance.
        ("verify_target", {"status": "ok", "receipt": {"policy": "v1"}}, False, False),
        ("verify_target", {"status": "ok", "receipt": {**V3, "policy": []}}, False, False),
        ("verify_target", {"status": "ok"}, False, False),
        ("verify_target", {"status": "ok", "receipt": {"policy": V2["policy"]}}, False, False),
        ("verify_target", {"status": "ok", "receipt": V4}, False, False),
        # Many theorems: each verified on its own receipt, or one refused.
        ("verify_target", {"status": "ok", "targets": [_PROVED]}, True, True),
        ("verify_target", {"status": "ok", "targets": []}, False, False),
        ("verify_target", {"status": "ok", "receipt": V3, "targets": [_REFUSED]}, False, False),
        ("verify_target", {"status": "ok", "targets": [_PROVED, _UNREAD]}, False, False),
        (
            "verify_target",
            {"status": "ok", "targets": [{**_PROVED, "receipt": V3}]},
            False,
            False,
        ),
        (
            "verify_target",
            {"status": "ok", "targets": [{**_PROVED, "declaration": "u"}]},
            False,
            False,
        ),
        (
            "verify_target",
            {"status": "rejected", "targets": [_PROVED, _REFUSED, _UNREAD]},
            False,
            True,
        ),
        (
            "verify_target",
            {"status": "rejected", "failure": {"kind": "policy"}, "targets": []},
            False,
            True,
        ),
        ("verify_target", {"status": "rejected", "targets": [_UNREAD]}, False, False),
        ("verify_target", {"status": "incomplete", "targets": [_PROVED, _UNREAD]}, False, False),
        # Missing, unknown or malformed results decide nothing.
        ("check", {}, False, False),
        ("check", {"status": "open_goals"}, False, False),
        ("check", {"status": ["ok"]}, False, False),
        ("verify_batch", {"status": "ok"}, False, False),
        # A tool's own answers are decided; a stopped preparation is not.
        ("suggest", {"status": "not_closed", "tried": 1, "rejections": []}, False, True),
        # A search whose every tactic ran out of time learnt nothing of them; one that
        # also saw a tactic fail did.
        ("suggest", _SEARCH | {"tried": 2, "timed_out_tactics": ["a", "b"]}, False, False),
        ("suggest", _SEARCH | {"tried": 2, "timed_out_tactics": ["a"]}, False, True),
        # Over its whole list, one the engine could not try (not in `tried`) counts too.
        ("suggest", _SEARCH | {"tried": 1, "timed_out_tactics": ["a", "b"]}, False, False),
        ("suggest", _SEARCH | {"candidates": 3, "timed_out_tactics": ["a", "b"]}, False, True),
        (
            "suggest",
            _SEARCH | {"timed_out_tactics": ["a", "b"], "rejections": [{"tactic": "c"}]},
            False,
            True,
        ),
        # A listing of a file that does not compile still ran.
        ("holes", {"status": "error", "holes": []}, True, True),
        ("holes", {"status": "error", "error": {"code": "timeout"}}, False, False),
        (
            "verify_target",
            {"status": "rejected", "failure": {"kind": "axioms"}, "diagnostics": []},
            False,
            True,
        ),
        ("verify_target", {"status": "infrastructure_failure"}, False, False),
        ("verify_batch", _batch("ok", ["ok"]), True, True),
        ("verify_batch", _batch("failed", ["error"]), False, True),
        ("verify_batch", _batch("incomplete", ["timeout"]), False, False),
        ("check_files", _batch("incomplete", ["not_checked"]), False, False),
        # Checked over packages not independently checked: a verdict, never a pass,
        # and only with the packages named, and a batch's status following its counts.
        ("check", {"status": "unchecked_packages", "diagnostics": [], **_DEP}, False, True),
        ("check", {"status": "unchecked_packages", "diagnostics": []}, False, False),
        ("check_files", _batch("unchecked_packages", ["ok", "unchecked_packages"]), False, True),
        ("check_files", _batch("ok", ["unchecked_packages"]), False, False),
    ],
)
def test_outcome_tells_a_wrong_proof_from_no_verdict(
    kind: str, result: dict[str, Any], successful: bool, decided: bool
) -> None:
    outcome = _completed(kind, result)
    assert (outcome.successful, outcome.decided) == (successful, decided)
    assert outcome.verified is (kind == "verify_target" and successful)


def test_a_search_that_learnt_nothing_says_how_to_give_its_tactics_longer() -> None:
    result = _SEARCH | {"tried": 2, "timed_out_tactics": ["a", "b"]}
    assert reported(_completed("suggest", result).operation)["hint"].startswith(
        "every tactic tried ran out of its time, so this is no verdict on them"
    )
    decided = _SEARCH | {"tried": 2, "timed_out_tactics": ["a"]}
    assert "hint" not in reported(_completed("suggest", decided).operation)


def test_goals_a_crlf_file_cannot_give_say_how_to_go_on() -> None:
    crlf = {"status": "error", "unavailable": "the source has CRLF line ends"}
    assert reported(_completed("try_tactics", crlf).operation)["hint"] == (
        "goals are not given for a file with CRLF line ends: leave `--goals` out (`goals` "
        "false in MCP and Python), or convert the file to LF line ends"
    )
    other = {"status": "error", "unavailable": "more than one proof hole is at this position"}
    assert "hint" not in reported(_completed("try_tactics", other).operation)


def test_a_source_lean_stopped_reading_is_not_a_wrong_proof() -> None:
    from leanwarp_cloud.cli import _exit_code

    result = {
        "status": "infrastructure_failure",
        "failure": {"kind": "incomplete_reading", "retryable": False, "message": "m"},
        "diagnostics": [],
    }
    assert _exit_code(_completed("check", result).operation) == 4


def test_a_verify_batch_target_reaches_the_service(tmp_path, monkeypatch, capsys):
    import io

    service = Service()
    cli = _batch_cli(tmp_path, monkeypatch, service)
    target = {"context": "import Mathlib", "statement": "2 + 2 = 4", "declaration": "t"}
    bound = {"custom_id": "p1", "proof": "theorem t : 2 + 2 = 4 := rfl", "target": target}
    monkeypatch.setattr(
        sys, "stdin", io.TextIOWrapper(io.BytesIO((json.dumps(bound) + "\n").encode()))
    )
    cli.main(["--project", str(tmp_path), "verify-batch", "-", "--wait", "0"])
    submit = next(request for request in reversed(service.requests) if request.method == "POST")
    assert json.loads(submit.content)["payload"]["codes"] == [bound]


@pytest.mark.parametrize(
    ("trials", "expected"),
    [
        ([], (False, False, 4)),
        ([{"tactic": "simp", "outcome": "open_proof_state"}], (True, True, 0)),
    ],
)
def test_tactic_verdict_when_the_budget_skips_candidates(
    trials: list[dict[str, str]], expected: tuple[bool, bool, int]
) -> None:
    from leanwarp_cloud.outcome import judge_result

    result = {
        "results": trials,
        "skipped": [{"tactic": "omega", "reason": "operation_budget_exhausted"}],
    }
    judgement = judge_result("try_tactics", result)
    assert (judgement.success, judgement.decided, judgement.exit_code) == expected


@pytest.mark.parametrize(
    ("kind", "result"),
    [
        ("holes", {"status": "ok"}),
        ("holes", {"status": "ok", "holes": "none"}),
        ("suggest", {"status": "closed", "verification": "partial", "patch": {}}),
        ("suggest", {"status": "closed", "verification": "strict", "patch": "p"}),
        ("suggest", {"status": "not_closed", "tried": True, "rejections": []}),
        ("sorry2lemma", {"status": "extracted"}),
        ("sorry2lemma", {"status": "failed", "targets": []}),
        ("inspect", {"status": "available"}),
        ("check", {"status": "ok"}),
        ("check", {"status": "error"}),
        ("check", {"status": "error", "error": {"code": "timeout"}}),
        ("check", {"status": "rejected", "diagnostics": []}),
        ("verify_target", {"status": "rejected", "failure": {}, "diagnostics": []}),
        ("verify_target", {"status": "ok", "targets": ["t"]}),
        # Batches: integer counters that partition the results.
        ("check_files", {**_batch("ok", ["ok"]), "failed": False}),
        ("check_files", {**_batch("ok", ["ok"]), "passed": True}),
        ("check_files", {**_batch("ok", ["ok"]), "passed": 2}),
        ("check_files", {**_batch("failed", ["error"]), "failed": 1.0}),
        ("check_files", {**_batch("ok", ["ok"]), "results": "all"}),
        ("check_files", {**_batch("ok", ["ok"]), "results": [{"status": "error"}]}),
        ("check_files", {**_batch("ok", ["ok"]), "results": [1]}),
        ("verify_batch", {k: v for k, v in _batch("ok", ["ok"]).items() if k != "timed_out"}),
    ],
)
def test_a_result_without_its_kinds_fields_is_undecided(kind: str, result: dict[str, Any]) -> None:
    from leanwarp_cloud.outcome import judge_result

    judgement = judge_result(kind, result)
    assert (judgement.success, judgement.decided, judgement.exit_code) == (False, False, 4)


# All four rewrite kinds share the timeout rule, including omitted targets.
@pytest.mark.parametrize(
    ("kind", "result", "expected"),
    [
        (
            "sorry2lemma",
            {"status": "failed", "targets": [], "timed_out": "file"},
            (False, False, 4),
        ),
        (
            "repair_proofs",
            {"status": "failed", "targets": [], "operation_timed_out": True},
            (False, False, 4),
        ),
        # Every target listed but none reached, as in a long file whose time ran out.
        (
            "have2lemma",
            {
                "status": "failed",
                "targets": [{"status": "skipped"}] * 2,
                "targets_omitted": 56,
                "operation_timed_out": True,
            },
            (False, False, 4),
        ),
        (
            "sorry2lemma",
            {"status": "failed", "targets": [{"status": "failed"}], "operation_timed_out": True},
            (False, True, 1),
        ),
        (
            "simplify_proofs",
            {
                "status": "failed",
                "targets": [{"status": "failed"}, {"status": "skipped"}],
                "operation_timed_out": True,
            },
            (False, True, 1),
        ),
        (
            "have2lemma",
            {"status": "failed", "targets": [], "targets_omitted": 2, "operation_timed_out": True},
            (False, False, 4),
        ),
        (
            "simplify_proofs",
            {"status": "failed", "targets": [], "operation_timed_out": False},
            (False, True, 1),
        ),
        (
            "repair_proofs",
            {"status": "no_targets", "targets": [], "operation_timed_out": False},
            (True, True, 0),
        ),
    ],
)
def test_a_rewrite_is_no_answer_only_when_its_time_ran_out_before_any_target(
    kind: str, result: dict[str, Any], expected: tuple[bool, bool, int]
) -> None:
    from leanwarp_cloud.outcome import judge_result

    judgement = judge_result(kind, {**result, "source_changed": False})
    assert (judgement.success, judgement.decided, judgement.exit_code) == expected


def test_mcp_connect_returns_while_the_build_goes_on_answering(tmp_path, monkeypatch):
    from leanwarp_cloud import client as client_module
    from leanwarp_cloud import mcp_server
    from leanwarp_cloud.mcp_server import create_server
    from leanwarp_cloud.mcp_stdio import WORK

    from .test_environment_compatibility import api, lake_project

    project = lake_project(tmp_path)
    (project / ".leanwarpread").write_text("..\n")
    (tmp_path / "config.json").write_text("{}")
    # A host that stops waiting long before the build ends; polls come quickly.
    monkeypatch.setattr(mcp_server, "CONNECT_WAIT_SECONDS", 0.5)
    sleep = client_module.time.sleep
    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: sleep(min(seconds, 0.02)))
    # Notes the upload carries stay on the answer while the build goes on.
    inputs = client_module.project_inputs
    monkeypatch.setattr(
        client_module,
        "project_inputs",
        lambda *args, **kwargs: replace(inputs(*args, **kwargs), notes=("pinned unlike",)),
    )
    with api() as (service, cloud):
        ready = service.environment
        asking = {**ready, "state": "building", "phase": "compiling",
                  "input_requests": ["../config.json"], "input_token": "c" * 64}  # fmt: skip
        answered: list[dict] = []

        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/inputs"):
                answered.append(json.loads(request.content))
                service.environment = {**asking, "input_requests": []}
                return httpx.Response(202, json=service.environment)
            return service.handle(request)

        service.environment = asking
        cloud._client._transport = httpx.MockTransport(handle)
        server = create_server(cloud, str(project))

        async def call(tool: str, arguments: dict | None = None) -> dict:
            result = await asyncio.wait_for(server.call_tool(tool, arguments or {}), timeout=10)
            return json.loads(result[0][0].text) if isinstance(result, tuple) else result

        async def exercise() -> None:
            # The limit runs from the call's start, a slow thread start included.
            start = mcp_server.threading.Thread.start

            def slow(thread: Any) -> None:
                sleep(0.5)
                start(thread)

            monkeypatch.setattr(mcp_server.threading.Thread, "start", slow)
            begun = time.monotonic()
            first = await call("connect")
            assert time.monotonic() - begun < 0.85
            # The job counts as work from the start, before its thread runs.
            assert not WORK.close()
            monkeypatch.setattr(mcp_server.threading.Thread, "start", start)
            assert first["state"] == "building"
            # The build's read is still answered after the call returned.
            for _ in range(200):
                if answered:
                    break
                await asyncio.sleep(0.02)
            assert answered and answered[0]["answers"]["../config.json"]["kind"] == "file"
            assert (await call("doctor"))["connect"]["phase"] == "compiling"
            # A call asking for something else is refused while one connect runs, a
            # zero cap included.
            for other in ({"workspace_id": "other"}, {"max_spend_microusd": 0}):
                with pytest.raises(Exception, match="in progress"):
                    await call("connect", other)
            # Waiting holds no worker thread: many callers each return within the limit.
            begun = time.monotonic()
            waited = await asyncio.gather(*(call("connect") for _ in range(45)))
            assert all(item["state"] == "building" for item in waited)
            assert waited[0]["notes"] == ["pinned unlike"]
            assert "build=false" in waited[0]["build_example"]
            assert time.monotonic() - begun < 0.9
            # A caller cancelled while it waits claims nothing.
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(server.call_tool("connect", {}), timeout=0.1)
            # Two calls join the same exchange while it runs; when it finishes, its
            # outcome is reported to exactly one of them.

            async def ready_soon() -> None:
                await asyncio.sleep(0.1)
                service.environment = ready

            first, second, _ = await asyncio.gather(call("connect"), call("connect"), ready_soon())
            outcomes = sorted([first, second], key=lambda item: "workspace_id" not in item)
            assert outcomes[0]["workspace_id"] == "w" and outcomes[0]["notes"] == ["pinned unlike"]
            assert "build_example" not in outcomes[0]
            assert outcomes[1]["state"] == "reported" and "doctor" in outcomes[1]["message"]
            # A finished outcome nobody has claimed still holds off a switch.
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(server.call_tool("connect", {}), timeout=0.001)
            for _ in range(200):
                if (await call("doctor")).get("connect", {}).get("state") == "finished":
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("the connect never finished")
            assert not WORK.close()
            assert (await call("connect"))["workspace_id"] == "w"
            assert WORK.close()
            WORK.reopen()

        asyncio.run(exercise())
    assert service.workspace_count == 1
