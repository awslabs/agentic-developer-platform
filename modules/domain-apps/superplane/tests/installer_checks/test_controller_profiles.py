"""Serving policy must be explicit, pinned and projected only into the API."""

import copy
import json

import pytest

from installation.config import Refusal, validate
from installation.controller_profiles import (
    MAX_POLICY_BYTES,
    PATH,
    policy_environment,
    policy,
    projection,
    selected_profiles,
    validate_profiles,
    verify_cluster_profiles,
    verify_result,
)
from installation.manifests import render


def _with_registered_profile(environment):
    tenant = environment["controller_profiles"]["tenants"][environment["org_id"]]
    tenant["registered_profiles"] = {
        "approved-spot": {
            "binding": {
                "aws_account_id": "000000000002",
                "region": "us-west-2",
                "cluster_arn": "arn:aws:eks:us-west-2:000000000002:cluster/existing",
                "endpoint": "https://existing.example.invalid",
                "namespace": "inference",
                "namespace_uid": "00000000-0000-4000-8000-000000000001",
                "cluster_created_at": "2026-01-01T00:00:00+00:00",
                "product_id": "fixture-product",
                "project_id": "fixture-project",
                "credential_reference_id": "00000000-0000-4000-8000-000000000002",
                "role_arn": "arn:aws:iam::000000000002:role/example",
            },
            "plan": {
                "provider": "aws",
                "spot": True,
                "region": "us-west-2",
                "node_count": 1,
                "physical_gpus": 1,
                "max_cost_micros": 100_000,
                "max_runtime_seconds": 900,
                "model_options": {"model_name": "fixture/model"},
                "workload": {"kind": "serving"},
            },
        }
    }
    return tenant


def _with_nebius_profile(environment):
    tenant = _with_registered_profile(environment)
    profile = tenant["registered_profiles"].pop("approved-spot")
    profile["plan"].update(
        provider="nebius",
        spot=False,
        region="eu-north1",
        node_count=2,
        physical_gpus=1,
        max_gpus_per_node=1,
        accelerators=["H100:1"],
        cpus=16,
        memory_gb=200,
        disk_size=100,
        batch_parallelism=2,
        model_options={},
        workload={"kind": "batch"},
        hybrid={},
        compute_connection={
            "provider": "nebius",
            "credential_id": "00000000-0000-4000-8000-000000000004",
            "tenant_id": "tenant-fixture0001",
            "project_id": "project-fixture0001",
        },
    )
    tenant["registered_profiles"]["approved-nebius"] = profile
    return profile


def test_registered_nebius_policy_projects_shared_contract_without_provider_defaults(
    environment,
):
    profile = _with_nebius_profile(environment)
    encoded = json.loads(projection(environment)["content"])
    assert (
        encoded["tenants"][environment["org_id"]]["registered_profiles"][
            "approved-nebius"
        ]
        == profile
    )
    profile["plan"]["spot"] = True
    assert (
        json.loads(policy(environment))["tenants"][environment["org_id"]][
            "registered_profiles"
        ]["approved-nebius"]["plan"]["spot"]
        is True
    )


@pytest.mark.parametrize(
    "fault",
    ["foreign_binding", "credential", "spot", "parallelism", "gpu", "provider_secret"],
)
def test_registered_nebius_installer_reuses_closed_shared_validator(environment, fault):
    profile = _with_nebius_profile(environment)
    if fault == "foreign_binding":
        profile["binding"]["role_arn"] = "arn:aws:iam::999999999999:role/foreign"
    if fault == "credential":
        profile["plan"]["compute_connection"]["credential_id"] = "invalid"
    if fault == "spot":
        profile["plan"]["spot"] = "false"
    if fault == "parallelism":
        profile["plan"]["batch_parallelism"] = 3
    if fault == "gpu":
        profile["plan"]["physical_gpus"] = 2
    if fault == "provider_secret":
        profile["plan"]["compute_connection"]["key"] = "must-not-be-installed"
    with pytest.raises(Refusal, match="registered Nebius profile"):
        policy(environment)


def test_registered_spot_profiles_share_existing_policy_without_workspace_edits(
    environment, release
):
    selected = selected_profiles(environment).copy()
    tenant = _with_registered_profile(environment)
    validate(environment, release)
    validate_profiles(environment, control_plane_only=False)
    assert selected_profiles(environment) == selected
    assert policy(environment) == policy(environment)
    assert (
        json.loads(projection(environment)["content"])["tenants"][
            environment["org_id"]
        ]["registered_profiles"]
        == tenant["registered_profiles"]
    )


