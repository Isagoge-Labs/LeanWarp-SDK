"""The published worker shown by ordinary CLI and MCP commands."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .errors import LeanWarpCloudError


def published_worker_resources(catalog: Mapping[str, Any]) -> dict[str, Any]:
    """Project one default; retain the raw catalog in LeanWarpCloud.resources()."""
    name = catalog.get("default_resource_profile")
    resources = catalog.get("resources")
    if not isinstance(name, str) or not isinstance(resources, list):
        raise _unavailable()
    selected = [row for row in resources if isinstance(row, dict) and row.get("name") == name]
    if len(selected) != 1:
        raise _unavailable()
    row = selected[0]
    usage_based = _usage_based(row)
    worker = {
        field: row[field]
        for field in (
            "cpu_request_cores",
            "memory_request_mib",
            "customer_cpu_cores",
            "customer_memory_mib",
            "hold_microusd",
        )
        if field in row
    }
    worker["usage_based"] = usage_based
    quote = starting_minute_microusd(row)
    if quote is not None:
        worker["starting_minute_microusd"] = quote
    result: dict[str, Any] = {"worker": worker}
    if "idle_seconds" in catalog:
        result["idle_seconds"] = catalog["idle_seconds"]
    return result


def build_hold(catalog: Mapping[str, Any]) -> int:
    """The service builds projects on the first usage-based profile it publishes."""
    rows = catalog.get("resources")
    if not isinstance(rows, list):
        raise _unavailable()
    for row in rows:
        if isinstance(row, dict) and _usage_based(row):
            hold = row.get("hold_microusd")
            if type(hold) is int and hold > 0:
                return hold
            break
    raise _unavailable()


def starting_minute_microusd(row: Mapping[str, Any]) -> Any:
    """A price list row's minute price: a usage-based worker's starting one."""
    return row.get("minimum_minute_microusd" if _usage_based(row) else "minute_microusd")


def _usage_based(row: Mapping[str, Any]) -> bool:
    return row.get("billing") == "elastic_consumption_v1"


def _unavailable() -> LeanWarpCloudError:
    return LeanWarpCloudError(
        502,
        "worker_pricing_unavailable",
        "LeanWarp did not identify one published worker; retry resources later.",
    )
