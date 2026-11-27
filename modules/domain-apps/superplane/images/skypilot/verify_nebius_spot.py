"""Capture real SDK requests from installed SkyPilot without any provider calls."""

import json
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch


def verify():
    from sky.provision.nebius import utils

    compute = utils.nebius.compute()
    service = Mock()
    service.get_by_name.return_value = NS(
        metadata=NS(id="computeinstance-example"),
        status=NS(state=NS(name="STARTING")),
    )
    api = NS(**{name: getattr(compute, name) for name in dir(compute)})
    api.InstanceServiceClient = lambda sdk: service
    requests = []
    with (
        patch.object(utils.nebius, "compute", return_value=api),
        patch.object(utils.nebius, "sdk", return_value=None),
        patch.object(utils.nebius, "sync_call", side_effect=lambda result: result),
        patch.object(utils, "get_project_by_region", return_value="project-example"),
        patch.object(utils, "get_subnet_id", return_value="vpcsubnet-example"),
        patch.object(utils.uuid, "uuid4", return_value=NS(hex="0" * 32)),
    ):
        for spot in (False, True):
            assert (
                utils.launch(
                    cluster_name_on_cloud="example-cluster",
                    node_type="head",
                    platform="gpu-h100-sxm",
                    preset="1gpu-16vcpu-200gb",
                    region="eu-north1",
                    image_id_or_family="computeimage-example",
                    disk_size=200,
                    user_data="#cloud-config\n{}\n",
                    associate_public_ip_address=True,
                    filesystems=[],
                    disk_tier=str(utils.resources_utils.DiskTier.MEDIUM),
                    use_spot=spot,
                    security_group_ids=["vpcsecuritygroup-example"],
                )
                == "computeinstance-example"
            )
            request = service.create.call_args.args[0]
            # Check the serialized protobuf, not just constructor kwargs.
            roundtrip = type(request).FromString(request.SerializeToString())
            spec = roundtrip.spec
            assert spec.HasField("preemptible") is spot
            assert spec.WhichOneof("pricing_model") == (
                "follows_spot_price" if spot else None
            )
            if spot:
                assert spec.recovery_policy == compute.InstanceRecoveryPolicy.FAIL
                assert (
                    spec.preemptible.on_preemption
                    == compute.PreemptibleSpec.PreemptionPolicy.STOP
                )
                # No deprecated priority or other unrequested preemption fields.
                expected = compute.PreemptibleSpec(
                    on_preemption=compute.PreemptibleSpec.PreemptionPolicy.STOP
                )
                assert (
                    spec.preemptible.SerializeToString() == expected.SerializeToString()
                )
            requests.append(roundtrip)

    # On-demand and Spot differ only in their explicitly requested policy.
    for field in ("preemptible", "follows_spot_price", "recovery_policy"):
        requests[1].spec.ClearField(field)
    assert requests[0].SerializeToString(deterministic=True) == requests[
        1
    ].SerializeToString(deterministic=True)
    assert service.create.call_count == 2
    return {
        "spot_pricing": "follows_spot_price",
        "on_demand_unchanged": True,
        "provider_calls": 0,
    }


if __name__ == "__main__":
    print(json.dumps(verify(), sort_keys=True))
