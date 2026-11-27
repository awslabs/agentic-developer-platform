import copy
import importlib.util
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location(
    "hybrid_api_routes", Path(__file__).parents[1] / "check_hybrid_api_routes.py"
)
routes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(routes)


@pytest.fixture
def scenario():
    table, eni, instance = (
        "rtb-00000000000000001",
        "eni-00000000000000001",
        "i-00000000000000001",
    )
    inputs = {
        "region": "us-east-1",
        "account_id": "444455556666",
        "cluster_name": "example",
        "hybrid_execution": {"gateway_instance_id": instance},
        "hybrid_api_return_routes": {
            "gateway_eni_id": eni,
            "route_table_ids": [table],
            "tunnel_cidrs": ["10.100.0.4/32"],
        },
    }
    cluster = {
        "arn": "arn:aws:eks:us-east-1:444455556666:cluster/example",
        "resourcesVpcConfig": {"vpcId": "vpc-example", "subnetIds": ["subnet-example"]},
    }
    interface = {
        "NetworkInterfaceId": eni,
        "OwnerId": inputs["account_id"],
        "VpcId": "vpc-example",
        "Status": "in-use",
        "SourceDestCheck": False,
        "Attachment": {"InstanceId": instance, "Status": "attached"},
    }
    tables = [
        {
            "RouteTableId": table,
            "VpcId": "vpc-example",
            "Associations": [{"SubnetId": "subnet-example"}],
            "Routes": [
                {
                    "DestinationCidrBlock": "10.100.0.0/24",
                    "NetworkInterfaceId": "eni-old",
                    "State": "active",
                }
            ],
        }
    ]
    after = {
        "route_table_id": table,
        "destination_cidr_block": "10.100.0.4/32",
        "network_interface_id": eni,
    }
    plan = {
        "variables": {k: {"value": copy.deepcopy(v)} for k, v in inputs.items()},
        "resource_changes": [
            {
                "address": f'aws_route.hybrid_api_return["{table}|10.100.0.4/32"]',
                "change": {"actions": ["create"], "before": None, "after": after},
            }
        ],
    }
    return inputs, plan, cluster, interface, tables


def test_adds_only_specific_return_route_without_claiming_shared_prefix(scenario):
    before = copy.deepcopy(scenario)
    assert routes.check(*scenario)["route_count"] == 1
    assert scenario == before


@pytest.mark.parametrize("target", ["eni-old", "eni-00000000000000001"])
def test_refuses_foreign_exact_route_even_when_target_matches(scenario, target):
    scenario[4][0]["Routes"].append(
        {
            "DestinationCidrBlock": "10.100.0.4/32",
            "NetworkInterfaceId": target,
            "State": "active",
        }
    )
    with pytest.raises(ValueError, match="outside this state"):
        routes.check(*scenario)


def test_repeat_is_valid_only_for_state_owned_active_route(scenario):
    change = scenario[1]["resource_changes"][0]["change"]
    change.update(actions=["no-op"], before=copy.deepcopy(change["after"]))
    scenario[4][0]["Routes"].append(
        {
            "DestinationCidrBlock": "10.100.0.4/32",
            "NetworkInterfaceId": scenario[3]["NetworkInterfaceId"],
            "State": "active",
        }
    )
    assert routes.check(*scenario)["route_count"] == 1
    scenario[4][0]["Routes"][-1]["State"] = "blackhole"
    with pytest.raises(ValueError, match="Retained route"):
        routes.check(*scenario)


@pytest.mark.parametrize(
    "cidr", ["10.100.0.0/24", "0.0.0.0/0", "2001:db8::1/128", "8.8.8.8/32"]
)
def test_rejects_broader_or_public_routes(scenario, cidr):
    scenario[0]["hybrid_api_return_routes"]["tunnel_cidrs"] = [cidr]
    with pytest.raises(ValueError):
        routes.check(*scenario)


@pytest.mark.parametrize("actions", [["update"], ["delete"], ["delete", "create"]])
def test_refuses_replacing_retained_route(scenario, actions):
    scenario[1]["resource_changes"][0]["change"]["actions"] = actions
    with pytest.raises(ValueError, match="replacement"):
        routes.check(*scenario)


def test_refuses_unrelated_iam_change(scenario):
    scenario[1]["resource_changes"].append(
        {"address": "aws_iam_policy.hybrid[0]", "change": {"actions": ["update"]}}
    )
    with pytest.raises(ValueError, match="unrelated"):
        routes.check(*scenario)


def test_checks_live_eni_identity_and_forwarding(scenario):
    scenario[3]["SourceDestCheck"] = True
    with pytest.raises(ValueError, match="forwarding"):
        routes.check(*scenario)


def test_refuses_unrelated_subnet_route_table(scenario):
    scenario[4][0]["Associations"] = [{"SubnetId": "subnet-other"}]
    with pytest.raises(ValueError, match="API subnet"):
        routes.check(*scenario)


def test_handles_api_subnet_using_main_table(scenario):
    scenario[4][0]["Associations"] = [{"Main": True}]
    assert routes.check(*scenario)["route_count"] == 1


def test_refuses_saved_plan_target_tampering(scenario):
    scenario[1]["resource_changes"][0]["change"]["after"]["network_interface_id"] = (
        "eni-other"
    )
    with pytest.raises(ValueError, match="target differs"):
        routes.check(*scenario)


def test_requires_every_selected_route(scenario):
    scenario[1]["resource_changes"] = []
    with pytest.raises(ValueError, match="omits"):
        routes.check(*scenario)


def test_computed_eni_attachment_requires_unchanged_separate_state_owner(scenario):
    attachment = {
        "attachment_id": "attachment-example",
        "device_index": 1,
        "instance_id": "instance-example",
        "network_card_index": 0,
        "network_interface_id": "eni-example",
        "status": "attached",
    }
    before = {"id": "eni-example", "attachment": [], "source_dest_check": False}
    after = {
        **before,
        "attachment": [
            {
                "attachment_id": "attachment-example",
                "device_index": 1,
                "instance": "instance-example",
                "network_card_index": 0,
            }
        ],
    }
    scenario[1]["resource_drift"] = [
        {
            "address": "aws_network_interface.hybrid_gateway[0]",
            "change": {"actions": ["update"], "before": before, "after": after},
        }
    ]
    for address, value in [
        ("aws_network_interface.hybrid_gateway[0]", after),
        ("aws_network_interface_attachment.hybrid_gateway[0]", attachment),
    ]:
        scenario[1]["resource_changes"].append(
            {
                "address": address,
                "change": {
                    "actions": ["no-op"],
                    "before": copy.deepcopy(value),
                    "after": value,
                },
            }
        )
    assert routes.check(*scenario)["route_count"] == 1
    scenario[1]["resource_drift"][0]["change"]["before"]["source_dest_check"] = True
    with pytest.raises(ValueError, match="state drift"):
        routes.check(*scenario)


def test_unowned_attachment_drift_is_not_adopted(scenario):
    scenario[1]["resource_drift"] = [
        {
            "address": "aws_network_interface.hybrid_gateway[0]",
            "change": {
                "actions": ["update"],
                "before": {"attachment": []},
                "after": {"attachment": [{}]},
            },
        }
    ]
    with pytest.raises(ValueError, match="state drift"):
        routes.check(*scenario)
