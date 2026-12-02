"""AWS remote-region admission and target-region dependency boundaries."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from harness_jobs.identity import OperationRefused
from superplane_contracts.registered_profiles import valid_profile
from superplane_executor.deployment_plan import validate_request

from app.services.aws_hybrid_execution import IssueAWSHybridProvider
from app.services.nebius_execution import NebiusFinalizer
from app.services.registered_dispatch import RegisteredDispatchRefused, approved_preview
from app.services.registered_profiles import render_registered_profiles
from tests.test_nebius_deployment_plan import hybrid_fixture
from tests.test_registered_dispatch import registered_scope


def aws_scope(tmp_path):
    _, handoff, scope, target, _ = registered_scope(tmp_path)
    plan = scope["profile"]["plan"]
    for key in ("network", "node_bootstrap"):
        plan.pop(key)
    plan.update(bootstrap_mode="skypilot-hybrid", hybrid=hybrid_fixture(1))
    plan["regions"] = [plan["regions"][1]]
    plan.update(accelerators=["L4:1"], max_gpus_per_node=1, physical_gpus=1)
    handoff["operation"].update(
        allowed_regions=["us-east-1"], join_path_by_region={"us-east-1": "hybrid"}
    )
    handoff["task"]["resources"]["any_of"] = [
        {"cloud": "aws", "region": "us-east-1", "accelerators": {"L4": 1}}
    ]
    scope["execution_mode"] = "issue-agent"
    scope["profile_path"].write_text(
        render_registered_profiles("org-a", "adp-a", {"gpu": scope["profile"]})
    )
    return handoff, scope, target


def preview(handoff, scope, target):
    return approved_preview(
        handoff,
        target=target,
        name="model-server",
        model_options=scope["profile"]["plan"]["model_options"],
        **scope,
    )


def test_aws_hybrid_preview_binds_compute_region_and_original_target(tmp_path):
    handoff, scope, target = aws_scope(tmp_path)
    result = preview(handoff, scope, target)
    parameters = result.request.parameters
    assert parameters["provider"] == "aws"
    assert parameters["registered_bootstrap"] == "skypilot-hybrid"
    assert "registered_compute_connection" not in parameters
    assert parameters["registered_regions"] == '["us-east-1"]'
    parsed = validate_request(
        result.request,
        target,
        org_id=scope["principal"].org_id,
        workspace_id=scope["principal"].workspace_id,
    )
    assert parsed.cluster_region == "us-west-2"
    assert parsed.join_path("us-east-1") == "hybrid"
    assert parsed.hybrid == scope["profile"]["plan"]["hybrid"]
    kinds = [
        step["operation_kind"] for step in json.loads(parameters["execution_steps"])
    ]
    assert kinds == [
        "launch",
        "wireguard-node-0",
        "wireguard-gateway-0",
        "join-node-0",
        "finalize-node-0",
        "delete_cluster",
        "cleanup-node-0",
    ]
    assert {step["provider"] for step in parsed.steps} == {"aws"}
    provider = object.__new__(IssueAWSHybridProvider)
    provider.plan = parsed
    assert (
        provider.launch_config()["aws"]["remote_identity"]
        == parsed.region_bindings[0]["instance_profile"]
    )
    assert provider.compute_region == "us-east-1"


@pytest.mark.parametrize(
    "change",
    [
        "native",
        "multiple",
        "foreign-account",
        "foreign-region",
        "unapproved-profile",
        "retain",
    ],
)
def test_remote_candidate_cannot_change_admitted_target_or_cleanup(tmp_path, change):
    handoff, scope, target = aws_scope(tmp_path)
    if change == "native":
        scope["profile"]["plan"]["bootstrap_mode"] = "skypilot-native"
    elif change == "multiple":
        scope["profile"]["plan"]["regions"] *= 2
    elif change == "foreign-account":
        target["provider_account_id"] = "000000000003"
    elif change == "foreign-region":
        handoff["operation"]["eks_region"] = "us-east-1"
    elif change == "unapproved-profile":
        scope["profile_id"] = "another-region"
    elif change == "retain":
        handoff["operation"]["retention"] = "retain"
    with pytest.raises((RegisteredDispatchRefused, OperationRefused)):
        preview(handoff, scope, target)


def test_installed_contract_accepts_generic_gpu_but_rejects_wrong_join_mode(tmp_path):
    _, scope, _ = aws_scope(tmp_path)
    for name in ("L4", "A10G", "V100", "H100"):
        changed = deepcopy(scope["profile"])
        changed["plan"]["accelerators"] = [name + ":1"]
        assert valid_profile(changed)
    for change in (
        {"compute_connection": {}},
        {"node_bootstrap": {}},
        {"accelerators": ["L4:9"]},
        {"hybrid": {}},
        {"physical_gpus": 2},
    ):
        changed = deepcopy(scope["profile"])
        changed["plan"].update(change)
        assert not valid_profile(changed)


async def test_ssm_and_eks_clients_use_target_region_independently_of_compute():
    calls = []
    cloud = SimpleNamespace(describe_cluster=lambda **kw: {"cluster": kw})
    session = SimpleNamespace(
        client=lambda service, region_name: (
            calls.append((service, region_name)) or cloud
        )
    )
    provider = object.__new__(IssueAWSHybridProvider)
    provider.plan = SimpleNamespace(
        cluster_region="us-west-2", region_bindings=[{"region": "us-east-1"}]
    )
    provider.context = SimpleNamespace(
        session=AsyncMock(return_value=session), verify=AsyncMock()
    )
    await provider.aws("eks", "describe_cluster", name="existing")
    assert calls == [("eks", "us-west-2")]
    assert provider.compute_region == "us-east-1"


async def test_aws_activation_is_not_mistaken_for_ec2_compute_inventory():
    from harness_jobs.inventory import AllocationResource, ResourcePresence

    provider = object.__new__(IssueAWSHybridProvider)
    provider.observation = {key: [] for key in provider.kinds}
    provider.aws = AsyncMock(
        return_value={"ActivationList": [{"ActivationId": "activation-a"}]}
    )
    finalizer = object.__new__(NebiusFinalizer)
    finalizer.provider = provider
    resource = AllocationResource(
        "activation-a",
        "aws",
        "arn:aws:ssm:us-west-2:000000000002:activation/activation-a",
        "hybrid_activation",
        frozenset(),
    )
    observed = await finalizer.observe(None, None, None, resource)
    assert observed.presence is ResourcePresence.PRESENT
    assert [call.args[:2] for call in provider.aws.await_args_list] == [
        ("ssm", "describe_activations"),
        ("ssm", "describe_instance_information"),
    ]


async def test_replaced_node_uid_cannot_be_reported_as_cleaned():
    import httpx
    from harness_jobs.inventory import AllocationResource, ResourcePresence

    provider = object.__new__(IssueAWSHybridProvider)
    provider.workspace = SimpleNamespace(
        request=AsyncMock(
            return_value=httpx.Response(200, json={"metadata": {"uid": "replacement"}})
        )
    )
    finalizer = object.__new__(NebiusFinalizer)
    finalizer.provider = provider
    resource = AllocationResource(
        "node:managed:original",
        "aws",
        "node:managed:original",
        "kubernetes_node",
        frozenset(),
    )
    observed = await finalizer.observe(None, None, None, resource)
    assert observed.presence is ResourcePresence.UNKNOWN
