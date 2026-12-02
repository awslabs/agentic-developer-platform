"""Complete regional absence, never a guessed native AWS placement."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from harness_jobs.identity import OperationRefused

from app.adapters import owner_cleanup_aws_inventory as inventory


SCOPE = dict(
    org_id="org",
    workspace_id="workspace",
    operation_id="operation",
    allocation_id="allocation",
    cluster_name="capacity",
)


class Client:
    def __init__(self):
        self.pages = {
            method: [{key: []}] for method, key, _ in inventory.COLLECTIONS.values()
        }
        self.calls = []

    def get_paginator(self, method):
        def paginate(**arguments):
            self.calls.append((method, arguments))
            for page in self.pages[method]:
                if isinstance(page, Exception):
                    raise page
                yield page

        return SimpleNamespace(paginate=paginate)


class Session:
    region_name = "eu-west-1"

    def __init__(self):
        self.regions = [
            {"RegionName": "eu-west-1", "OptInStatus": "opt-in-not-required"},
            {"RegionName": "ap-east-1", "OptInStatus": "opted-in"},
            {"RegionName": "ap-east-2", "OptInStatus": "not-opted-in"},
        ]
        self.clients = {name: Client() for name in ["eu-west-1", "ap-east-1"]}
        self.clients["eu-west-1"].describe_regions = self.describe_regions

    def describe_regions(self, **arguments):
        assert arguments == {"AllRegions": True}
        return {"Regions": self.regions}

    def client(self, service, *, region_name, config):
        assert service == "ec2"
        assert config.retries["total_max_attempts"] == 1
        return self.clients[region_name]


def tagged(**values):
    return {
        "Tags": [
            {"Key": k, "Value": v}
            for k, v in inventory.allocation_tags(SCOPE, "capacity").items()
        ],
        **values,
    }


async def test_all_enabled_regions_and_every_collection_are_paginated():
    session = Session()
    for client in session.clients.values():
        for method, key, _ in inventory.COLLECTIONS.values():
            client.pages[method].append({key: []})
    result = await inventory.absent_inventory(session, SCOPE, "capacity")
    assert result["complete"] is True and result["region"] is None
    assert result["observed_regions"] == ["ap-east-1", "eu-west-1"]
    assert all(result[key] == [] for key in [*inventory.COLLECTIONS, "gpu_clusters"])
    for client in session.clients.values():
        assert len(client.calls) == 5
        assert all(
            arguments
            == {
                "Filters": [{"Name": "tag:superplane-capacity", "Values": ["capacity"]}]
            }
            for _, arguments in client.calls
        )


@pytest.mark.parametrize("collection", list(inventory.COLLECTIONS))
async def test_resource_on_later_page_in_opted_in_region_refuses(collection):
    session = Session()
    method, key, tag_field = inventory.COLLECTIONS[collection]
    row = tagged(
        State={"Name": "running"} if collection == "instances" else "available"
    )
    if tag_field == "TagSet":
        row["TagSet"] = row.pop("Tags")
    rows = [{"Instances": [row]}] if collection == "instances" else [row]
    session.clients["ap-east-1"].pages[method].append({key: rows})
    with pytest.raises(OperationRefused, match=f"retained {collection} in ap-east-1"):
        await inventory.absent_inventory(session, SCOPE, "capacity")


async def test_only_maintained_terminal_states_are_ignored():
    session = Session()
    client = session.clients["ap-east-1"]
    client.pages["describe_instances"] = [
        {"Reservations": [{"Instances": [tagged(State={"Name": "terminated"})]}]}
    ]
    client.pages["describe_spot_instance_requests"] = [
        {
            "SpotInstanceRequests": [
                tagged(State=state) for state in ("closed", "cancelled", "failed")
            ]
        }
    ]
    assert (await inventory.absent_inventory(session, SCOPE, "capacity"))["complete"]


@pytest.mark.parametrize("state", ["open", "active", "disabled", "unknown"])
async def test_nonterminal_spot_request_refuses(state):
    session = Session()
    session.clients["ap-east-1"].pages["describe_spot_instance_requests"] = [
        {"SpotInstanceRequests": [tagged(State=state)]}
    ]
    with pytest.raises(OperationRefused, match="retained spot_requests"):
        await inventory.absent_inventory(session, SCOPE, "capacity")


async def test_even_terminal_rows_require_exact_allocation_tags():
    session = Session()
    row = tagged(State={"Name": "terminated"})
    row["Tags"][1]["Value"] = "other-org"
    session.clients["ap-east-1"].pages["describe_instances"] = [
        {"Reservations": [{"Instances": [row]}]}
    ]
    with pytest.raises(OperationRefused, match="ownership differs"):
        await inventory.absent_inventory(session, SCOPE, "capacity")


@pytest.mark.parametrize("failure", [RuntimeError("access denied"), {}])
async def test_partial_or_failed_regional_inventory_cannot_claim_absence(failure):
    session = Session()
    session.clients["ap-east-1"].pages["describe_volumes"].append(failure)
    with pytest.raises(OperationRefused, match="incomplete"):
        await inventory.absent_inventory(session, SCOPE, "capacity")


async def test_missing_pagination_response_cannot_claim_absence():
    session = Session()
    session.clients["ap-east-1"].pages["describe_volumes"] = []
    with pytest.raises(OperationRefused, match="incomplete"):
        await inventory.absent_inventory(session, SCOPE, "capacity")


@pytest.mark.parametrize("problem", ["empty", "unknown", "duplicate"])
async def test_region_discovery_must_be_complete_and_unambiguous(problem):
    session = Session()
    if problem == "empty":
        session.regions = []
    elif problem == "unknown":
        session.regions[0]["OptInStatus"] = "unknown"
    else:
        session.regions.append(deepcopy(session.regions[0]))
    with pytest.raises(OperationRefused):
        await inventory.absent_inventory(session, SCOPE, "capacity")


async def test_original_cluster_scope_cannot_be_retargeted():
    with pytest.raises(OperationRefused, match="capacity differs"):
        await inventory.absent_inventory(Session(), SCOPE, "other")