def test_registered_only_selector_needs_no_workspace_or_incarnation_edit(
    environment, release
):
    tenant = _with_registered_profile(environment)
    tenant["workspaces"] = {}
    profile = tenant["registered_profiles"]["approved-spot"]
    profile["selector"] = {
        field: profile["binding"][field]
        for field in (
            "aws_account_id",
            "product_id",
            "project_id",
            "credential_reference_id",
            "role_arn",
        )
    }
    del profile["binding"]
    validate(environment, release)
    validate_profiles(environment, control_plane_only=False)
    assert selected_profiles(environment) == {}
    assert projection(environment) == projection(environment)
    profile["selector"]["role_arn"] = "arn:aws:iam::000000000003:role/other"
    with pytest.raises(Refusal):
        validate(environment, release)


@pytest.mark.parametrize(
    "invalid",
    ["spot", "budget", "target", "account", "role", "endpoint", "port", "disabled"],
)
def test_registered_profile_rejects_incomplete_or_disabled_config(
    environment, release, invalid
):
    tenant = _with_registered_profile(environment)
    profile = tenant["registered_profiles"]["approved-spot"]
    if invalid == "spot":
        profile["plan"]["spot"] = False
    elif invalid == "budget":
        profile["plan"]["max_cost_micros"] = 0
    elif invalid == "target":
        profile["binding"]["namespace_uid"] = ""
    elif invalid == "account":
        profile["binding"]["aws_account_id"] = "000000000003"
    elif invalid == "role":
        profile["binding"]["role_arn"] = "arn:aws:iam::000000000003:role/example"
    elif invalid == "endpoint":
        profile["binding"]["endpoint"] = "http://existing.example.invalid"
    elif invalid == "port":
        profile["binding"]["endpoint"] = "https://existing.example.invalid:bad"
    else:
        environment["controller_profiles"] = None
    with pytest.raises(Refusal):
        validate(environment, release)


def test_installed_gpu_requirements_do_not_need_a_preselected_machine(
    environment, release
):
    profile = selected_profiles(environment)["approved-model"]
    del profile["instance_type"]
    profile.update(
        accelerators=["A10G:1", "L4:1"], max_gpus_per_node=1, cpus=4, memory_gb=32
    )
    validate(environment, release)
    encoded = json.loads(policy(environment))
    assert encoded == environment["controller_profiles"]
    assert "instance_type" not in projection(environment)["content"]


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        "single-region",
        "duplicate-region",
        "duplicate-image",
        "too-many",
        "empty",
        "extra-field",
    ],
)
def test_installed_regional_bindings_are_a_bounded_distinct_set(
    environment, release, invalid
):
    """#5925: the installer accepts a bounded set of complete regional bindings,
    each independently valid, without pinning the workspace's own EKS region.
    """
    profile = selected_profiles(environment)["approved-model"]
    del profile["instance_type"]
    del profile["region"], profile["image_id"]
    del profile["vpc_name"], profile["security_group"], profile["instance_profile"]
    profile.update(
        regions=[
            {
                "region": environment["region"],
                "image_id": "ami-0123456789abcdef0",
                "vpc_name": "workspace",
                "security_group": "approved-workers",
                "vpc_id": "vpc-0123456789abcdef0",
                "security_group_id": "sg-0123456789abcdef0",
                "subnet_ids": ["subnet-0123456789abcdef0"],
                "instance_profile": "approved-nodes",
            },
            {
                "region": "us-west-2",
                "image_id": "ami-0123456789abcdef1",
                "vpc_name": "workspace-west",
                "security_group": "approved-workers-west",
                "vpc_id": "vpc-0123456789abcdef0",
                "security_group_id": "sg-0123456789abcdef0",
                "subnet_ids": ["subnet-0123456789abcdef0"],
                "instance_profile": "approved-nodes-west",
            },
        ],
        accelerators=["A10G:1", "L4:1"],
        max_gpus_per_node=1,
        cpus=4,
        memory_gb=32,
    )
    if invalid == "single-region":
        profile["regions"] = profile["regions"][:1]
    elif invalid == "duplicate-region":
        profile["regions"][1]["region"] = profile["regions"][0]["region"]
    elif invalid == "duplicate-image":
        profile["regions"][1]["image_id"] = profile["regions"][0]["image_id"]
    elif invalid == "too-many":
        profile["regions"] = profile["regions"] * 3
    elif invalid == "empty":
        profile["regions"] = []
    elif invalid == "extra-field":
        profile["regions"][0]["zone"] = "us-east-1a"
    if invalid in (
        "duplicate-region",
        "duplicate-image",
        "too-many",
        "empty",
        "extra-field",
    ):
        with pytest.raises(Refusal):
            validate(environment, release)
        return
    validate(environment, release)
    encoded = json.loads(policy(environment))
    assert encoded == environment["controller_profiles"]
    assert "instance_type" not in projection(environment)["content"]


