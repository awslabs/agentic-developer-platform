"""Use multiple existing gateway interfaces without changing the node scripts."""

from copy import deepcopy
import base64
import json
import shlex
from types import SimpleNamespace

import pytest
from app.services.nebius_execution import (
    allowed_action,
    gateway_submit,
    node_input,
    verify_gateway_interfaces,
)
from harness_jobs.identity import OperationRefused
from superplane_executor.nebius_hybrid_plan import validate
from tests.test_nebius_deployment_plan import hybrid_fixture


def connected_gateway(count=4):
    hybrid = hybrid_fixture(count)
    for node in hybrid["nodes"][-2:]:
        node["gateway_interface"] = {
            "eni_id": "eni-00000000000000002",
            "eni_mac": "00:11:22:33:44:66",
        }
    interfaces = {}
    for node in hybrid["nodes"]:
        selected = node.get("gateway_interface", hybrid["gateway"])
        actual = interfaces.setdefault(
            selected["eni_id"],
            {
                "NetworkInterfaceId": selected["eni_id"],
                "Attachment": {"InstanceId": hybrid["gateway"]["instance_id"]},
                "MacAddress": selected["eni_mac"],
                "SourceDestCheck": False,
                "PrivateIpAddresses": [],
            },
        )
        actual["PrivateIpAddresses"].append(
            {"PrivateIpAddress": node["gateway_vpc_ip"]}
        )
    return hybrid, list(interfaces.values())


@pytest.mark.parametrize("count", [4, 8])
def test_roster_can_use_multiple_interfaces_on_one_gateway(count):
    hybrid, interfaces = connected_gateway(count)
    validate(hybrid, count, "arn:aws:eks:us-east-1:000000000002:cluster/example")
    verify_gateway_interfaces(hybrid, interfaces)
    assert allowed_action(f"join-node-{count - 1}")
    assert allowed_action(f"cleanup-node-{count - 1}")
    from app.routers.proxy import DirectCapacityAction

    assert DirectCapacityAction(action="cleanup-node-12").action == "cleanup-node-12"


@pytest.mark.parametrize("change", ["host", "mac", "ip", "missing", "duplicate"])
def test_each_interface_and_address_is_verified(change):
    hybrid, interfaces = connected_gateway()
    if change == "host":
        interfaces[1]["Attachment"]["InstanceId"] = "i-00000000000000009"
    elif change == "mac":
        interfaces[1]["MacAddress"] = interfaces[0]["MacAddress"]
    elif change == "ip":
        interfaces[1]["PrivateIpAddresses"] = []
    elif change == "missing":
        interfaces.pop()
    else:
        interfaces[1] = deepcopy(interfaces[0])
    with pytest.raises(OperationRefused):
        verify_gateway_interfaces(hybrid, interfaces)


async def test_node_script_receives_addresses_without_gateway_interface_metadata():
    hybrid, _ = connected_gateway()
    provider = SimpleNamespace(
        plan=SimpleNamespace(hybrid=hybrid), scope={"operation_id": "operation"}
    )
    result = await node_input(
        provider, SimpleNamespace(operation_kind="wireguard-node-3"), 3
    )
    assert result["gateway_vpc_ip"] == hybrid["nodes"][3]["gateway_vpc_ip"]
    assert result["node_tunnel_ip"] == hybrid["nodes"][3]["node_tunnel_ip"]
    assert "gateway_interface" not in result


@pytest.mark.parametrize("remove", [False, True])
async def test_gateway_join_and_cleanup_use_selected_interface(remove):
    hybrid, _ = connected_gateway()
    captured = []

    async def save(*args):
        pass

    async def aws(service, action, **kwargs):
        assert (service, action) == ("ssm", "send_command")
        assert kwargs["InstanceIds"] == [hybrid["gateway"]["instance_id"]]
        captured.append(
            json.loads(
                base64.b64decode(shlex.split(kwargs["Parameters"]["commands"][0])[2])
            )
        )
        return {"Command": {"CommandId": "00000000-0000-4000-8000-000000000001"}}

    provider = SimpleNamespace(
        plan=SimpleNamespace(hybrid=hybrid, cluster_region="us-east-1"),
        scope={"operation_id": "operation"},
        meta={
            "steps": {
                "wireguard-node-3": {
                    "result": {"node_public_key": base64.b64encode(b"x" * 32).decode()}
                }
            }
        },
        save=save,
        remember=save,
        aws=aws,
    )
    await gateway_submit(
        provider,
        SimpleNamespace(
            operation_kind="cleanup-node-3" if remove else "wireguard-gateway-3"
        ),
        3,
        remove=remove,
    )
    assert (
        captured[0]["gateway_eni_mac"]
        == hybrid["nodes"][3]["gateway_interface"]["eni_mac"]
    )
    assert captured[0]["action"] == ("remove" if remove else "add")
    assert "gateway_interface" not in captured[0]
