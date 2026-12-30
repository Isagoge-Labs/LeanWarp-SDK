"""MCP tools are safe to call in parallel and cheap to read."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from leanwarp_cloud import LeanWarpCloud
from leanwarp_cloud.compact import compact
from leanwarp_cloud.mcp_server import create_server
from leanwarp_cloud.mcp_stdio import WORK

from .test_session import Service


@pytest.fixture
def served(tmp_path: Path):
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.26.0\n")
    (tmp_path / "lake-manifest.json").write_text('{"version":"1.1.0","packages":[]}')
    (tmp_path / "Main.lean").write_text("theorem candidate : True := by trivial\n")
    service = Service()
    with LeanWarpCloud(
        "secret",
        base_url="https://api.example",
        retries=0,
        # Looked up on each request, so a test can replace the service's handler.
        transport=httpx.MockTransport(lambda request: service.handle(request)),
        interface="mcp",
    ) as cloud:
        yield service, create_server(cloud, str(tmp_path))


def call(server: Any, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        content, _ = await server.call_tool(name, arguments or {})
        return json.loads(content[0].text)

    return asyncio.run(run())


def test_parallel_tool_calls_take_turns_instead_of_failing(served):
    _, server = served
    call(server, "connect")

    async def together() -> list[Any]:
        calls = [
            server.call_tool("check", {"file": "Main.lean"}),
            server.call_tool("status", {}),
            server.call_tool("files", {"dependencies": True}),
            server.call_tool("status", {}),
        ]
        results = await asyncio.gather(*calls, return_exceptions=True)
        # `wait` without an id waits on the latest operation; in parallel with the
        # submission that may not exist yet, so it is called once one does.
        results.append(await server.call_tool("wait", {"timeout": 5}))
        return results

    results = asyncio.run(together())
    failures = [result for result in results if isinstance(result, BaseException)]
    assert failures == []
    # A project without path dependencies sends none of their files.
    assert json.loads(results[2][0][0].text)["dependencies"] == []


def test_a_cancelled_tool_call_leaves_the_connection_usable(served):
    import threading

    import anyio
    from mcp import types
    from mcp.shared.exceptions import McpError
    from mcp.shared.memory import create_connected_server_and_client_session

    service, server = served
    entered, release = threading.Event(), threading.Event()
    handle = service.handle

    def held(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/versions") and not release.is_set():
            entered.set()
            release.wait(5)
        return handle(request)

    service.handle = held
    cancelled = types.CancelledNotification(
        params=types.CancelledNotificationParams(requestId=1)  # after initialize, 0
    )

    async def run() -> types.CallToolResult:
        async with create_connected_server_and_client_session(server) as client:
            async with anyio.create_task_group() as calls:

                async def first() -> None:
                    with pytest.raises(McpError, match="cancelled"):
                        await client.call_tool("versions", {})

                calls.start_soon(first)
                await anyio.to_thread.run_sync(entered.wait, 5)
                await client.send_notification(types.ClientNotification(cancelled))
                await anyio.sleep(0.1)
                # Answered, but its thread still runs: the server must not switch releases.
                assert not WORK.close()
                # The shielded thread finishes after MCP has answered the cancellation.
                release.set()
            with anyio.fail_after(5):
                return await client.call_tool("versions", {})

    following = asyncio.run(run())
    assert not following.isError and "toolchains" in following.content[0].text


def test_set_budget_accepts_only_integer_amounts_or_explicit_null(served):
    from mcp.server.fastmcp.exceptions import ToolError

    service, server = served
    call(server, "connect")
    before = len(service.requests)
    for amount in (True, False, 1.5, "25", -1, 10**12 + 1):
        with pytest.raises(ToolError):
            call(server, "set_budget", {"limit_microusd": amount})
    assert len(service.requests) == before
    call(server, "set_budget", {"limit_microusd": 0})
    assert (
        call(server, "set_budget", {"limit_microusd": None})["workspace"]["limit_microusd"] is None
    )

    handle = service.handle

    def committed(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path.endswith("/budget"):
            refusal = {
                "code": "limit_below_committed",
                "message": "Low",
                "minimum_microusd": "400003",
            }
            return httpx.Response(409, json={"error": refusal})
        return handle(request)

    service.handle = committed
    with pytest.raises(ToolError, match="minimum_microusd=400003"):
        call(server, "set_budget", {"limit_microusd": 42})


def test_budget_tools_read_and_set_a_task_limit_and_a_money_stop_names_its_limit(served):
    from mcp.server.fastmcp.exceptions import ToolError

    service, server = served
    assert call(server, "budget")["workspace"] is None
    call(server, "connect")
    shown = call(server, "set_budget", {"limit_microusd": 2_000_000})
    assert (shown["workspace"]["limit_microusd"], shown["workspace"]["editable_by"]) == (
        2_000_000,
        "agent",
    )
    assert call(server, "budget")["workspace"]["limit_microusd"] == 2_000_000
    handle = service.handle

    def stopped(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/run"):
            refusal = {"code": "leanwarp_budget_exceeded", "scope": "account", "message": "m"}
            return httpx.Response(402, json={"error": refusal})
        return handle(request)

    service.handle = stopped  # type: ignore[method-assign]
    service.account_available = 50_000
    with pytest.raises(ToolError, match=r"scope account\): m Keep finished results") as raised:
        call(server, "check", {"file": "Main.lean"})
    assert "only the account owner raises the shared limit" in str(raised.value)
    # By how much: what the shared limit has available now, read after the refusal.
    assert str(raised.value).endswith(
        "As of 2026-12-14T00:00:00Z, $0.05 is available under the shared limit."
    )

    # A history page reads no budget per row, a money-stopped one included.
    row = {"operation_id": "o", "workspace_id": "w", "state": "failed", "revision": 1}
    row.update(error_code="leanwarp_budget_exceeded", error_scope="account")

    def history(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/operations") and request.method == "GET":
            return httpx.Response(200, json={"operations": [row], "next_cursor": None})
        if request.url.path.endswith("/operations/o"):
            return httpx.Response(200, json=row)
        return handle(request)

    service.handle = history  # type: ignore[method-assign]
    before = len(service.requests)
    page = call(server, "history", {"workspace_id": "w"})
    assert page["operations"][0]["money_stop"]["limit"] == "account"
    assert not [r for r in service.requests[before:] if r.url.path.endswith("/budget")]
    # `status` of that one operation says what is available now.
    stored = call(server, "status", {"operation_id": "o"})["operation"]
    assert stored["money_stop"]["now"]["available_microusd"] == "50000"


def test_a_build_money_stop_and_an_sdk_error_start_with_their_code():
    from leanwarp_cloud.errors import EnvironmentBuildError, SessionError, UsageError
    from leanwarp_cloud.mcp_server import _safe_tool
    from mcp.server.fastmcp.exceptions import ToolError

    def build() -> dict[str, Any]:
        error = {"code": "budget_exceeded", "action": "retry", "message": "m"}
        raise EnvironmentBuildError({"state": "failed", "error": error})

    def priced(stop: dict[str, Any]) -> dict[str, Any]:
        return {**stop, "now": {"summary": "As of then, $0.05 is available."}}

    with pytest.raises(ToolError) as raised:
        asyncio.run(_safe_tool(build, priced=priced)())
    shown = str(raised.value)
    assert shown.startswith("budget_exceeded (scope account): the environment is failed")
    assert "only the account owner raises the shared limit" in shown
    assert shown.endswith("As of then, $0.05 is available.")

    # The SDK's own refusals start with their code, as the service's do; one without a
    # code of its own reads as it is.
    def refused(error: Exception) -> str:
        def tool() -> dict[str, Any]:
            raise error

        with pytest.raises(ToolError) as raised:
            asyncio.run(_safe_tool(tool)())
        return str(raised.value)

    running = SessionError("the previous operation is still running", code="operation_running")
    assert refused(running) == "operation_running: the previous operation is still running"
    assert refused(UsageError("a line is from 1")) == "a line is from 1"

    # What the session warned of before the error follows its message.
    def kept() -> dict[str, Any]:
        raise running

    with pytest.raises(ToolError) as raised:
        asyncio.run(_safe_tool(kept, told=lambda: ["Kept the replaced workspace w."])())
    assert str(raised.value).endswith("still running; Kept the replaced workspace w.")


def test_a_session_warning_reaches_the_next_result_once(served, tmp_path, monkeypatch):
    _, server = served
    note = "1 file(s) read a data file LeanWarp does not upload (Main.lean)"
    monkeypatch.setattr("leanwarp_cloud.session.project_data_note", lambda sources: note)
    monkeypatch.setattr("leanwarp_cloud.session.data_file_note", lambda readers: note)
    # Connect's own note carries it, so its notices do not repeat it.
    connected = call(server, "connect")
    assert note in connected["note"] and "notices" not in connected
    (tmp_path / "Main.lean").write_text("theorem candidate : True := trivial\n")
    assert call(server, "check", {"file": "Main.lean"})["notices"] == [note]
    assert "notices" not in call(server, "status")


OPERATION_TOOLS = {
    "check": {"file": "Main.lean"},
    "inspect": {"file": "Main.lean", "line": 1, "column": 30},
    "try_tactics": {"file": "Main.lean", "line": 1, "column": 30, "tactics": ["simp"]},
    "verify_target": {
        "file": "Main.lean",
        "candidate_declaration": "candidate",
        "target_statement": "True",
    },
    "suggest": {"file": "Main.lean", "line": 1, "column": 30},
    "holes": {"file": "Main.lean"},
    "proof_states": {"file": "Main.lean"},
    "extract_decls": {"file": "Main.lean"},
    "sorry2lemma": {"file": "Main.lean"},
    "have2lemma": {"file": "Main.lean"},
    "simplify_proofs": {"file": "Main.lean"},
    "repair_proofs": {"file": "Main.lean", "tactics": ["simp"]},
    "check_files": {"files": ["Main.lean"]},
    "verify_batch": {"codes": [{"custom_id": "a", "proof": "example : True := trivial"}]},
}


@pytest.mark.parametrize("tool", sorted(OPERATION_TOOLS))
def test_every_operation_tool_returns_its_operation_id(served, tool):
    service, server = served
    call(server, "connect")
    result = call(server, tool, OPERATION_TOOLS[tool])
    assert result["operation_id"] == service.operation["operation_id"]
    assert "success" in result and result["kind"] == tool
    if tool in {"check", "inspect", "try_tactics"}:
        call(server, tool, {**OPERATION_TOOLS[tool], "retention": "short"})
        sent = next(request for request in reversed(service.requests) if request.method == "POST")
        assert json.loads(sent.content)["retention"] == "short"
    # An option is sent only when set.
    option = {
        "check": {"through": "edit", "timeout": 90, "recheck_libraries": True},
        "check_files": {"recheck_libraries": True},
        "verify_batch": {"recheck_libraries": True},
        "try_tactics": {"timeout_ms": 500, "goals": True},
        "holes": {"at": [{"line": 1, "column": 30}]},
        "extract_decls": {"names": ["a"]},
        "verify_target": {
            "targets": [{"declaration": "a", "statement": "True"}],
            "against": "Main.lean",
            "theorems": ["a"],
            "stop_at_first_rejection": True,
        },
    }.get(tool)
    if option:
        call(server, tool, {**OPERATION_TOOLS[tool], **option})
        posted = (json.loads(r.content) for r in service.requests if r.method == "POST")
        sent = [body["payload"] for body in posted if "payload" in body]
        assert not option.keys() & sent[0].keys() and sent[-1] == {**sent[0], **option}
    if tool == "verify_target":
        # The operation's limit, too, is sent only when set.
        call(server, tool, {**OPERATION_TOOLS[tool], "execution_timeout": 1800})
        posted = [json.loads(r.content) for r in service.requests if r.method == "POST"]
        runs = [body for body in posted if "payload" in body]
        assert "timeout_seconds" not in runs[0] and runs[-1]["timeout_seconds"] == 1800


def test_wait_status_and_cancel_accept_an_operation_id(served, tmp_path):
    service, server = served
    call(server, "connect")
    (tmp_path / "Main.lean").write_text("theorem t : True := by simp\n")
    service.lose = "/run"
    # Unheld: a held submission's lost response is resent at once without its hold.
    with pytest.raises(Exception, match="transport_error"):
        call(server, "check", {"file": "Main.lean", "wait_seconds": 0})
    lost = service.operation["operation_id"]
    runs = [r for r in service.requests if r.url.path.endswith("/run")]
    # A named wait only reads that operation; an unnamed one first resends the saved run.
    assert call(server, "wait", {"operation_id": lost})["operation_id"] == lost
    assert [r for r in service.requests if r.url.path.endswith("/run")] == runs
    assert call(server, "wait")["operation_id"] == lost
    assert len([r for r in service.requests if r.url.path.endswith("/run")]) == len(runs) + 1
    first = call(server, "check", {"file": "Main.lean"})["operation_id"]
    second = call(server, "holes", {"file": "Main.lean"})["operation_id"]
    assert first != second
    service.operation = {**service.operation, "operation_id": first, "kind": "check"}
    assert call(server, "wait", {"operation_id": first})["operation_id"] == first
    assert call(server, "status", {"operation_id": first})["operation"]["operation_id"] == first
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    for name in ("wait", "status", "cancel"):
        assert "operation_id" in tools[name].inputSchema["properties"]
        assert "operation_id" not in tools[name].inputSchema.get("required", [])
    assert tools["wait"].annotations.readOnlyHint is False
    assert tools["wait"].annotations.destructiveHint is True


def test_recover_returns_the_full_operation_on_request(served, tmp_path):
    service, server = served
    service.result_for = noisy
    call(server, "connect")
    for detail, expect_full in (("full", True), ("compact", False)):
        (tmp_path / "Main.lean").write_text(f"theorem t : True := by {detail}\n")
        service.lose = "/run"
        with pytest.raises(Exception, match=r"transport_error.*leanwarp recover.*leanwarp wait"):
            call(server, "check", {"file": "Main.lean", "wait_seconds": 0})
        status = call(server, "status")
        assert status["pending_request"] == "check" and "operation" not in status
        recovered = call(server, "recover", {"detail": detail})
        assert ("omitted" not in recovered) is expect_full
        if expect_full:
            assert len(recovered["result"]["result"]["diagnostics"]) == 302


def test_cancel_returns_the_full_operation_on_request(served):
    service, server = served
    service.result_for = noisy
    call(server, "connect")
    call(server, "check", {"file": "Main.lean"})
    handle = service.handle

    def cancelling(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json=service.operation)
        return handle(request)

    service.handle = cancelling  # type: ignore[method-assign]
    assert len(call(server, "cancel", {"detail": "full"})["result"]["result"]["diagnostics"]) == 302
    assert "omitted" in call(server, "cancel")


def test_status_never_embeds_a_result(served):
    service, server = served
    service.result_for = lambda body: {"status": "error", "diagnostics": [{"severity": "error"}]}
    call(server, "connect")
    call(server, "check", {"file": "Main.lean"})
    status = call(server, "status")
    assert set(status["operation"]) <= {
        "success",
        "decided",
        "operation_id",
        "kind",
        "state",
        "revision",
        "base_sha256",
        "error_code",
        "error_message",
    }
    assert status["operation"]["success"] is False


def test_no_description_is_longer_than_mcp_clients_show(served):
    """Claude Code cuts a server's instructions and each tool's description at 2,048."""
    _, server = served
    texts = {tool.name: tool.description for tool in asyncio.run(server.list_tools())}
    texts["instructions"] = server.instructions
    assert {name: len(text) for name, text in texts.items() if len(text) > 2048} == {}


def test_wait_is_capped_for_mcp_clients(served):
    _, server = served
    call(server, "connect")
    call(server, "check", {"file": "Main.lean"})
    with pytest.raises(Exception, match="at most 40 seconds"):
        call(server, "wait", {"timeout": 41})


def test_wait_returns_a_running_operation_instead_of_failing(served):
    service, server = served
    call(server, "connect")
    service.pending_polls = 1_000
    submitted = call(server, "check", {"file": "Main.lean", "wait_seconds": 0})
    waited = call(server, "wait", {"timeout": 0.2})
    assert waited["success"] is None and waited["operation_id"] == submitted["operation_id"]


def noisy(body: dict[str, Any]) -> dict[str, Any]:
    warnings = [{"severity": "warning", "message": "unused variable " * 40}] * 300
    errors = [{"severity": "error", "message": f"type mismatch {n}"} for n in range(2)]
    return {"status": "error", "diagnostics": warnings + errors}


def test_results_are_compact_by_default_and_full_on_request(served):
    service, server = served
    service.result_for = noisy
    call(server, "connect")
    short = call(server, "check", {"file": "Main.lean"})
    assert len(json.dumps(short)) <= 16 * 1024
    diagnostics = short["result"]["diagnostics"]
    assert [item["severity"] for item in diagnostics[:2]] == ["error", "error"]
    assert short["counts"] == {"warning": 300, "error": 2}
    assert short["omitted"]["result.diagnostics"] == 302 - len(diagnostics)
    assert short["operation_id"] and short["success"] is False
    full = call(server, "wait", {"detail": "full"})
    assert len(full["result"]["result"]["diagnostics"]) == 302
    goals = [
        {"target": "∀ x, x = x", "hypotheses": ["h : β"] * 25},
        {"target": "β", "hypotheses": []},
    ]
    result = {
        "status": "metadata_only",
        "goal_status": "available",
        "goal_contexts": goals,
        "selected_tactic": {"states": [{"side": "before", "source_range": None}]},
    }
    service.result_for = lambda _: result
    inspect = {"file": "Main.lean", "line": 1, "column": 1}
    assert call(server, "inspect", inspect)["result"] == result
    goals[1]["target"] = "β" * 9000
    hidden = call(server, "inspect", inspect)
    assert (
        hidden["success"]
        and "result" not in hidden
        and hidden["omitted"]["result.goal_contexts"] == 2
    )
    assert call(server, "wait", {"detail": "full"})["result"]["result"] == result


def operation(result: dict[str, Any], kind: str = "check") -> dict[str, Any]:
    return {
        "success": False,
        "operation_id": "o",
        "kind": kind,
        "state": "completed",
        "revision": 1,
        "workspace_id": "w",
        "result": {"operation_id": "o", "revision": 1, "generation": 1, "result": result},
        "timing": {"run_ms": 5},
    }


def test_simplification_summary_explains_unchanged_and_keeps_failed_attempts(served):
    service, server = served
    call(server, "connect")
    result = {
        "status": "unchanged",
        "source_changed": False,
        "failed": 1,
        "targets": [{"status": "failed"}],
    }
    service.result_for = lambda _: result
    shown = call(server, "simplify_proofs", {"file": "Main.lean"})
    assert "no shorter proof" in shown["hint"] and shown["result"] == result
    assert "no shorter proof" in call(server, "status")["operation"]["hint"]
    full = call(server, "wait", {"detail": "full"})
    assert "hint" not in full and full["result"]["result"] == result
    result.update(failed=0, skipped=1, targets=[{"status": "skipped"}])
    skipped = call(server, "simplify_proofs", {"file": "Main.lean"})["hint"]
    assert "skipped" in skipped and "no shorter proof" not in skipped
    result["operation_timed_out"] = True
    timed_out = call(server, "simplify_proofs", {"file": "Main.lean"})["hint"]
    assert "time limit" in timed_out and "no shorter proof" not in timed_out
    # Failed with every target skipped: the time ran out before any was tried.
    result["status"] = "failed"
    failed = call(server, "simplify_proofs", {"file": "Main.lean"})
    assert failed["decided"] is False and "no shorter proof" not in failed["hint"]
    assert "--execution-timeout" in failed["hint"]


def test_display_sorts_declarations_before_shortening_without_changing_the_receipt(served):
    service, server = served
    call(server, "connect")
    rows = [
        {"name": str(n), "start_line": n, "start_column": 1, "end_line": n, "end_column": 8}
        for n in range(25, 0, -1)
    ]
    rows.extend([{**rows[-1], "name": "mk", "end_column": 4}, {"name": "unknown"}])
    service.result_for = lambda _: {"status": "ok", "declarations": rows}
    short = call(server, "extract_decls", {"file": "Main.lean"})
    assert [row["name"] for row in short["result"]["declarations"][:3]] == ["mk", "1", "2"]
    full = call(server, "wait", {"detail": "full"})["result"]["result"]["declarations"]
    assert full[-1]["name"] == "unknown" and full[0]["name"] == "mk"
    assert rows[0]["name"] == "25"


def test_named_declarations_come_whole_or_say_what_was_cut():
    used = [{"name": f"D{n}", "roles": ["type", "value"]} for n in range(30)]
    audit = {"declaration": "a", "status": "ok", "axioms": [f"ax{n}" for n in range(9)]}
    result = {
        "status": "ok",
        "declarations": [{"name": "a", "dependency_evidence": used}],
        "axiom_audits": [audit],
    }
    assert compact(operation(result, "extract_decls"))["result"] == result
    result["declarations"][0]["type"] = "T" * 16_384
    shown = compact(operation(result, "extract_decls"))
    (declaration,) = shown["result"]["declarations"]
    assert declaration["dependency_evidence"] == used[:5]
    assert shown["omitted"]["result.declarations[].dependency_evidence"] == 25
    assert shown["result"]["axiom_audits"] == [audit]


def test_a_shortened_batch_keeps_its_failing_entries():
    results = [{"file": f"F{n}.lean", "status": "ok", "diagnostics": []} for n in range(64)]
    results[40] = {"file": "F40.lean", "status": "error", "diagnostics": [{"severity": "error"}]}
    shown = compact(operation({"status": "failed", "passed": 63, "failed": 1, "results": results}))
    assert shown["result"]["results"][0]["file"] == "F40.lean"
    assert shown["result"]["failed"] == 1 and shown["omitted"]["result.results"] == 44


def test_a_shortened_trial_list_keeps_the_tactic_that_closed_the_goal():
    trials = [{"tactic": f"t{n}", "outcome": "tactic_error"} for n in range(31)]
    trials.append({"tactic": "omega", "outcome": "closed_proof"})
    shown = compact(operation({"results": trials}, "try_tactics"))
    assert shown["result"]["results"][0]["tactic"] == "omega"
    # With goals, a row that fits comes whole: a goal without its hypotheses misleads.
    goal = {"target": "p", "hypotheses": [f"h{n} : p" for n in range(12)]}
    holes = {"holes": [{"goals": [goal]}], "status": "ok"}
    assert compact(operation(holes, "holes"))["result"] == holes
    left = {"tactic": "constructor", "state": "open", "goals": [goal] * 6, "goal_count": 6}
    answer = {"hole": {"goals": [goal]}, "results": [left], "coverage": {"through_line": 3}}
    assert compact(operation(answer, "try_tactics"))["result"] == answer
    ran = [{"tactic": f"t{n}", "state": "failed", "diagnostics": ["x" * 900]} for n in range(31)]
    shown = compact(operation({**answer, "results": [*ran, left]}, "try_tactics"))["result"]
    assert shown["results"][0]["tactic"] == "constructor" and shown["coverage"]["through_line"] == 3

    # A rewrite's attempts: more time may help the ones that ran out of it.
    attempts = [{"tactic": f"t{n}", "status": "error", "timeout_ms": 500} for n in range(15)]
    attempts[0]["diagnostic"] = {"message": "simp made no progress"}
    failed = {"status": "failed", "targets": [{"status": "failed", "attempts": attempts}]}
    shown = compact(operation(failed, "simplify_proofs"))
    assert shown["result"]["targets"][0]["attempts"] == attempts[:1]
    assert shown["omitted"]["result.targets[].attempts"] == 14

    attempts.append(
        {"tactic": "grind", "status": "timeout", "timeout_ms": 500, "timed_out": "declaration"}
    )
    attempts.append({"tactic": "simp", "status": "ok", "timeout_ms": 500})
    result = {"status": "ok", "targets": [{"status": "repaired", "attempts": attempts}]}
    raw = operation(result, "repair_proofs")
    shown = compact(raw)
    (target,) = shown["result"]["targets"]
    assert target["attempts"] == attempts[-2:]
    assert shown["omitted"]["result.targets[].attempts"] == 15
    assert len(raw["result"]["result"]["targets"][0]["attempts"]) == 17


def test_a_verification_of_many_theorems_shows_what_failed_before_any_receipt():
    proved = [
        {
            "declaration": f"t{n}",
            "status": "verified",
            "statement": "p",
            "receipt": {"r": "x" * 900},
        }
        for n in range(200)
    ]
    refused = {"declaration": "u", "status": "rejected", "failure": {"kind": "axioms"}}
    counts = {"targets": 201, "verified": 200, "rejected": 1, "not_checked": 0}
    result = {"status": "rejected", "counts": counts, "targets": [*proved, refused]}
    shown = compact(operation(result, "verify_target"))
    assert shown["result"]["targets"][0] == refused and shown["result"]["counts"] == counts
    assert "receipt" not in shown["result"]["targets"][1]
    assert shown["omitted"]["result.targets[].receipt"] == 200


def test_short_results_are_unchanged_but_for_the_envelope():
    result = {"status": "ok", "strict": False, "diagnostics": [], "cached": True}
    assert compact(operation(result)) == {
        "success": False,
        "operation_id": "o",
        "kind": "check",
        "state": "completed",
        "revision": 1,
        "result": result,
    }


def test_a_result_too_large_for_any_shortening_keeps_its_scalars():
    result = {"status": "ok", **{f"field{n}": {"text": "x" * 500} for n in range(500)}}
    shown = compact(operation(result))
    assert shown["result"] == {"status": "ok"}
    assert len(shown["omitted"]) == 500
    assert len(json.dumps(shown)) <= 16 * 1024
    # The budget is UTF-8 bytes: 27 symbol-heavy goals fit in characters only.
    holes = [{"goals": ["∀∃→≤∧" * 110] * 3} for _ in range(9)]
    shown = compact(operation({"status": "ok", "holes": holes}))
    assert len(shown["result"]["holes"]) == 3
    assert len(json.dumps(shown, ensure_ascii=False).encode()) <= 16 * 1024


def test_a_result_too_large_for_any_shortening_keeps_its_failure():
    # A non-verdict must never read as a verdict, however much is cut.
    failure = {"kind": "internal", "retryable": True, "message": "Retry it."}
    coverage = {"complete": False, "through_line": 9}
    for kept in (
        {"status": "infrastructure_failure", "failure": failure},
        {"status": "partial", "coverage": coverage},
    ):
        cut = {f"field{n}": {"text": "x" * 500} for n in range(500)}
        assert compact(operation({**kept, **cut}))["result"] == kept


def test_the_compact_form_says_whether_the_work_was_decided():
    from leanwarp_cloud.outcome import reported

    undecided = reported(operation({"status": "timeout", "failure": {"kind": "timeout"}}))
    shown = compact(undecided)
    assert (shown["success"], shown["decided"]) == (False, False)
    assert "`leanwarp check FILE --file-timeout 300`" in shown["hint"]
    # The service's own message, where it has one, already says how to have more time.
    told = {"kind": "timeout", "retryable": False, "message": "Give it more with ..."}
    assert "hint" not in reported(operation({"status": "timeout", "failure": told}))
    partial = {"status": "partial", "coverage": {"complete": False}, "diagnostics": []}
    assert "no verdict on the file" in compact(reported(operation(partial)))["hint"]
    retryable = {"status": "timeout", "failure": {"kind": "time_limit", "retryable": True}}
    assert "hint" not in reported(operation(retryable))
    assert "hint" not in reported(operation({"status": "timeout"}, kind="check_files"))
    rejection = {"status": "rejected", "failure": {"kind": "axioms"}, "diagnostics": []}
    refused = compact(reported(operation(rejection)))
    assert (refused["success"], refused["decided"]) == (False, True)
    # A failed operation says whether submitting it again may pass.
    failed = {**operation({}), "state": "failed", "result": None, "retryable": True}
    assert compact(reported(failed))["retryable"] is True


def test_mcp_switches_to_an_installed_release_on_the_same_connection(tmp_path, mcp_errlog):
    """`leanwarp update` replaces the package under a running server. The server
    switches between requests, never during one, and the client sees one session."""
    import os
    import shutil
    import sys
    import threading

    import anyio
    from leanwarp_cloud import __version__
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from .test_tools import TEST_KEY, TEST_ORIGIN_VARIABLE, local_api, project

    # First on the server's path, so the release found here is the installed one.
    installed = tmp_path / "installed"
    installed.mkdir()
    root = tmp_path / "project"
    root.mkdir()
    project(root)
    # The server process records each request it no longer counts as outstanding.
    cleared = tmp_path / "cleared"
    cleared.touch()
    (tmp_path / "hook").mkdir()
    (tmp_path / "hook" / "sitecustomize.py").write_text(
        f"""