@pytest.mark.parametrize("invalid", [None, "port", "auth", "model"])
def test_installed_batch_policy_cannot_expose_serving_or_mutable_model_options(
    environment, release, invalid
):
    profile = selected_profiles(environment)["approved-model"]
    profile["model_options"] = {}
    profile["serving_auth_contract"] = None
    profile["workload"].update(kind="batch", port=None, auth_secret=None)
    if invalid == "port":
        profile["workload"]["port"] = 8000
    elif invalid == "auth":
        profile["serving_auth_contract"] = "superplane-token-file-header-v1"
    elif invalid == "model":
        profile["model_options"] = {"model_name": "unreviewed"}
    if invalid:
        with pytest.raises(Refusal):
            validate(environment, release)
    else:
        validate(environment, release)
        assert (
            json.loads(policy(environment))["tenants"][environment["org_id"]][
                "workspaces"
            ][environment["workspace_id"]]["approved-model"]["workload"]["kind"]
            == "batch"
        )


@pytest.mark.parametrize(
    "failure", ["missing", "tag", "secret", "tenant", "workspace", "oversize"]
)
def test_full_install_refuses_missing_or_unpinned_serving_policy(
    environment, release, failure
):
    document = environment["controller_profiles"]
    tenant = document["tenants"][environment["org_id"]]
    profile = tenant["workspaces"][environment["workspace_id"]]["approved-model"]
    if failure == "missing":
        environment.pop("controller_profiles")
    elif failure == "tag":
        profile["workload"]["image"] = "registry.example/model:latest"
    elif failure == "secret":
        profile["workload"]["auth_secret"] = None
    elif failure == "tenant":
        tenant["adp_org_id"] = "another-organization"
    elif failure == "workspace":
        tenant["workspaces"] = {}
    else:
        profile["workload"]["args"] = ["x" * MAX_POLICY_BYTES]
    with pytest.raises(Refusal):
        validate(environment, release)


def test_exact_immutable_policy_projection_changes_with_reviewed_content(
    environment, release
):
    docs = render(environment, release)
    configured = projection(environment)
    configmap = next(
        doc
        for doc in docs
        if doc["kind"] == "ConfigMap" and doc["metadata"]["name"] == configured["name"]
    )
    assert configmap["immutable"] is True
    assert (
        json.loads(configmap["data"]["profiles.json"])
        == environment["controller_profiles"]
    )
    api = next(
        doc
        for doc in docs
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "superplane-api"
    )
    pod = api["spec"]["template"]["spec"]
    assert {item["name"]: item.get("value") for item in pod["containers"][0]["env"]}[
        "SUPERPLANE_CONTROLLER_PROFILES_FILE"
    ] == PATH
    mount = next(
        item
        for item in pod["containers"][0]["volumeMounts"]
        if item["name"] == "controller-profiles"
    )
    assert mount["readOnly"] is True
    volume = next(
        item for item in pod["volumes"] if item["name"] == "controller-profiles"
    )
    assert volume["configMap"]["optional"] is False
    assert volume["configMap"]["name"] == configured["name"]
    changed = copy.deepcopy(environment)
    changed["controller_profiles"]["tenants"][environment["org_id"]]["workspaces"][
        environment["workspace_id"]
    ]["approved-model"]["max_runtime_seconds"] = 600
    assert projection(changed)["name"] != configured["name"]
    assert all(
        "controller-profiles" not in json.dumps(doc)
        for doc in docs
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] != "superplane-api"
    )


def test_missing_policy_has_no_projection_or_fallback(environment, release):
    environment.pop("controller_profiles")
    assert policy(environment) is None
    docs = render(environment, release, control_plane_only=True)
    assert "SUPERPLANE_CONTROLLER_PROFILES_FILE" not in json.dumps(docs)


@pytest.mark.parametrize(
    "field",
    [
        "cluster_id",
        "cluster_arn",
        "namespace",
        "provider_account_id",
        "region",
        "endpoint",
        "certificate_authority",
    ],
)
def test_profile_cannot_select_another_installation_target(environment, release, field):
    profile = selected_profiles(environment)["approved-model"]
    observed = {
        "arn": profile["cluster_arn"],
        "endpoint": profile["endpoint"],
        "certificateAuthority": {"data": profile["certificate_authority"]},
    }
    verify_cluster_profiles(environment, observed)
    profile[field] = "another-target"
    with pytest.raises(Refusal):
        if field in {"endpoint", "certificate_authority"}:
            verify_cluster_profiles(environment, observed)
        else:
            validate(environment, release)


