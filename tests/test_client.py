from __future__ import annotations

import hashlib
import itertools
import json
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from leanwarp_cloud import (
    ConnectTimeout,
    LeanWarpCloud,
    LeanWarpCloudError,
    LeanWarpTransportError,
    OperationTimeout,
    ProjectError,
    UsageError,
)
from leanwarp_cloud import client as client_module
from leanwarp_cloud.errors import EnvironmentBuildError

from .test_session import uploaded


def test_workspace_default_belongs_to_service_and_explicit_profiles_are_preserved() -> None:
    bodies: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"workspace_id": "w"})

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        api.create_workspace("e")
        api.create_workspace("e", resource_profile="standard", max_resource_profile="large")
    assert bodies[0] == {"environment_id": "e", "max_spend_microusd": None}
    assert bodies[1] == {
        "environment_id": "e",
        "max_spend_microusd": None,
        "resource_profile": "standard",
        "max_resource_profile": "large",
    }


def test_retry_preserves_mutation_identity_and_body() -> None:
    requests: list[httpx.Request] = []
    tactics = ["simp"]

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            tactics.append("omega")
            raise httpx.ReadTimeout("response lost after acceptance", request=request)
        return httpx.Response(202, json={"operation_id": "op-1", "state": "queued"})

    with (
        LeanWarpCloud(
            "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
        ) as api,
        patch("leanwarp_cloud.client.time.sleep"),
    ):
        result = api.submit(
            "workspace-1",
            "try_tactics",
            expected_revision=3,
            payload={"file": "A.lean", "tactics": tactics},
        )
    assert result["operation_id"] == "op-1"
    assert len(requests) == 2
    assert requests[0].headers["Idempotency-Key"] == requests[1].headers["Idempotency-Key"]
    assert requests[0].content == requests[1].content
    assert json.loads(requests[1].content)["payload"]["tactics"] == ["simp"]
    assert requests[1].headers["Content-Type"] == "application/json"
    assert requests[0].url.path == "/v1/leanwarp/workspaces/workspace-1/operations"


def test_capped_workspace_retry_keeps_exact_cap_and_idempotency_key() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ReadTimeout("lost creation response", request=request)
        return httpx.Response(200, json={"workspace_id": "w"})

    with (
        LeanWarpCloud(
            "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
        ) as api,
        patch("leanwarp_cloud.client.time.sleep"),
    ):
        api.create_workspace("b", max_spend_microusd=2_000_001)
    assert len(requests) == 2
    assert requests[0].content == requests[1].content
    assert requests[0].headers["Idempotency-Key"] == requests[1].headers["Idempotency-Key"]
    assert json.loads(requests[0].content)["max_spend_microusd"] == 2_000_001


@pytest.mark.parametrize("cap", [True, -1, 1.0, 10**12 + 1])
def test_invalid_workspace_cap_sends_no_request(cap) -> None:
    requests: list[httpx.Request] = []
    with (
        LeanWarpCloud(
            "secret",
            base_url="https://cloud.example",
            transport=httpx.MockTransport(lambda request: requests.append(request)),
        ) as api,
        pytest.raises(ValueError, match="max_spend_microusd"),
    ):
        api.create_workspace("b", max_spend_microusd=cap)
    assert requests == []


def test_does_not_forward_authentication_on_redirect() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(307, headers={"Location": "https://other.example"})

    with (
        LeanWarpCloud(
            "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
        ) as api,
        pytest.raises(LeanWarpCloudError),
    ):
        api.versions()
    assert len(requests) == 1


def test_environments_lists_every_page_and_the_cli_shows_the_newest_first(
    monkeypatch, capsys
) -> None:
    from contextlib import nullcontext

    from leanwarp_cloud import cli

    # The service's order: oldest first, a page at a time after the cursor named.
    held = [
        {"environment_id": f"{index:08d}", "created_at": f"2026-12-08T00:{index // 60:02d}:"
         f"{index % 60:02d}+00:00", "state": "ready"}
        for index in range(120)
    ]  # fmt: skip
    pages: list[dict[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        query = dict(request.url.params)
        pages.append(query)
        after = (query.get("after_created_at"), query.get("after_id"))
        listed = [
            item
            for item in held
            if after == (None, None) or (item["created_at"], item["environment_id"]) > after
        ]
        return httpx.Response(200, json={"environments": listed[: int(query["limit"])]})

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        assert api.environments()["environments"] == held
        assert [page.get("after_id") for page in pages] == [None, "00000099"]
        assert pages[1]["after_created_at"] == "2026-12-08T00:01:39+00:00"
        monkeypatch.setattr(cli, "load_client", lambda **_: nullcontext(api))
        assert cli.main(["environments"]) == 0
    # The build in progress, the newest, leads.
    assert json.loads(capsys.readouterr().out)["environments"] == held[::-1]


def test_polling_returns_failure_as_operation_and_timeout_keeps_handle() -> None:
    with LeanWarpCloud(
        "secret",
        base_url="http://localhost:8000",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, json={"operation_id": "op-1", "state": "failed", "error_code": "timeout"}
            )
        ),
    ) as api:
        assert api.wait("op-1")["error_code"] == "timeout"
    with (
        LeanWarpCloud(
            "secret",
            base_url="http://localhost:8000",
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"operation_id": "op-1", "state": "queued"})
            ),
        ) as api,
        # Every clock read advances time, so the one-second budget expires mid-poll.
        patch("leanwarp_cloud.client.time.monotonic", side_effect=itertools.count(0, 0.4)),
        pytest.raises(OperationTimeout) as caught,
    ):
        api.wait("op-1", timeout=1)
    assert caught.value.operation_id == "op-1"


def test_trickling_response_checks_the_wait_deadline_before_eof(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", lambda: clock[0])
    payload = json.dumps({"operation_id": "op-1", "state": "queued"}).encode()
    received: list[int] = []

    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            for byte in payload:
                # Each read succeeds before its inactivity timeout. Fixed-size
                # iteration used to hide all these reads until EOF.
                clock[0] += 1
                received.append(byte)
                yield bytes([byte])

    with (
        LeanWarpCloud(
            "secret",
            base_url="https://cloud.example",
            retries=0,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Trickle())),
        ) as api,
        pytest.raises(OperationTimeout) as caught,
    ):
        api.wait("op-1", timeout=20)
    assert caught.value.operation_id == "op-1"
    assert clock[0] == 1020
    assert len(received) < len(payload)


@pytest.mark.parametrize("identity", [None, "", "another-operation"])
def test_polling_rejects_an_uncorrelated_terminal_result(identity) -> None:
    with (
        LeanWarpCloud(
            "secret",
            base_url="https://cloud.example",
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"operation_id": identity, "state": "completed"})
            ),
        ) as api,
        pytest.raises(LeanWarpCloudError) as caught,
    ):
        api.wait("requested-operation")
    assert caught.value.code == "invalid_response"


@pytest.mark.parametrize(
    "url",
    [
        "http://remote.example",
        "ftp://localhost",
        "https://user:secret@example.com",
        "https://example.com?token=secret",
    ],
)
def test_rejects_unsafe_base_urls(url: str) -> None:
    with pytest.raises(ValueError):
        LeanWarpCloud("secret", base_url=url)


