"""Observe absent AWS allocations whose original placement never became known.

Only the owner recovery adapter may use this result, after proving that there are
no retained resource identities and that the original provider request is terminal.
An empty scan proves current physical absence, not historical spending or request
completion. No placement, resource membership, or provider mutation is produced.
"""

import asyncio
import re

from botocore.config import Config
from harness_jobs.identity import OperationRefused


CONFIG = Config(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 1})
COLLECTIONS = {
    "instances": ("describe_instances", "Reservations", "Tags"),
    "disks": ("describe_volumes", "Volumes", "Tags"),
    "network_interfaces": (
        "describe_network_interfaces",
        "NetworkInterfaces",
        "TagSet",
    ),
    "spot_requests": (
        "describe_spot_instance_requests",
        "SpotInstanceRequests",
        "Tags",
    ),
    "security_groups": ("describe_security_groups", "SecurityGroups", "Tags"),
}


def require(value, detail):
    if not value:
        raise OperationRefused(f"Owner AWS absence unavailable: {detail}")


def allocation_tags(scope, cluster_name):
    require(scope.get("cluster_name") == cluster_name, "original capacity differs")
    values = {
        "superplane-capacity": cluster_name,
        "superplane-org": scope.get("org_id"),
        "superplane-workspace": scope.get("workspace_id"),
        "superplane-operation": scope.get("operation_id"),
        "superplane-allocation": scope.get("allocation_id"),
    }
    require(
        all(isinstance(v, str) and v for v in values.values()), "original scope missing"
    )
    return values


def enabled_regions(session):
    client = session.client("ec2", region_name=session.region_name, config=CONFIG)
    result = client.describe_regions(AllRegions=True)
    regions = result.get("Regions")
    require(
        isinstance(regions, list) and regions and not result.get("NextToken"),
        "region discovery incomplete",
    )
    selected, seen = [], set()
    for row in regions:
        name, status = row.get("RegionName"), row.get("OptInStatus")
        require(
            isinstance(name, str) and re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d+", name),
            "invalid region",
        )
        require(
            name not in seen
            and status in {"opt-in-not-required", "opted-in", "not-opted-in"},
            "region discovery ambiguous",
        )
        seen.add(name)
        if status != "not-opted-in":
            selected.append(name)
    require(selected, "no enabled regions returned")
    return sorted(selected)


def region_absent(client, region, expected):
    # Select the original capacity, then validate every exact allocation tag.
    # Filtering by all five tags could hide a partially retagged resource.
    filters = [
        {"Name": "tag:superplane-capacity", "Values": [expected["superplane-capacity"]]}
    ]
    for collection, (method, key, tag_field) in COLLECTIONS.items():
        saw_page = False
        for page in client.get_paginator(method).paginate(Filters=filters):
            saw_page = True
            rows = page.get(key)
            require(isinstance(rows, list), f"incomplete {method} in {region}")
            if collection == "instances":
                flattened = []
                for reservation in rows:
                    require(
                        isinstance(reservation.get("Instances"), list),
                        f"incomplete instances in {region}",
                    )
                    flattened.extend(reservation["Instances"])
                rows = flattened
            for row in rows:
                tags = row.get(tag_field, [])
                require(
                    isinstance(tags, list)
                    and all(
                        isinstance(t, dict) and "Key" in t and "Value" in t
                        for t in tags
                    ),
                    f"invalid tags in {region}",
                )
                actual = {tag["Key"]: tag["Value"] for tag in tags}
                require(
                    len(actual) == len(tags)
                    and all(actual.get(k) == v for k, v in expected.items()),
                    f"allocation ownership differs in {region}",
                )
                # Same terminal exclusions as the maintained AWS hybrid inventory.
                if (
                    collection == "instances"
                    and row.get("State", {}).get("Name") == "terminated"
                ):
                    continue
                if collection == "spot_requests" and row.get("State") in {
                    "closed",
                    "cancelled",
                    "failed",
                }:
                    continue
                raise OperationRefused(
                    f"Owner AWS absence unavailable: retained {collection} in {region}"
                )
        require(saw_page, f"incomplete {method} in {region}")


async def absent_inventory(session, scope, cluster_name):
    """Read all enabled regions using the caller's verified human Product session.

    Caller must refuse retained resource IDs without placement, and revalidate
    its current owner consent and native claim before and after this observation.
    """
    expected = allocation_tags(scope, cluster_name)
    try:
        regions = await asyncio.to_thread(enabled_regions, session)
        # boto3 sessions are not thread-safe: construct their clients serially,
        # then parallelize independent requests on those distinct clients.
        clients = await asyncio.to_thread(
            lambda: {
                region: session.client("ec2", region_name=region, config=CONFIG)
                for region in regions
            }
        )
        limit = asyncio.Semaphore(4)

        async def scan(region):
            async with limit:
                await asyncio.to_thread(
                    region_absent, clients[region], region, expected
                )

        # Wait for every started read, including on refusal; leave no background
        # credential use running beyond the request's observation boundary.
        results = await asyncio.gather(
            *(scan(region) for region in regions), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
    except OperationRefused:
        raise
    except Exception as error:
        raise OperationRefused(
            "Owner AWS absence unavailable: incomplete AWS inventory"
        ) from error
    return {
        **{key: [] for key in COLLECTIONS},
        "gpu_clusters": [],
        "provider": "aws",
        "region": None,
        "complete": True,
        "observed_regions": regions,
    }
