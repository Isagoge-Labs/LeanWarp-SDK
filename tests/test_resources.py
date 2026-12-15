from __future__ import annotations

from copy import deepcopy

import httpx
import pytest
from leanwarp_cloud import LeanWarpCloud, LeanWarpCloudError
from leanwarp_cloud.resources import published_worker_resources


def test_published_default_hides_ceilings_retained_catalog_and_maximum_prices():
    catalog = {
        "default_resource_profile": "elastic",
        "idle_seconds": 600,
        "resources": [
            {"name": "large", "minute_microusd": 33161},
            {
                "name": "elastic",
                "billing": "elastic_consumption_v1",
                "cpu_request_cores": 2,
                "cpu_limit_cores": 8,
                "memory_request_mib": 8192,
                "maximum_memory_request_mib": 16384,
                "memory_limit_mib": 65536,
                "customer_cpu_cores": "2",
                "customer_memory_mib": 8192,
                "minimum_minute_microusd": 11898,
                "maximum_minute_microusd": 89069,
                "future_field": {"detail": "retained-catalog-field"},
                "hold_microusd": 222672,
            },
        ],
    }
    original = deepcopy(catalog)
    assert published_worker_resources(catalog) == {
        "idle_seconds": 600,
        "worker": {
            "cpu_request_cores": 2,
            "memory_request_mib": 8192,
            "customer_cpu_cores": "2",
            "customer_memory_mib": 8192,
            "hold_microusd": 222672,
            "usage_based": True,
            "starting_minute_microusd": 11898,
        },
    }
    with LeanWarpCloud(
        "secret",
        base_url="https://api.example",
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=catalog)),
    ) as cloud:
        assert cloud.resources() == original
    assert catalog == original


@pytest.mark.parametrize(
    "catalog",
    [
        {},
        {"resources": [{"name": "large"}]},
        {"default_resource_profile": "missing", "resources": [{"name": "elastic"}]},
        {"default_resource_profile": None, "resources": [{"name": "elastic"}]},
        {
            "default_resource_profile": "elastic",
            "resources": [{"name": "elastic"}, {"name": "elastic"}],
        },
    ],
)
def test_unpublished_or_ambiguous_defaults_fail_clearly(catalog):
    with pytest.raises(LeanWarpCloudError, match="one published worker") as raised:
        published_worker_resources(catalog)
    assert raised.value.code == "worker_pricing_unavailable"