def test_explicit_idempotency_key_supports_recovery_after_client_restart() -> None:
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Idempotency-Key"])
        body = json.loads(request.content)
        assert body["resource_profile"] == "large"
        return httpx.Response(202, json={"operation_id": "stable"})

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        api.submit(
            "w",
            "verify_target",
            expected_revision=2,
            payload={"file": "A.lean"},
            resource_profile="large",
            idempotency_key="persisted-intent-123",
        )
    assert seen == ["persisted-intent-123"]


def test_streamed_response_limit_stops_before_an_unbounded_result() -> None:
    class ExcessiveBody(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(40):
                yield b"x" * 65536

    with (
        LeanWarpCloud(
            "secret",
            base_url="https://cloud.example",
            transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=ExcessiveBody())),
        ) as api,
        pytest.raises(LeanWarpCloudError) as caught,
    ):
        api.operation("op")
    assert caught.value.code == "response_too_large"


def test_project_workspace_is_created_in_the_projects_own_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import leanwarp_cloud.client as client_module

    monkeypatch.setattr(client_module, "_BUSY_SECONDS", 0.0)
    example = Path(__file__).parents[1] / "examples/lean-4.35"
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json", "LeanWarpExample.lean"):
        (tmp_path / name).write_bytes((example / name).read_bytes())
    requests: list[tuple[str, str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/leanwarp/")
        body = (
            json.loads(request.content)
            if request.headers.get("content-type", "").startswith("application/json")
            else request.content
        )
        requests.append((request.method, path.split("/")[0], body))
        if path == "environment-uploads":
            return httpx.Response(
                201, json={"upload_id": "u", "expires_at": "x", "missing": sorted(body["blobs"])}
            )
        if path.startswith("environment-uploads/"):
            if sum(method == "PUT" for method, _, _ in requests) == 1:
                # Its address is still being erased: sent again once it is free.
                return httpx.Response(409, json={"error": {"code": "upload_busy"}})
            return httpx.Response(204)
        if path == "environments":
            if not any(method == "PUT" for method, _, _ in requests):
                return httpx.Response(409, json={"error": {"code": "upload_required"}})
            return httpx.Response(200, json={"environment_id": "e", "state": "ready"})
        return httpx.Response(201, json={"workspace_id": "w"})

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        created = api.create_workspace_for_project(tmp_path, max_spend_microusd=2_000_001)
    assert created["workspace_id"] == "w"
    lakefile = (example / "lakefile.toml").read_bytes()
    # Held inputs are never resent: an upload happens only when the service asks.
    assert [(method, route) for method, route, _ in requests] == [
        ("POST", "environments"),
        ("POST", "environment-uploads"),
        *[("PUT", "environment-uploads")] * 3,
        ("POST", "environments"),
        ("POST", "workspaces"),
    ]
    source = (example / "LeanWarpExample.lean").read_bytes()
    listing = {
        "schema": 1,
        "files": {"LeanWarpExample.lean": [hashlib.sha256(source).hexdigest(), len(source)]},
    }
    document = json.dumps(listing, sort_keys=True, separators=(",", ":")).encode()
    # The project's own files, then their list; one was sent again once it was free.
    files, again, last = [uploaded(body) for method, _, body in requests if method == "PUT"]
    assert files == again and list(files.values()) == [source]
    assert set(last.values()) == {document, lakefile}
    submitted = requests[5][2]
    assert isinstance(submitted, dict)
    assert submitted["manifest"] == (example / "lake-manifest.json").read_text()
    assert submitted["lakefile"] == {
        "name": "lakefile.toml",
        "sha256": hashlib.sha256(lakefile).hexdigest(),
    }
    assert submitted["project"] == {
        "name": json.loads(submitted["manifest"])["name"],
        "sha256": hashlib.sha256(document).hexdigest(),
    }
    assert (submitted["base"], submitted["base_action"]) == ("default", "first")
    # The service refuses it before the upload if the account has no room for a workspace.
    assert requests[0][2]["new_workspace"] is submitted["new_workspace"] is True  # type: ignore[index]
    assert requests[6][2] == {"environment_id": "e", "max_spend_microusd": 2_000_001}


def test_execution_deadline_is_forwarded_and_retried_independently_of_polling() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ReadTimeout("accepted response lost", request=request)
        return httpx.Response(202, json={"operation_id": "op"})

    with (
        LeanWarpCloud(
            "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
        ) as api,
        patch("leanwarp_cloud.client.time.sleep"),
    ):
        api.submit(
            "workspace",
            "verify_target",
            expected_revision=1,
            payload={
                "file": "Main.lean",
                "candidate_declaration": "proof",
                "target_statement": "True",
                "timeout": 300,
            },
            timeout_seconds=360,
        )
    assert len(requests) == 2
    assert requests[0].content == requests[1].content
    assert requests[0].headers["Idempotency-Key"] == requests[1].headers["Idempotency-Key"]
    assert json.loads(requests[0].content)["timeout_seconds"] == 360
    assert json.loads(requests[0].content)["payload"]["timeout"] == 300


def test_verify_batch_submits_inline_proofs_and_bounds_their_count() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202, json={"operation_id": "op"})

    codes = [{"custom_id": "a", "proof": "example : True := ⟨⟩"}]
    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        api.verify_batch("workspace", codes, expected_revision=4, strict=False, timeout=20)
        api.verify_batch("workspace", codes, expected_revision=4)
        for count in (0, 65):
            with pytest.raises(ValueError, match="1 to 64"):
                api.verify_batch("workspace", codes * count, expected_revision=4)
    bodies = [json.loads(request.content) for request in requests]
    assert len(bodies) == 2
    assert bodies[0] == {
        "kind": "verify_batch",
        "expected_revision": 4,
        "payload": {"codes": codes, "strict": False, "timeout": 20},
    }
    assert bodies[1]["payload"] == {"codes": codes, "strict": True}


@pytest.mark.parametrize(
    ("method", "limits"),
    [
        ("simplify_proofs", {"max_simplifications": 16, "min_reduction_bytes": 1}),
        ("repair_proofs", {"max_repairs": 16}),
    ],
)
def test_proof_rewrites_leave_tactic_budgets_to_leanwarp_unless_given(
    method: str, limits: dict[str, int]
) -> None:
    bodies: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(202, json={"operation_id": "op"})

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        getattr(api, method)("workspace", "Main.lean", expected_revision=2)
        getattr(api, method)("workspace", "Main.lean", expected_revision=2, timeout_ms=2000)
    # A fixed per-tactic budget would crowd most targets out of the operation's time.
    assert bodies[0]["payload"] == {"file": "Main.lean", **limits}
    assert bodies[1]["payload"] == {"file": "Main.lean", "timeout_ms": 2000, **limits}


def test_short_retention_is_sent_only_when_asked_for() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202, json={"operation_id": "op"})

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        api.check("workspace", "Main.lean", expected_revision=1)
        api.check("workspace", "Main.lean", expected_revision=1, retention="short")
        api.inspect(
            "workspace", "Main.lean", expected_revision=1, line=1, column=0, retention="short"
        )
        api.try_tactics(
            "workspace",
            "Main.lean",
            expected_revision=1,
            line=1,
            column=0,
            tactics=["simp"],
            retention="short",
        )
        api.submit(
            "workspace",
            "check",
            expected_revision=1,
            payload={"file": "Main.lean"},
            retention="standard",
        )
        api.run("workspace", "check", expected_revision=1, payload={}, retention="short")
        with pytest.raises(ValueError, match="retention"):
            api.check("workspace", "Main.lean", expected_revision=1, retention="brief")  # type: ignore[arg-type]
    bodies = [json.loads(request.content) for request in requests]
    assert [body.get("retention") for body in bodies] == [
        None,
        "short",
        "short",
        "short",
        "standard",
        "short",
    ]
    assert "retention" not in bodies[0]
    assert requests[-1].url.path.endswith("/run")