from leanwarp_cloud import mcp_stdio

class Pending(set):
    def discard(self, request):
        super().discard(request)
        with open({str(cleared)!r}, "a") as record:
            record.write(f"{{request}}\\n")

class Connection(mcp_stdio._Connection):
    def __init__(self, *arguments):
        super().__init__(*arguments)
        self.pending = Pending(self.pending)

mcp_stdio._Connection = Connection
"""
    )

    def install(version: str, *, importable: bool = True) -> None:
        for previous in installed.iterdir():
            shutil.rmtree(previous)
        record = installed / f"leanwarp-{version}.dist-info"
        record.mkdir()
        (record / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: leanwarp\nVersion: {version}\n"
        )
        if not importable:  # as when the upgrade is caught half-way
            (installed / "leanwarp_cloud").mkdir()
            (installed / "leanwarp_cloud" / "__init__.py").write_text("raise ImportError\n")

    with local_api() as (service, origin):
        handle = service.handle
        polled = threading.Event()

        def answering(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/cancel"):
                return httpx.Response(200, json={**service.operation, "state": "cancelled"})
            if "/operations/" in request.url.path:
                polled.set()
            return handle(request)

        service.handle = answering  # type: ignore[method-assign]
        written: list[dict[str, Any]] = []  # every message the server wrote, in order
        running = f"leanwarp-sdk/{__version__} (mcp)"

        def senders(since: int) -> set[str]:
            """The SDK releases that made the service requests after `since`."""
            return {request.headers["User-Agent"] for request in service.requests[since:]}

        async def tool(client: Any, name: str, **arguments: Any) -> dict[str, Any]:
            result = await client.call_tool(name, arguments)
            assert not result.isError, result
            return json.loads(result.content[0].text)

        async def settled() -> None:
            """Every answer so far is also cleared, so the next request can switch."""
            answered = {str(message["id"]) for message in written if "result" in message}
            while not answered <= set(cleared.read_text().split()):  # noqa: ASYNC110 (another process)
                await anyio.sleep(0.01)

        async def exercise(client: Any) -> None:
            await client.initialize()
            await tool(client, "connect")
            service.pending_polls = 10**6
            started = await tool(client, "check", file="Main.lean", wait_seconds=0.2)
            operation_id = started["operation_id"]
            assert started["success"] is None

            # A release that does not start is not switched to; the results say so.
            install("9.9.8", importable=False)
            since = len(service.requests)
            await settled()
            failed = await tool(client, "status", operation_id=operation_id)
            assert failed["update_installed"] == {
                "installed": "9.9.8",
                "running": __version__,
                "message": failed["update_installed"]["message"],
            }
            assert senders(since) == {running}

            # A working release lands while a call is in flight, and another call
            # arrives meanwhile: both are answered by the running release.
            polled.clear()
            async with anyio.create_task_group() as calls:
                calls.start_soon(
                    partial(tool, client, "wait", timeout=3, operation_id=operation_id)
                )
                await anyio.to_thread.run_sync(polled.wait, 10)
                install("9.9.9")
                await tool(client, "status", operation_id=operation_id)
            assert senders(since) == {running}
            assert not any(message.get("method") for message in written)

            # The next call switches first and is answered by the installed release.
            since, shown = len(service.requests), len(written)
            await settled()
            waited = await tool(client, "wait", timeout=0.5, operation_id=operation_id)
            assert waited["operation_id"] == operation_id and "update_installed" not in waited
            assert senders(since) == {"leanwarp-sdk/9.9.9 (mcp)"}
            notices = [message.get("method") for message in written[shown:]]
            assert notices.count("notifications/tools/list_changed") == 1
            assert "notifications/resources/list_changed" not in notices
            assert "check" in {listed.name for listed in (await client.list_tools()).tools}
            # The journal still names the operation, and the project lock is free.
            cancelled = await tool(client, "cancel")
            assert cancelled["operation_id"] == operation_id
            assert senders(since) == {"leanwarp-sdk/9.9.9 (mcp)"}

        async def run() -> None:
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "leanwarp_cloud.cli", "--project", str(root), "mcp"],
                env={
                    TEST_ORIGIN_VARIABLE: origin,
                    "LEANWARP_API_KEY": TEST_KEY,
                    "PYTHONPATH": os.pathsep.join([str(installed), str(tmp_path / "hook")]),
                    "XDG_CONFIG_HOME": str(tmp_path / "config"),
                },
            )
            async with stdio_client(parameters, errlog=mcp_errlog) as (read, write):
                recorded, relayed = anyio.create_memory_object_stream[Any](0)

                async def record() -> None:
                    async with recorded:
                        async for item in read:
                            if not isinstance(item, Exception):
                                written.append(item.message.model_dump(exclude_none=True))
                            await recorded.send(item)

                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(record)
                    async with ClientSession(relayed, write) as client:
                        with anyio.fail_after(60):
                            await exercise(client)
                    tasks.cancel_scope.cancel()

        asyncio.run(run())
        # One initialize answer reached the client: the new release replayed its own.
        assert sum("serverInfo" in message.get("result", {}) for message in written) == 1


def test_a_failed_switch_keeps_serving_on_the_running_release(monkeypatch):
    import threading

    import anyio
    from leanwarp_cloud import mcp_stdio, updates

    connection = mcp_stdio._Connection(Any, None)
    connection.initialize, connection.protocol, connection.initialized = {}, "2025-06-18", True

    async def ready(_installed: str) -> None:
        return None

    async def unchanged() -> str:
        return ""

    started = threading.Event()
    early: list[bool] = []

    def refused(*_arguments: Any) -> None:
        # No worker thread starts while the process is being replaced.
        threading.Thread(target=WORK.run, args=(started.set,), daemon=True).start()
        early.append(started.wait(0.2))
        raise OSError(2, "No such file or directory")

    monkeypatch.setattr(mcp_stdio, "installed_version", lambda: "9.9.9")
    monkeypatch.setattr(connection, "_probe", ready)
    monkeypatch.setattr(connection, "_resources", unchanged)
    monkeypatch.setattr(mcp_stdio.os, "execve", refused)
    try:
        anyio.run(connection._switch, b"{}\n")
        assert early == [False] and started.wait(5)
        assert connection.failed is not None and connection.failed[0] == "9.9.9"
        assert updates.noted({})["update_installed"]["installed"] == "9.9.9"
    finally:
        updates.unswitched(None)


def test_a_switch_runs_the_launcher_a_link_names(tmp_path, monkeypatch):
    # `uv tool upgrade` relinks the name on PATH after updating its target.
    import os
    import sys

    from leanwarp_cloud import mcp_stdio

    launcher = tmp_path / "launcher"
    launcher.write_text("")
    (tmp_path / "leanwarp").symlink_to(launcher)
    linked = str(tmp_path / "leanwarp")
    monkeypatch.setattr(sys, "orig_argv", ["python3", "-I", linked, "mcp"])
    monkeypatch.setattr(sys, "argv", [linked, "mcp"])
    assert mcp_stdio._command() == [sys.executable, "-I", os.path.realpath(launcher), "mcp"]
    # A module run keeps its command line.
    monkeypatch.setattr(sys, "orig_argv", ["python3", "-m", "leanwarp_cloud.cli", "mcp"])
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "cli.py"), "mcp"])
    assert mcp_stdio._command() == [sys.executable, "-m", "leanwarp_cloud.cli", "mcp"]


@pytest.mark.parametrize("case", ["compatible", "different_protocol", "rejected_initialize"])
def test_switch_probe_requires_the_existing_session_to_initialize(case):
    import sys

    import anyio
    from leanwarp_cloud import __version__, mcp_stdio
    from mcp import types

    connection = mcp_stdio._Connection(Any, None)
    connection.command = [sys.executable, "-m", "leanwarp_cloud.cli", "mcp"]
    connection.initialize = {"capabilities": {}, "clientInfo": {"name": "client", "version": "1"}}
    connection.protocol = types.LATEST_PROTOCOL_VERSION
    if case == "different_protocol":
        # MCP offers a supported version when it cannot accept the requested one.
        connection.protocol = "2099-01-01"
    elif case == "rejected_initialize":
        del connection.initialize["clientInfo"]
    problem = anyio.run(connection._probe, __version__)
    assert (problem is None) == (case == "compatible")
