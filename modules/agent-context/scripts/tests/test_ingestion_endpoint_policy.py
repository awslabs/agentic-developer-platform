import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

import pytest

SPEC = importlib.util.spec_from_file_location(
    "endpoint_policy", Path(__file__).parents[1] / "ingestion-endpoint-policy.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def clients():
    eks, ec2 = MagicMock(), MagicMock()
    eks.describe_cluster.return_value = {"cluster": {"resourcesVpcConfig": {"vpcId": "vpc-target"}}}
    ec2.get_paginator.return_value.paginate.return_value = [
        {
            "VpcEndpoints": [
                {
                    "VpcId": "vpc-target",
                    "ServiceName": "com.amazonaws.us-east-1.sts",
                    "VpcEndpointType": "Interface",
                    "State": "available",
                    "NetworkInterfaceIds": ["eni-1"],
                }
            ]
        }
    ]
    ec2.describe_network_interfaces.return_value = {
        "NetworkInterfaces": [
            {
                "NetworkInterfaceId": "eni-1",
                "VpcId": "vpc-target",
                "PrivateIpAddress": "10.0.10.185",
            }
        ]
    }
    return eks, ec2


def test_only_verified_endpoint_host_on_tls_is_allowed():
    eks, ec2 = clients()
    policy = MODULE.render(eks, ec2, "cluster", "us-east-1", "agent-context")
    assert policy["spec"]["egress"] == [
        {
            "to": [{"ipBlock": {"cidr": "10.0.10.185/32"}}],
            "ports": [{"protocol": "TCP", "port": 443}],
        }
    ]
    assert policy["spec"]["podSelector"]["matchLabels"]["adp.io/ingestion-isolation"] == "v1"
    filters = ec2.get_paginator.return_value.paginate.call_args.kwargs["Filters"]
    assert filters == [
        {"Name": "vpc-id", "Values": ["vpc-target"]},
        {
            "Name": "service-name",
            "Values": ["com.amazonaws.us-east-1.sts", "com.amazonaws.us-east-1.sqs"],
        },
    ]


@pytest.mark.parametrize(
    "field,value",
    [("VpcId", "vpc-other"), ("ServiceName", "com.amazonaws.us-east-1.rds"), ("State", "pending")],
)
def test_rejects_unverified_endpoints(field, value):
    eks, ec2 = clients()
    ec2.get_paginator.return_value.paginate.return_value[0]["VpcEndpoints"][0][field] = value
    with pytest.raises(ValueError):
        MODULE.render(eks, ec2, "cluster", "us-east-1", "agent-context")


def test_missing_interface_fails_closed():
    eks, ec2 = clients()
    ec2.describe_network_interfaces.return_value = {"NetworkInterfaces": []}
    with pytest.raises(ValueError):
        MODULE.render(eks, ec2, "cluster", "us-east-1", "agent-context")


def test_public_aws_requires_no_private_exception():
    eks, ec2 = clients()
    ec2.get_paginator.return_value.paginate.return_value = [{"VpcEndpoints": []}]
    assert MODULE.render(eks, ec2, "cluster", "us-east-1", "agent-context")["spec"]["egress"] == []
    ec2.describe_network_interfaces.assert_not_called()