@pytest.mark.parametrize(
    "field", ["cluster_id", "cluster_arn", "namespace", "provider_account_id"]
)
def test_regional_profile_still_binds_the_installation_cluster_target(
    environment, release, field
):
    """A regional profile's compute `regions` is a separate, bounded choice from
    the workspace's own fixed EKS cluster/account/namespace target -- widening
    the compute set must not weaken this existing same-cluster binding.
    """
    profile = selected_profiles(environment)["approved-model"]
    del profile["instance_type"]
    del profile["region"], profile["image_id"]
    del profile["vpc_name"], profile["security_group"], profile["instance_profile"]
    profile.update(
        regions=[
            {
                "region": environment["region"],
                "image_id": "ami-0123456789abcdef0",
                "vpc_name": "workspace",
                "security_group": "approved-workers",
                "vpc_id": "vpc-0123456789abcdef0",
                "security_group_id": "sg-0123456789abcdef0",
                "subnet_ids": ["subnet-0123456789abcdef0"],
                "instance_profile": "approved-nodes",
            }
        ],
        accelerators=["A10G:1"],
        max_gpus_per_node=1,
        cpus=4,
        memory_gb=32,
    )
    validate(environment, release)
    profile[field] = "another-target"
    with pytest.raises(Refusal):
        validate(environment, release)


def test_changed_or_unvalidated_image_report_cannot_verify_installed_policy(
    environment,
):
    result = {
        "sha256": projection(environment)["sha256"],
        "profiles": 1,
        "validated": True,
        "workload_ready": False,
    }
    assert verify_result(result, environment) == result
    for change in (
        {"sha256": "0" * 64},
        {"validated": False},
        {"workload_ready": True},
        {"profiles": 0},
        {"profiles": 2},
    ):
        with pytest.raises(Refusal):
            verify_result({**result, **change}, environment)


@pytest.mark.parametrize("invalid", [None, "namespace", "cidr", "image", "command"])
def test_network_probe_profile_requires_reviewed_service_and_image(
    environment, invalid
):
    profile = selected_profiles(environment)["approved-model"]
    profile["model_options"] = {}
    profile["serving_auth_contract"] = None
    profile["workload"].update(
        kind="batch",
        port=None,
        auth_secret=None,
        command=["python3", "-m", "superplane_executor.network_workload_probe"],
        args=[],
    )
    profile["network_probe"] = {
        "version": 1,
        "namespace": profile["namespace"],
        "service_name": "acceptance",
        "service_uid": "approved-service",
        "port": 8080,
        "cidrs": [profile["service_cidr"]],
    }
    if invalid == "namespace":
        profile["network_probe"]["namespace"] = "other-tenant"
    elif invalid == "cidr":
        profile["network_probe"]["cidrs"] = ["0.0.0.0/0"]
    elif invalid == "image":
        profile["workload"]["image"] = "probe:latest"
    elif invalid == "command":
        profile["workload"]["command"] = ["sh"]
    if invalid:
        with pytest.raises(Refusal):
            policy(environment)
    else:
        assert json.loads(policy(environment)) == environment["controller_profiles"]


def test_registered_batch_profile_requires_empty_model_options(environment):
    tenant = _with_registered_profile(environment)
    plan = tenant["registered_profiles"]["approved-spot"]["plan"]
    plan["workload"]["kind"] = "batch"
    plan["model_options"] = {}
    validate_profiles(environment, control_plane_only=False)
    plan["model_options"] = {"model_name": "unrequested/model"}
    with pytest.raises(Refusal):
        validate_profiles(environment, control_plane_only=False)


def test_supported_catalog_larger_than_process_string_is_transportable(environment):
    import os
    import subprocess
    import sys

    tenant = environment["controller_profiles"]["tenants"][environment["org_id"]]
    profiles = tenant["workspaces"][environment["workspace_id"]]
    original = copy.deepcopy(profiles["approved-model"])
    for index in range(70):
        profiles[f"model-{index}"] = copy.deepcopy(original)
    encoded = policy(environment)
    assert 131072 < len(encoded.encode()) <= MAX_POLICY_BYTES
    values = policy_environment(encoded)
    # A real process spawn detects Linux E2BIG, which mocked probes would miss.
    result = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import os; print(''.join(os.environ['SUPERPLANE_INSTALLATION_PROFILE_'+str(i)] for i in range(int(os.environ['SUPERPLANE_INSTALLATION_PROFILE_CHUNKS']))))",
        ],
        env={**os.environ, **values},
        text=True,
    )
    assert json.loads(result) == environment["controller_profiles"]
    assert max(len(value.encode()) for value in values.values()) <= 65536


def test_profile_transport_preserves_small_policy_and_refuses_unsupported_size(
    environment,
):
    encoded = policy(environment)
    assert policy_environment(encoded) == {"SUPERPLANE_INSTALLATION_PROFILES": encoded}
    with pytest.raises(Refusal, match="API bound"):
        policy_environment("x" * (MAX_POLICY_BYTES + 1))
