"""Hybrid registration cannot silently omit the approved remote CIDRs."""

from types import SimpleNamespace

import pytest
from botocore.session import get_session
from botocore.validate import validate_parameters
from harness_jobs.identity import OperationRefused
from network_support import ACCOUNT, AWS, HOME, REMOTE, policy, side
from superplane_executor.network_runtime import Network, require_hybrid_ranges


def test_registered_hybrid_ranges_allow_retained_shared_cidrs():
    remote = side(2)
    cluster = {
        "remoteNetworkConfig": {
            "remoteNodeNetworks": [{"cidrs": ["10.8.0.0/24", remote["node_cidr"]]}],
            "remotePodNetworks": [{"cidrs": ["10.18.0.0/16", remote["pod_cidr"]]}],
        }
    }
    validate_parameters(
        cluster, get_session().get_service_model("eks").shape_for("Cluster")
    )
    require_hybrid_ranges(cluster, remote)


@pytest.mark.parametrize(
    "configured",
    [
        None,
        {},
        {"remoteNodeNetworks": ["10.2.0.0/24"]},
        {"remoteNodeNetworks": ["10.3.0.0/24"], "remotePodNetworks": ["10.12.0.0/16"]},
        {"remoteNodeNetworks": ["10.2.0.0/24"], "remotePodNetworks": ["10.13.0.0/16"]},
        {
            "remoteNodeNetworks": ["10.2.0.0/24"] * 2,
            "remotePodNetworks": ["10.12.0.0/16"],
        },
        {
            "remoteNodeNetworks": [{"cidrs": ["10.3.0.0/24"]}],
            "remotePodNetworks": [{"cidrs": ["10.12.0.0/16"]}],
        },
        {
            "remoteNodeNetworks": [{"cidrs": ["10.2.0.0/24"]}],
            "remotePodNetworks": [{"cidrs": ["10.13.0.0/16"]}],
        },
        {
            "remoteNodeNetworks": [{"cidrs": ["10.2.0.0/24"] * 2}],
            "remotePodNetworks": [{"cidrs": ["10.12.0.0/16"]}],
        },
    ],
)
def test_registered_hybrid_requires_both_original_ranges(configured):
    with pytest.raises(OperationRefused, match="hybrid network ranges"):
        require_hybrid_ranges({"remoteNetworkConfig": configured}, side(2))


@pytest.mark.parametrize("spot_only", [True, False])
@pytest.mark.parametrize("mode", ["approved", "missing", "wrong"])
async def test_network_preflight_reads_live_hybrid_ranges_before_dns(mode, spot_only):
    selected = SimpleNamespace(
        spot_only=spot_only,
        cluster_region=HOME,
        network=policy("fixture-cluster"),
        data={
            "cluster_arn": f"arn:aws:eks:{HOME}:{ACCOUNT}:cluster/test",
            "endpoint": "https://test.eks.amazonaws.com",
            "certificate_authority": "fixture-ca",
        },
    )
    runtime = object.__new__(Network)
    runtime.plan = selected
    runtime.home = side(1)
    runtime.account = ACCOUNT
    provider = AWS()
    dns_reads = []

    async def sdk(region, service, method, **arguments):
        response = getattr(provider.client(service, region_name=region), method)(
            **arguments
        )
        if service == "eks" and mode == "missing":
            response["cluster"].pop("remoteNetworkConfig", None)
        elif service == "eks":
            response["cluster"]["remoteNetworkConfig"] = {
                "remoteNodeNetworks": [{"cidrs": [side(2)["node_cidr"]]}],
                "remotePodNetworks": [
                    {
                        "cidrs": [
                            "10.99.0.0/16" if mode == "wrong" else side(2)["pod_cidr"]
                        ]
                    }
                ],
            }
        return response

    async def dns(region, config):
        dns_reads.append(region)

    runtime.sdk = sdk
    runtime.dns = dns
    if mode == "approved":
        await runtime.prerequisites(REMOTE)
        assert dns_reads == [REMOTE]
    else:
        with pytest.raises(OperationRefused, match="hybrid network ranges"):
            await runtime.prerequisites(REMOTE)
        assert not dns_reads
    assert not any(
        method.startswith(("create_", "run_", "modify_"))
        for _, method, _ in provider.calls
    )
