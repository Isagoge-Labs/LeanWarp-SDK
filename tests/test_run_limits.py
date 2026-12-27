"""Releasing results and waiting on many operations."""

from __future__ import annotations

import httpx
import pytest
from leanwarp_cloud import LeanWarpCloud, UsageError


def client(handle: object) -> LeanWarpCloud:
    return LeanWarpCloud(
        "secret",
        base_url="https://cloud.example",
        transport=httpx.MockTransport(handle),  # type: ignore[arg-type]
        retries=2,
    )


def test_deleting_a_result_is_resent_and_repeating_it_succeeds() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ConnectError("lost", request=request)
        return httpx.Response(204)

    with client(handle) as api:
        assert api.delete_operation("op-1") is None
    assert [(r.method, r.url.path) for r in requests] == [
        ("DELETE", "/v1/leanwarp/operations/op-1")
    ] * 2


def test_waiting_on_many_operations_is_one_bounded_request() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"operations": [{"operation_id": "a"}], "unread": ["b"]})

    with client(handle) as api:
        found = api.wait_operations(["a", "b"], wait_seconds=5)
        assert found["unread"] == ["b"]
        for bad in ([], ["x"] * 101, ["a,b"]):
            with pytest.raises(UsageError):
                api.wait_operations(bad)
        with pytest.raises(UsageError):
            api.wait_operations(["a"], wait_seconds=21)
    (request,) = requests
    assert request.url.path == "/v1/leanwarp/operations"
    assert request.url.params["ids"] == "a,b" and request.url.params["wait_seconds"] == "5.000"
