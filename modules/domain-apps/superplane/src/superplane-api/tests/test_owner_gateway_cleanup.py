"""Physical gateway cleanup requires an exact real SSM command and invocation."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from harness_jobs.identity import OperationRefused

from app.adapters.owner_gateway_cleanup import observed_cleanup
from app.services.nebius_execution import gateway_command


@pytest.fixture
def provider():
    key = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    gateway = dict(
        instance_id="i-01234567890123456",
        vpc_cidr="10.0.0.0/16",
        eni_mac="02:00:00:00:00:01",
    )
    plan = SimpleNamespace(
        hybrid=dict(
            gateway=gateway,
            nodes=[dict(gateway_vpc_ip="10.0.0.10", node_tunnel_ip="10.100.0.2")],
        )
    )
    meta = {
        "steps": {
            "wireguard-node-0": {"result": {"node_public_key": key}},
            "wireguard-gateway-0": {
                "request_id": "original",
                "gateway_instance_id": gateway["instance_id"],
                "node_public_key": key,
            },
        }
    }
    p = SimpleNamespace(
        plan=plan, scope={"operation_id": "original-operation"}, meta=meta
    )
    command, _ = gateway_command(plan, p.scope, meta, 0, remove=True)
    p.record = dict(
        CommandId="cleanup-command",
        DocumentName="AWS-RunShellScript",
        InstanceIds=[gateway["instance_id"]],
        Parameters={"commands": [command], "executionTimeout": ["120"]},
        Status="Success",
    )
    p.invocation = dict(
        CommandId="cleanup-command",
        InstanceId=gateway["instance_id"],
        Status="Success",
        ResponseCode=0,
        StandardOutputContent=json.dumps(
            {"status": "gateway-peer-removed", "shared_gateway_preserved": True}
        ),
    )

    async def aws(service, method, **kwargs):
        assert service == "ssm"
        if method == "list_commands":
            return {"Commands": [p.record]}
        assert method == "get_command_invocation"
        assert kwargs == dict(
            CommandId="cleanup-command", InstanceId=gateway["instance_id"]
        )
        return p.invocation

    p.aws = AsyncMock(side_effect=aws)
    return p


@pytest.mark.parametrize(
    "change",
    [
        None,
        "parameters",
        "target",
        "document",
        "pending",
        "failed-invocation",
        "output",
        "native-metadata",
    ],
)
async def test_receipt_requires_exact_cleanup(provider, change):
    p = provider
    before = copy.deepcopy(p.meta)
    if change == "parameters":
        p.record["Parameters"]["commands"] = ["echo gateway-peer-removed"]
    elif change == "target":
        p.record["InstanceIds"] = ["other"]
    elif change == "document":
        p.record["DocumentName"] = "other"
    elif change == "pending":
        p.record["Status"] = "InProgress"
    elif change == "failed-invocation":
        p.invocation["ResponseCode"] = 1
    elif change == "output":
        p.invocation["StandardOutputContent"] = '{"status":"gateway-peer-removed"}'
    elif change == "native-metadata":
        p.invocation["CommandId"] = "other"
    resource = SimpleNamespace(
        provider_reference="arn:aws:ssm:eu-west-1:123456789012:command/original"
    )
    if change == "native-metadata":
        with pytest.raises(OperationRefused):
            await observed_cleanup(p, resource)
    else:
        assert await observed_cleanup(p, resource) is (change is None)
    assert p.meta == before
    assert all(
        c.args[1] in {"list_commands", "get_command_invocation"}
        for c in p.aws.call_args_list
    )