@pytest.mark.parametrize("deadline", [0, 1801, True, 1.5])
def test_invalid_execution_deadline_is_rejected_before_submission(deadline: object) -> None:
    def unexpected(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("invalid deadline sent")

    with (
        LeanWarpCloud(
            "secret", base_url="https://cloud.example", transport=httpx.MockTransport(unexpected)
        ) as api,
        pytest.raises(ValueError, match="timeout_seconds"),
    ):
        api.submit(
            "workspace",
            "check",
            expected_revision=1,
            payload={"file": "Main.lean"},
            timeout_seconds=deadline,
        )


class _Clock:
    """A fake monotonic clock that sleeps and held reads advance."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.mark.parametrize(
    ("timeout", "poll_interval", "completes_after", "expected_elapsed"),
    [(0.8, 0.1, 0.15, 0.2), (3.5, 1.0, 3.0, 3.2)],
)
def test_wait_observes_completion_in_the_final_fraction_of_its_budget(
    monkeypatch, timeout, poll_interval, completes_after, expected_elapsed
) -> None:
    clock = _Clock()
    started = clock.now
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", clock.monotonic)
    monkeypatch.setattr("leanwarp_cloud.client.time.sleep", clock.sleep)
    read_timeouts: list[float] = []
    response_seconds = 0.05

    def handle(request: httpx.Request) -> httpx.Response:
        read_timeout = request.extensions["timeout"]["read"]
        read_timeouts.append(read_timeout)
        # Even the last read has enough time for this API's response.
        assert response_seconds < read_timeout <= timeout - (clock.now - started)
        clock.now += response_seconds
        state = "completed" if clock.now - started >= completes_after else "running"
        return httpx.Response(200, json={"operation_id": "op-1", "state": state})

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        operation = api.wait("op-1", timeout=timeout, poll_interval=poll_interval)

    assert operation["state"] == "completed"
    assert len(read_timeouts) > 1
    assert read_timeouts[-1] < 1
    assert clock.now - started == pytest.approx(expected_elapsed)
    assert clock.now - started < timeout


def test_a_large_body_has_the_time_a_slow_line_takes_to_carry_it() -> None:
    """Written here in an instant, it is still being read at the service for minutes."""
    timeouts = []

    def handle(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"])
        return httpx.Response(200, json={"workspace_id": "w", "revision": 1})

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        for size in (1, 1024 * 1024, 4 * 1024 * 1024):
            api.sync_files("w", expected_revision=0, files={"A.lean": "x" * size})
    assert [timeout["connect"] for timeout in timeouts] == [30, 30, 30]
    for wait in ("read", "write"):
        assert [round(timeout[wait]) for timeout in timeouts] == [30, 158, 300]


def test_waiting_asks_the_server_to_hold_each_read_until_the_operation_ends(monkeypatch) -> None:
    clock = _Clock()
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", clock.monotonic)
    monkeypatch.setattr("leanwarp_cloud.client.time.sleep", clock.sleep)
    holds: list[float] = []
    read_timeouts: list[float] = []

    def handle(request: httpx.Request) -> httpx.Response:
        hold = float(request.url.params["wait_seconds"])
        holds.append(hold)
        read_timeouts.append(request.extensions["timeout"]["read"])
        # The first read is held for its whole window; the operation then ends.
        clock.now += hold
        state = "running" if len(holds) == 1 else "completed"
        return httpx.Response(200, json={"operation_id": "op-1", "state": state})

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        operation = api.wait("op-1", timeout=300)

    assert operation["state"] == "completed"
    assert holds[0] == 20
    assert all(timeout > hold for timeout, hold in zip(read_timeouts, holds, strict=True))
    # Held reads pace themselves; there is no sleeping between them.
    assert clock.sleeps == []


def test_waiting_polls_an_api_that_answers_without_holding_the_read(monkeypatch) -> None:
    clock = _Clock()
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", clock.monotonic)
    monkeypatch.setattr("leanwarp_cloud.client.time.sleep", clock.sleep)
    reads = itertools.count(1)

    def handle(request: httpx.Request) -> httpx.Response:
        state = "completed" if next(reads) == 3 else "running"
        return httpx.Response(200, json={"operation_id": "op-1", "state": state})

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        assert api.wait("op-1", timeout=60, poll_interval=1)["state"] == "completed"
    assert clock.sleeps == [1, 1]


@pytest.mark.parametrize("failure", ["gateway", "timeout"])
def test_wait_falls_back_when_a_proxy_cannot_hold_reads(monkeypatch, failure) -> None:
    clock = _Clock()
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", clock.monotonic)
    monkeypatch.setattr("leanwarp_cloud.client.time.sleep", clock.sleep)
    holds = []
    completes_at = clock.now + 60

    def handle(request):
        hold = float(request.url.params.get("wait_seconds", 0))
        holds.append(hold)
        if hold > 5:
            clock.now += 5
            if failure == "timeout":
                raise httpx.ReadTimeout("proxy hold expired", request=request)
            return httpx.Response(504)
        return httpx.Response(
            200,
            json={
                "operation_id": "op-1",
                "state": "completed" if clock.now >= completes_at else "running",
            },
        )

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        assert api.wait("op-1", timeout=300)["state"] == "completed"
    assert holds[0] == 20
    assert holds[1:] and set(holds[1:]) == {0}
    assert clock.now == completes_at


@pytest.mark.parametrize(
    "status,code", [(403, "forbidden"), (404, "not_found"), (502, "invalid_response")]
)
def test_held_reads_do_not_hide_authorization_or_response_errors(status, code) -> None:
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(status, json={"error": {"code": code}})

    with (
        LeanWarpCloud(
            "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
        ) as api,
        pytest.raises(LeanWarpCloudError) as caught,
    ):
        api.wait("op-1")
    assert caught.value.code == code
    assert len(calls) == 1


@pytest.mark.parametrize("held", [False, True])
def test_held_reads_preserve_rate_limit_backoff(monkeypatch, held):
    clock = _Clock()
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", clock.monotonic)
    monkeypatch.setattr("leanwarp_cloud.client.time.sleep", clock.sleep)
    calls = []

    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, json={"operation_id": "op-1", "state": "completed"})

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        result = api.wait("op-1") if held else api.operation("op-1")
    assert result["state"] == "completed"
    # The service's value is a floor; jitter spreads out processes it refused together.
    assert len(calls) == 2 and 1 <= clock.sleeps[0] <= 1.25


@pytest.mark.parametrize("action", ["cancel", "stop", "delete", "submit"])
def test_cleanup_requests_bound_trickling_body_with_the_shared_deadline(monkeypatch, action):
    clock = [1000.0]
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", lambda: clock[0])
    received, requests = [], []
    payload = json.dumps({"workspace_id": "owned-workspace", "state": "stopping"}).encode()

    class Trickle(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            for byte in payload:
                clock[0] += 1
                received.append(byte)
                yield bytes([byte])

        def close(self):
            self.closed = True

    stream = Trickle()

    def handle(request):
        requests.append(request)
        return httpx.Response(200, stream=stream)

    with (
        LeanWarpCloud(
            "secret",
            base_url="https://cloud.example",
            retries=1,
            transport=httpx.MockTransport(handle),
        ) as cloud,
        pytest.raises(LeanWarpTransportError),
    ):
        if action == "submit":
            cloud.submit(
                "owned-id",
                "check",
                expected_revision=0,
                payload={"file": "Main.lean"},
                idempotency_key="saved-key",
                deadline=1020.0,
            )
        else:
            getattr(cloud, action)("owned-id", deadline=1020.0)
    assert len(requests) == 1
    assert requests[0].extensions["leanwarp_deadline"] == 1020.0
    assert requests[0].extensions["timeout"]["read"] == pytest.approx(20 / 3)
    assert clock[0] == 1020 and len(received) < len(payload) and stream.closed


@pytest.mark.parametrize("action", ["cancel", "stop", "delete", "submit"])
def test_cleanup_expired_deadline_never_starts_an_attempt(monkeypatch, action):
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", lambda: 1000.0)
    requests = []
    with (
        LeanWarpCloud(
            "secret",
            base_url="https://cloud.example",
            transport=httpx.MockTransport(requests.append),
        ) as cloud,
        pytest.raises(LeanWarpTransportError),
    ):
        if action == "submit":
            cloud.submit(
                "owned-id",
                "check",
                expected_revision=0,
                payload={"file": "Main.lean"},
                idempotency_key="saved-key",
                deadline=1000.0,
            )
        else:
            getattr(cloud, action)("owned-id", deadline=1000.0)
    assert requests == []
    # A backoff that wakes past the window sends no resend.
    from leanwarp_cloud import client as client_module

    now = [0.0]
    monkeypatch.setattr("leanwarp_cloud.client.time.monotonic", lambda: now[0])
    monkeypatch.setattr(
        "leanwarp_cloud.client.time.sleep", lambda s: now.__setitem__(0, now[0] + s + 5)
    )
    assert client_module._pause(0.5, 2.0) is False


@pytest.mark.parametrize(
    "status,method,attempts", [(503, "GET", 3), (503, "POST", 3), (500, "GET", 1)]
)
def test_transient_persistence_retries_remain_bounded_and_safe(status, method, attempts):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(status, json={"error": {"code": "persistence_request_unavailable"}})

    with (
        LeanWarpCloud(
            "secret",
            base_url="https://cloud.example",
            retries=2,
            transport=httpx.MockTransport(handle),
        ) as api,
        patch("leanwarp_cloud.client.time.sleep"),
        pytest.raises(LeanWarpCloudError) as raised,
    ):
        if method == "GET":
            api.workspace("w")
        else:
            api.stop("w", generation=2)
    assert raised.value.status == status
    assert len(requests) == attempts
    assert all("Idempotency-Key" not in request.headers for request in requests)


def test_a_retry_after_a_lost_stored_input_offers_every_input_again(tmp_path: Path) -> None:
    example = Path(__file__).parents[1] / "examples/lean-4.35"
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json", "LeanWarpExample.lean"):
        (tmp_path / name).write_bytes((example / name).read_bytes())
    requests: list[tuple[str, str]] = []
    failed = {"environment_id": "e", "attempt_id": "a1", "state": "failed",
              "error": {"code": "stored_file_missing", "action": "retry"}}  # fmt: skip

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/leanwarp/")
        requests.append((request.method, path))
        if path == "environment-uploads":
            # The service no longer holds the input whose stored copy was lost.
            blobs = json.loads(request.content)["blobs"]
            return httpx.Response(201, json={"upload_id": "u", "expires_at": "x",
                                             "missing": sorted(blobs)})  # fmt: skip
        if path.startswith("environment-uploads/"):
            return httpx.Response(204)
        if path == "environments/e/retry":
            return httpx.Response(202, json={**failed, "attempt_id": "a2", "state": "building"})
        if path == "environments" and not any(method == "PUT" for method, _ in requests):
            # The first submission's inputs are uploaded first.
            return httpx.Response(409, json={"error": {"code": "upload_required"}})
        if path == "environments":
            retried = any(route == "environments/e/retry" for _, route in requests)
            return httpx.Response(
                200, json={**failed, "state": "ready", "error": None} if retried else failed
            )
        return httpx.Response(404)

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        seen: list[Any] = []
        ready = api.connect_environment(
            tmp_path, retry=True, timeout=30, poll_seconds=0, progress=seen.append
        )
    assert ready["state"] == "ready"
    # Each upload is told, the repair's right after the first one's.
    assert [item["phase"] for item in seen] == ["build_cost", "uploading", "uploading"]
    # The inputs are offered again (and the missing one sent) after the failed
    # submission, before the build is retried.
    routes = [route for _, route in requests]
    retried_at = routes.index("environments/e/retry")
    failed_at = max(index for index in range(retried_at) if routes[index] == "environments")
    repair = requests[failed_at:retried_at]
    assert ("POST", "environment-uploads") in repair
    assert any(method == "PUT" for method, _ in repair)
    # A project edited before the failure reached it is connected as it is now: the
    # failed environment, of other inputs, is not retried.
    requests.clear()
    edited = {**failed, "environment_id": "e2"}
    submitted: list[str] = []

    def changed(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/leanwarp/")
        requests.append((request.method, path))
        if path == "environments":
            submitted.append(json.loads(request.content)["lakefile"]["sha256"])
            if len(submitted) == 1:
                (tmp_path / "lakefile.toml").write_text(
                    (tmp_path / "lakefile.toml").read_text() + "\n"
                )
                return httpx.Response(200, json=failed)
            return httpx.Response(200, json={**edited, "state": "ready", "error": None})
        return handle(request)

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(changed)
    ) as api:
        assert api.connect_environment(tmp_path, retry=True, timeout=30)["environment_id"] == "e2"
    assert len(set(submitted)) == 2
    assert not any(route.endswith("/retry") for _, route in requests)


def test_an_interrupted_build_is_retryable_and_retried_once_its_cleanup_ends(
    tmp_path: Path,
) -> None:
    example = Path(__file__).parents[1] / "examples/lean-4.35"
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json", "LeanWarpExample.lean"):
        (tmp_path / name).write_bytes((example / name).read_bytes())
    requests: list[str] = []
    error = {"code": "build_interrupted", "action": "retry", "message": "Retry it."}
    failed = {"environment_id": "e", "attempt_id": "a1", "state": "failed", "phase": "retiring",
              "error": error}  # fmt: skip
    reads = iter([failed, {**failed, "phase": None}])

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/leanwarp/")
        requests.append(path)
        if path == "environments":
            retried = "environments/e/retry" in requests
            return httpx.Response(
                200, json={**failed, "state": "ready", "error": None} if retried else failed
            )
        if path == "environments/e":
            return httpx.Response(200, json=next(reads))
        if path == "environments/e/retry":
            # Refused while its cleanup runs, as the service does.
            assert requests.count("environments/e") == 2
            return httpx.Response(202, json={**failed, "attempt_id": "a2", "state": "building"})
        return httpx.Response(404)

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        with pytest.raises(EnvironmentBuildError, match="waits for it") as raised:
            api.connect_environment(tmp_path, timeout=30, poll_seconds=0)
        assert raised.value.retryable and raised.value.code == "build_interrupted"
        ready = api.connect_environment(tmp_path, retry=True, timeout=30, poll_seconds=0)
    assert ready["state"] == "ready"


def test_a_build_retried_elsewhere_during_cleanup_is_joined_not_selected_again(
    tmp_path: Path,
) -> None:
    example = Path(__file__).parents[1] / "examples/lean-4.35"
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json", "LeanWarpExample.lean"):
        (tmp_path / name).write_bytes((example / name).read_bytes())
    requests: list[str] = []
    selections: list[str] = []
    error = {"code": "build_interrupted", "action": "retry", "message": "Retry it."}
    failed = {"environment_id": "e", "attempt_id": "a1", "state": "failed", "phase": "retiring",
              "error": error}  # fmt: skip
    # Another client retried it while its cleanup ran.
    reads = iter([failed, {**failed, "attempt_id": "a2", "state": "building", "phase": None}])
    ready = {**failed, "attempt_id": "a2", "state": "ready", "phase": None, "error": None}

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/leanwarp/")
        requests.append(path)
        if path == "environments":
            selections.append(json.loads(request.content)["base_action"])
            return httpx.Response(200, json=ready if len(selections) > 1 else failed)
        if path == "environments/e":
            return httpx.Response(200, json=next(reads, ready))
        return httpx.Response(404)

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        connected = api.connect_environment(
            tmp_path, retry=True, base_action="new", timeout=30, poll_seconds=0
        )
    assert connected["state"] == "ready"
    # Neither retried nor selected again, which could undo a later checkout's
    # selection: only confirmed once ready.
    assert selections == ["new", "reuse"]
    assert "environments/e/retry" not in requests


def test_a_lost_listing_the_project_cannot_send_says_how_to_recover(tmp_path: Path) -> None:
    example = Path(__file__).parents[1] / "examples/lean-4.35"
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json", "LeanWarpExample.lean"):
        (tmp_path / name).write_bytes((example / name).read_bytes())
    routes: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/leanwarp/")
        routes.append(path)
        # The base's listing was lost, and this checkout's files are not the base's.
        error = {"code": "upload_required", "message": "upload", "blobs": ["0" * 64]}
        return httpx.Response(409, json={"error": error})

    with (
        LeanWarpCloud(
            "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
        ) as api,
        pytest.raises(ProjectError, match="no longer holds this base's file list"),
    ):
        api.connect_environment(tmp_path, base_action="reuse", timeout=30, poll_seconds=0)
    # Nothing it cannot send is offered.
    assert routes == ["environments"]


class SlowUploads:
    """An upload service that takes a moment over each blob and records what overlaps."""

    def __init__(self, refuse: frozenset[str] = frozenset()) -> None:
        self.stored: dict[str, bytes] = {}
        self.before: dict[str, set[str]] = {}
        self.refuse, self.puts, self.requests = refuse, list[str](), list[str]()
        self.sizes: list[int] = []
        # How many of the first uploads are cut for slowness, all of them in flight.
        self.cut = threading.Barrier(1)
        self.cuts, self.flying = 0, list[int]()
        # A request of more bytes than this is cut too.
        self.longest = 10**9
        self.sending = self.most = 0
        self.lock = threading.Lock()

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.method)
        path = request.url.path.removeprefix("/v1/leanwarp/")
        if path == "environment-uploads":
            blobs = json.loads(request.content)["blobs"]
            missing = [name for name in blobs if name not in self.stored]
            return httpx.Response(201, json={"upload_id": "u", "missing": missing})
        assert path == "environment-uploads/u/blobs"
        files = uploaded(request.content)
        with self.lock:
            self.puts += files
            self.sizes.append(sum(map(len, files.values())))
            self.before |= {name: set(self.stored) for name in files}
            self.sending += 1
            self.most = max(self.most, self.sending)
            self.flying.append(self.sending)
            early = len(self.flying) <= self.cuts
            cut = early or self.sizes[-1] > self.longest
        if early:
            self.cut.wait(10)
        time.sleep(0.02)
        with self.lock:
            self.sending -= 1
            if cut:
                return httpx.Response(408, json={"error": {"code": "request_body_timeout"}})
            if refused := sorted(self.refuse & files.keys()):
                return httpx.Response(422, json={"error": {"code": f"refused_{refused[0][0]}"}})
            self.stored |= files
        return httpx.Response(204)

    def client(self, **options: Any) -> LeanWarpCloud:
        return LeanWarpCloud(
            "secret",
            base_url="https://cloud.example",
            transport=httpx.MockTransport(self.handle),
            **options,
        )


def test_blobs_are_sent_several_at_once_and_each_after_all_it_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import leanwarp_cloud.client as client_module
    from leanwarp_cloud.environment import ProjectInputs, _upload_order

    contents = {f"{index:064x}": b"%d" % index for index in range(40)}
    names = list(contents)
    # A listing of files, a listing that names that listing as a file, and another.
    listings = {names[0]: names[2:20], names[1]: [names[0], names[20]], names[39]: names[21:30]}
    ordered = _upload_order(contents, listings)
    # One receipt, then receipts that split a listing from what it names, then requests
    # of many blobs, which do not hold both either.
    for batch, group in ((4096, 1), (7, 1), (4096, 64)):
        monkeypatch.setattr(client_module, "_UPLOAD_BATCH", batch)
        monkeypatch.setattr(client_module, "_UPLOAD_GROUP", group)
        service = SlowUploads()
        with service.client() as api:
            api.upload_project_inputs(ProjectInputs({}, ordered, listings))
        assert service.stored == contents and len(service.puts) == len(contents)
        if group == 1:
            assert service.most == min(8, batch)
        else:
            assert len(service.sizes) < len(contents)
        for listing, named in listings.items():
            assert set(named) <= service.before[listing]
    # Inputs that do not say what names what keep their order, one at a time, and each
    # is read only once the one before it is stored: one blob's bytes are held at once.
    some = dict(list(ordered.items())[:5])
    service, held = SlowUploads(), list[int]()

    class Read(dict[str, bytes]):
        def __getitem__(self, name: str) -> bytes:
            held.append(len(service.stored))
            return super().__getitem__(name)

    with service.client() as api:
        api.upload_project_inputs(ProjectInputs({}, Read(some)))
    assert (service.puts, service.most, held) == (list(some), 1, [0, 1, 2, 3, 4])


@pytest.mark.parametrize(("files", "size", "requests"), [(200, 3000, 30), (3000, 5000, 100)])
def test_many_small_files_take_few_requests(files: int, size: int, requests: int) -> None:
    """Each request is one batch at the service: up to 64 files, or 256 KiB of them."""
    from leanwarp_cloud.environment import ProjectInputs

    blobs = {f"{index:064x}": b"%d" % index * (size // len(str(index))) for index in range(files)}
    service = SlowUploads()
    with service.client() as api:
        api.upload_project_inputs(ProjectInputs({}, blobs, {}))
    assert len(service.sizes) < requests and len(service.puts) == files
    assert max(service.sizes) <= 256 * 1024 and service.most <= 8


def test_a_slow_line_is_given_one_file_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """As before requests carried many: the service stops reading one that takes long."""
    import leanwarp_cloud.client as client_module
    from leanwarp_cloud.environment import ProjectInputs

    blobs = {f"{index:064x}": b"%d" % index * 8_000 for index in range(60)}
    for seconds, alone in ((client_module._UPLOAD_SECONDS, False), (0.001, True)):
        monkeypatch.setattr(client_module, "_UPLOAD_SECONDS", seconds)
        service = SlowUploads()
        with service.client() as api:
            api.upload_project_inputs(ProjectInputs({}, blobs, {}))
        assert (len(service.sizes) == len(blobs), len(service.stored)) == (alone, len(blobs))


def test_eight_files_go_at_once_until_the_service_stops_reading_one_for_its_slowness() -> None:
    from leanwarp_cloud.environment import ProjectInputs

    def upload(*sizes: int, cuts: int, together: int) -> SlowUploads:
        service = SlowUploads()
        service.cuts, service.cut = cuts, threading.Barrier(together)
        blobs = {f"{index:064x}": b"%d" % index * size for index, size in enumerate(sizes)}
        with service.client() as api:
            api.upload_project_inputs(ProjectInputs({}, blobs, {}))
        assert service.stored == blobs
        return service

    for size in (300_000, 5_000):
        service = upload(*[size] * 9, cuts=8, together=8)
        assert service.sizes[:8] == [size] * 8 and set(service.flying[8:]) == {1}
    with pytest.raises(LeanWarpCloudError, match="HTTP 408"):
        upload(300_000, cuts=2, together=1)


def test_a_line_that_slows_is_measured_anew_from_one_file() -> None:
    from leanwarp_cloud.environment import ProjectInputs

    blobs = {f"{index:064x}": b"%d" % (index % 10) * 5_000 for index in range(30)}
    service = SlowUploads()
    service.longest = 5_000
    with service.client() as api:
        api.upload_project_inputs(ProjectInputs({}, blobs, {}))
    assert service.stored == blobs and max(service.sizes) > 5_000
    # Once requests go one at a time, one file follows each that was cut.
    alone = service.sizes[max(at for at, beside in enumerate(service.flying) if beside > 1) + 1 :]
    assert len(alone) > 8 and all(5_000 in pair for pair in itertools.pairwise(alone))
    # And many go together again once one got through.
    assert max(alone) > 5_000


def test_a_failed_upload_starts_nothing_more_and_a_resumed_one_resends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from leanwarp_cloud.environment import ProjectInputs

    monkeypatch.setattr("leanwarp_cloud.client._UPLOAD_GROUP", 1)
    files = {f"{index:064x}": b"%d" % index for index in range(1, 30)}
    listing = "f" * 64
    inputs = ProjectInputs({}, {**files, listing: b"all"}, {listing: list(files)})
    bad = "a" * 64
    refused = ProjectInputs({}, {bad: b"bad", **inputs.blobs}, {listing: [bad, *files]})
    service = SlowUploads(frozenset({bad}))
    with service.client() as api, pytest.raises(LeanWarpCloudError) as caught:
        api.upload_project_inputs(refused)
    # The requests beside it finished, and were kept; what names it was never sent.
    assert caught.value.code == "refused_a" and service.sending == 0
    sent = list(service.puts)
    assert len(sent) <= 2 * 8 and set(sent) - {bad} == set(service.stored)
    assert listing not in sent
    with service.client() as api:
        api.upload_project_inputs(inputs)
    assert sorted(service.puts) == sorted([*files, listing, bad])


@pytest.mark.parametrize("seconds", [20, 0.2])
def test_every_concurrent_blob_keeps_the_connects_deadline_and_stops_with_a_failure(
    seconds: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    import leanwarp_cloud.client as client_module
    from leanwarp_cloud.environment import ProjectInputs

    monkeypatch.setattr(client_module, "_UPLOAD_GROUP", 1)
    blobs = {f"{index:064x}": b"x" for index in range(6)}
    began = time.monotonic()
    deadlines: list[object] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json={"upload_id": "u", "missing": list(blobs)})
        deadlines.append(request.extensions["leanwarp_deadline"])
        (name,) = uploaded(request.content)
        if name.endswith("0") and seconds == 20:
            time.sleep(0.1)
            return httpx.Response(422, json={"error": {"code": "refused"}})
        # Asked to send again later: by the service, or while an address is erased.
        if name.endswith("5"):
            return httpx.Response(409, json={"error": {"code": "upload_busy"}})
        return httpx.Response(503, headers={"Retry-After": "5"}, json={"error": {}})

    bound = client_module._CONNECT_DEADLINE.set(began + seconds)
    try:
        with (
            LeanWarpCloud(
                "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
            ) as api,
            pytest.raises(LeanWarpCloudError) as caught,
        ):
            api.upload_project_inputs(ProjectInputs({}, blobs, {}))
    finally:
        client_module._CONNECT_DEADLINE.reset(bound)
    # Each was bounded by the connect's deadline, and none sent again: the failure
    # beside them, or the deadline, ended their waits.
    assert set(deadlines) == {began + seconds} and len(deadlines) <= len(blobs)
    assert time.monotonic() - began < 3
    if seconds == 20:
        assert (caught.value.code, len(deadlines)) == ("refused", len(blobs))


@pytest.mark.parametrize("names", [None, {}])
@pytest.mark.parametrize("late", ["receipt", "blob"])
def test_no_request_of_an_upload_starts_after_the_deadline(
    monkeypatch: pytest.MonkeyPatch, names: dict[str, list[str]] | None, late: str
) -> None:
    import leanwarp_cloud.client as client_module
    from leanwarp_cloud.environment import ProjectInputs

    service, sent = SlowUploads(), LeanWarpCloud._request

    def waiting(self: Any, method: str, *values: Any, **options: Any) -> dict[str, Any]:
        if method == ("POST" if late == "receipt" else "PUT"):
            time.sleep(0.4)
        return sent(self, method, *values, **options)

    monkeypatch.setattr(LeanWarpCloud, "_request", waiting)
    bound = client_module._CONNECT_DEADLINE.set(time.monotonic() + 0.3)
    try:
        with service.client() as api, pytest.raises(TimeoutError):
            api.upload_project_inputs(ProjectInputs({}, {"0" * 64: b"0"}, names))
    finally:
        client_module._CONNECT_DEADLINE.reset(bound)
    assert service.requests == ([] if late == "receipt" else ["POST"])


@pytest.mark.parametrize("stop", ["failure", "deadline"])
def test_a_blob_whose_thread_waits_is_not_sent_after_a_failure_or_the_deadline(
    monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    import leanwarp_cloud.client as client_module
    from leanwarp_cloud.environment import ProjectInputs

    held, other = "0" * 64, "1" * 64
    service = SlowUploads(frozenset({other} if stop == "failure" else ()))
    monkeypatch.setattr(client_module, "_UPLOAD_GROUP", 1)
    send_group = LeanWarpCloud._send_group

    def waiting(self: Any, upload: str, group: Any, load: Any, before: Any) -> None:
        def checked() -> None:
            before()
            if held in group:
                time.sleep(0.5)

        send_group(self, upload, group, load, checked)

    monkeypatch.setattr(LeanWarpCloud, "_send_group", waiting)
    bound = client_module._CONNECT_DEADLINE.set(
        time.monotonic() + (20 if stop == "failure" else 0.3)
    )
    try:
        with service.client() as api, pytest.raises((LeanWarpCloudError, TimeoutError)) as caught:
            api.upload_project_inputs(ProjectInputs({}, {held: b"0", other: b"1"}, {}))
    finally:
        client_module._CONNECT_DEADLINE.reset(bound)
    assert service.puts == [other]
    assert getattr(caught.value, "code", "") == (
        "refused_1" if stop == "failure" else "connect_timeout"
    )


def test_after_a_lost_input_a_reused_committed_answer_carries_its_commits_bytes(
    tmp_path: Path,
) -> None:
    import subprocess

    from leanwarp_cloud.client import _Exchange
    from leanwarp_cloud.environment import Commit, head_of

    def git(*argv: str) -> None:
        subprocess.run(  # noqa: S603 - the test's own fixed commands
            ["git", "-C", str(tmp_path), *argv],  # noqa: S607
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    example = Path(__file__).parents[1] / "examples/lean-4.35"
    project = tmp_path / "project"
    (project / "Sub").mkdir(parents=True)
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json"):
        (project / name).write_bytes((example / name).read_bytes())
    committed = {"../a.json": b'{"flag": 1}', "../b.json": b'{"flag": 22}'}
    for path, data in committed.items():
        (project / path).write_bytes(data)
    git("add", "a.json", "b.json")
    git("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "x")
    head = head_of(str(tmp_path))
    assert head is not None
    answers = {
        path: {"kind": "file", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        for path, data in committed.items()
    }
    # The working copies changed since; the commit, which the builds were answered
    # from, holds.
    for path in committed:
        (project / path).write_bytes(b"edited")
    uploads: list[list[str]] = []
    puts: list[str] = []
    sent: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/leanwarp/")
        if path == "environment-uploads":
            blobs = json.loads(request.content)["blobs"]
            uploads.append(sorted(blobs))
            return httpx.Response(201, json={"upload_id": "u", "expires_at": "x",
                                             "missing": sorted(blobs)})  # fmt: skip
        if path.startswith("environment-uploads/"):
            puts.extend(uploaded(request.content))
            return httpx.Response(204)
        sent.append(json.loads(request.content)["answers"])
        return httpx.Response(202, json={"environment_id": "e", "state": "building"})

    environment = {"environment_id": "e", "attempt_id": "a", "input_token": "t" * 64,
                   "input_requests": sorted(committed)}  # fmt: skip
    for start, restore in ((project, False), (project / "Sub", True)):
        exchange = _Exchange(deadline=time.monotonic() + 30)
        exchange.give(answers, dict.fromkeys(committed, Commit(str(tmp_path), head, "")))
        exchange.restore = restore
        uploads.clear()
        puts.clear()
        with LeanWarpCloud(
            "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
        ) as api:
            api.answer_environment_inputs(environment, start, exchange=exchange)
        # Reused as given; after a lost copy, from the project or a directory inside
        # it, named once on one receipt and then sent one file at a time, each with
        # its commit's bytes.
        assert sent[-1] == answers
        digests = sorted(item["sha256"] for item in answers.values())
        assert (uploads, sorted(puts)) == (([digests], digests) if restore else ([], []))


def test_a_connect_check_ends_within_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monotonic, late = time.monotonic, [0.0]
    monkeypatch.setattr(client_module.time, "monotonic", lambda: monotonic() + late[0])

    class Slow:
        def check(self) -> None:
            # The folder check takes the rest of the connect's time.
            late[0] = 3600.0

    exchange = client_module._Exchange(deadline=monotonic() + 30, pin=Slow())  # type: ignore[arg-type]
    # Nothing, an upload's read included, starts after it.
    with pytest.raises(ConnectTimeout):
        exchange.check()


def test_no_resend_starts_past_the_connects_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    example = Path(__file__).parents[1] / "examples/lean-4.35"
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json", "LeanWarpExample.lean"):
        (tmp_path / name).write_bytes((example / name).read_bytes())
    posts: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/environments"):
            posts.append(request)
            return httpx.Response(
                503,
                json={"error": {"code": "capacity_unavailable", "message": "busy"}},
                headers={"Retry-After": "0"},
            )
        return httpx.Response(404)

    monotonic, late = time.monotonic, [0.0]
    monkeypatch.setattr(client_module.time, "monotonic", lambda: monotonic() + late[0])

    def checking() -> None:
        # The resend's own checks take the rest of the connect's time.
        if posts:
            late[0] = 3600.0

    with (
        LeanWarpCloud(
            "secret",
            base_url="https://cloud.example",
            retries=2,
            transport=httpx.MockTransport(handle),
        ) as api,
        api.attempts_checked(checking),
        pytest.raises(ConnectTimeout),
    ):
        api.connect_environment(tmp_path, base_action="reuse", timeout=30, poll_seconds=0)
    assert len(posts) == 1


@pytest.mark.parametrize("late_in", ["judging", "checking"])
def test_a_retry_is_never_asked_for_past_the_connects_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_in: str
) -> None:
    example = Path(__file__).parents[1] / "examples/lean-4.35"
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json", "LeanWarpExample.lean"):
        (tmp_path / name).write_bytes((example / name).read_bytes())
    routes: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/leanwarp/")
        routes.append(path)
        if path == "environment-uploads":
            blobs = json.loads(request.content)["blobs"]
            return httpx.Response(201, json={"upload_id": "u", "expires_at": "x",
                                             "missing": sorted(blobs)})  # fmt: skip
        if path.startswith("environment-uploads/"):
            return httpx.Response(204)
        if path == "environments":
            body = json.loads(request.content)
            base = {"name": body["base"], "sha256": body["project"]["sha256"]}
            failed = {"state": "failed", "error": {"code": "build_failed"}}
            return httpx.Response(
                200, json={"environment_id": "e", "attempt_id": "a", "base": base, **failed}
            )
        return httpx.Response(404)

    # Judging the failed build again takes the rest of the connect's time.
    over, monotonic, late = client_module._over, time.monotonic, [0.0]

    def judging(*args: Any, **kwargs: Any) -> Any:
        result = over(*args, **kwargs)
        if "environments" in routes and late_in == "judging":
            late[0] = 3600.0
        return result

    monkeypatch.setattr(client_module, "_over", judging)
    monkeypatch.setattr(client_module.time, "monotonic", lambda: monotonic() + late[0])
    with (
        LeanWarpCloud(
            "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
        ) as api,
        pytest.raises(ConnectTimeout),
    ):
        if late_in == "checking":
            # Or the retry's own checks do, once the connect judged it in time.
            retry = api.retry_environment

            def retrying(*args: Any, **kwargs: Any) -> Any:
                late[0] = 3600.0
                return retry(*args, **kwargs)

            monkeypatch.setattr(api, "retry_environment", retrying)
        api.connect_environment(tmp_path, retry=True, base_action="new", timeout=30, poll_seconds=0)
    assert not any(route.endswith("/retry") for route in routes)


def test_a_new_base_whose_shared_build_read_other_files_says_it_was_built(
    tmp_path: Path,
) -> None:
    example = Path(__file__).parents[1] / "examples/lean-4.35"
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json", "LeanWarpExample.lean"):
        (tmp_path / name).write_bytes((example / name).read_bytes())
    confirmations = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/leanwarp/")
        if path == "environment-uploads":
            blobs = json.loads(request.content)["blobs"]
            return httpx.Response(201, json={"upload_id": "u", "expires_at": "x",
                                             "missing": sorted(blobs)})  # fmt: skip
        if path.startswith("environment-uploads/"):
            return httpx.Response(204)
        if path == "environments/e/retry":
            return httpx.Response(
                202, json={"state": "building", "environment_id": "e", "attempt_id": "b"}
            )
        if path == "environments/e":
            return httpx.Response(200, json={"state": "ready", "environment_id": "e"})
        body = json.loads(request.content)
        if (confirm := body.get("confirm_environment_id")) is not None:
            # The ready build, shared with another checkout, read another copy of a file.
            confirmations.append(confirm)
            error = {"code": "base_changed", "changed": ["data/input.json"]}
            return httpx.Response(409, json={"error": error})
        base = {"name": body["base"], "sha256": body["project"]["sha256"]}
        failed = {"state": "failed", "error": {"code": "build_failed"}}
        return httpx.Response(
            200, json={"environment_id": "e", "attempt_id": "a", "base": base, **failed}
        )

    with (
        LeanWarpCloud(
            "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
        ) as api,
        pytest.raises(LeanWarpCloudError, match=r"^the new base was built.*no workspace") as error,
    ):
        api.connect_environment(tmp_path, retry=True, base_action="new", timeout=30, poll_seconds=0)
    assert confirmations == ["e"] and error.value.code == "base.changed"
    assert "--new-base" not in str(error.value)


@pytest.mark.parametrize(
    ("edited", "repaired", "action", "retried", "during"),
    [
        (None, False, "new", True, "LeanWarpExample.lean"),
        # A configuration edited while the retry is asked for is connected as it is.
        (None, False, "new", True, "lakefile.toml"),
        ("LeanWarpExample.lean", False, "new", False, None),
        ("lakefile.toml", False, "new", False, None),
        # Edited just after the lost file was offered again.
        (None, True, "new", False, None),
        # A first base's failed build is retried of its own files, unless one is lost:
        # the edited file is not the one it lists.
        ("LeanWarpExample.lean", False, "first", True, None),
        ("LeanWarpExample.lean", True, "first", False, None),
    ],
)
def test_a_new_base_edited_while_failing_is_built_as_it_is_not_retried(
    tmp_path: Path,
    edited: str | None,
    repaired: bool,
    action: str,
    retried: bool,
    during: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    example = Path(__file__).parents[1] / "examples/lean-4.35"
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json", "LeanWarpExample.lean"):
        (tmp_path / name).write_bytes((example / name).read_bytes())
    routes: list[str] = []
    submitted: list[str] = []
    lakefiles: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/leanwarp/")
        routes.append(path)
        if path == "environment-uploads":
            blobs = json.loads(request.content)["blobs"]
            return httpx.Response(201, json={"upload_id": "u", "expires_at": "x",
                                             "missing": sorted(blobs)})  # fmt: skip
        if path.startswith("environment-uploads/"):
            return httpx.Response(204)
        if path == "environments/e/retry":
            # An edit while the retry is asked for is no other build.
            if during is not None:
                source = tmp_path / during
                source.write_text(source.read_text() + "\n\n")
            return httpx.Response(
                202, json={"state": "building", "environment_id": "e", "attempt_id": "b"}
            )
        if path == "environments/e":
            return httpx.Response(200, json={"state": "ready", "environment_id": "e"})
        if path == "environments":
            body = json.loads(request.content)
            submitted.append(body["project"]["sha256"])
            lakefiles.append(body["lakefile"]["sha256"])
            base = {"name": body["base"], "sha256": body["project"]["sha256"]}
            if len(submitted) == 1:
                # The build fails, and the project may be edited meanwhile.
                if edited is not None:
                    source = tmp_path / edited
                    source.write_text(source.read_text() + "\n")
                code = "stored_file_missing" if repaired else "build_failed"
                failed = {"state": "failed", "error": {"code": code}}
                return httpx.Response(
                    200, json={"environment_id": "e", "attempt_id": "a", "base": base, **failed}
                )
            confirming = retried and action == "new" and during != "lakefile.toml"
            assert body.get("confirm_environment_id") == ("e" if confirming else None)
            assert body["base_action"] == ("reuse" if confirming else action)
            ready = {"state": "ready", "error": None}
            return httpx.Response(
                200,
                json={
                    "environment_id": body.get("confirm_environment_id", "e2"),
                    "attempt_id": "b",
                    "base": base,
                    **ready,
                },
            )
        return httpx.Response(404)

    with LeanWarpCloud(
        "secret", base_url="https://cloud.example", transport=httpx.MockTransport(handle)
    ) as api:
        # A connect that may build nothing has no build to retry.
        with pytest.raises(UsageError, match="no build to retry"):
            api.connect_environment(tmp_path, retry=True, base_action="reuse")
        assert routes == []
        # Nor one whose lakefile appears only once that is judged: it is refused
        # before anything is sent.
        with monkeypatch.context() as patch:
            patch.setattr(client_module, "lake_root", lambda _: None)
            if edited is None:
                with pytest.raises(ProjectError, match="appeared, moved or went away"):
                    api.connect_environment(
                        tmp_path, retry=True, base_action="reuse", timeout=30, poll_seconds=0
                    )
                assert routes == []
        upload, uploads = api.upload_project_inputs, []

        def repairing(*args: Any, **kwargs: Any) -> Any:
            # A lost stored file is offered again, and a source is edited just after.
            result = upload(*args, **kwargs)
            uploads.append(len(submitted))
            if uploads.count(1) == 1 and uploads[-1] == 1:
                source = tmp_path / "LeanWarpExample.lean"
                source.write_text(source.read_text() + "\n")
            return result

        if repaired and edited is None:
            api.upload_project_inputs = repairing  # type: ignore[method-assign]
        ready = api.connect_environment(
            tmp_path, retry=True, base_action=action, timeout=30, poll_seconds=0
        )
    confirmed = retried and action == "new" and during != "lakefile.toml"
    assert ready["environment_id"] == ("e" if confirmed else "e2") and len(submitted) == 2
    # Unchanged, the failed build is retried, and connected to as its files were.
    # Edited, its files or its configuration, the project is connected as it is: the
    # old build is not retried as well.
    assert any(route.endswith("/retry") for route in routes) is retried
    # Each submission names the configuration as it then is.
    assert lakefiles[-1] == hashlib.sha256((tmp_path / "lakefile.toml").read_bytes()).hexdigest()
    assert (submitted[0] == submitted[1]) is (
        (retried and edited is None) or edited == "lakefile.toml"
    )
