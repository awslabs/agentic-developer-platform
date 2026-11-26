"""AWS remote regions reuse bounded plans and GPU-model capacity choices."""

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from uuid import uuid4

import certifi
import pytest
from harness_jobs.identity import OperationRefused, OperationRequest
from superplane_executor.deployment_plan import (
    BATCH_FIELDS,
    build_deployment_preview,
    validate_request,
)
from superplane_executor.provider import launch_overrides
from superplane_executor.aws_hybrid_backend import AWSHybridBackend
from test_aws_hybrid_backend import selected


def profile():
    certificate = (
        Path(certifi.where()).read_text().split("-----END CERTIFICATE-----")[0]
        + "-----END CERTIFICATE-----\n"
    )
    return {
        "cluster_id": str(uuid4()),
        "cluster_arn": "arn:aws:eks:us-west-2:000000000002:cluster/workspace",
        "endpoint": "https://workspace.example.invalid",
        "namespace": "models",
        "provider_account_id": "000000000002",
        "node_count": 1,
        "disk_size": 100,
        "service_cidr": "172.20.0.0/16",
        "certificate_authority": base64.b64encode(certificate.encode()).decode(),
        "physical_gpus": 1,
        "max_runtime_seconds": 900,
        "max_cost_micros": 1000000,
        "credential_reference": {
            "credential_id": "fixture-credential",
            "credential_service": "aws",
            "credential_label": "fixture",
        },
        "serving_auth_contract": None,
        "model_options": {},
        "regions": [selected()["binding"]],
        "accelerators": ["A10G:1", "L4:1"],
        "max_gpus_per_node": 1,
        "cpus": 4,
        "memory_gb": 32,
        "workload": {
            "kind": "batch",
            "image": "registry.example/test@sha256:" + "a" * 64,
            "command": ["python3"],
            "args": ["check_gpu.py"],
            "gpu_count": 1,
            "cpu": "1000m",
            "memory": "4Gi",
            "port": None,
            "auth_secret": None,
        },
        "hybrid": {
            "version": 1,
            "role_arn": "arn:aws:iam::000000000002:role/hybrid-node",
            "role_id": "AROA" + "A" * 16,
            "trust_sha256": "a" * 64,
            "nodeadm_version": "v1.0.20",
            "nodeadm_sha256": "b" * 64,
            "kubernetes_version": "1.34",
            "wireguard_version": "1.0.20210914-1ubuntu2",
            "nvidia_toolkit_version": "1.18.0-1",
            "gateway": {
                "instance_id": "i-0123456789abcdef0",
                "eni_id": "eni-0123456789abcdef0",
                "eni_mac": "00:11:22:33:44:55",
                "vpc_cidr": "10.0.0.0/16",
                "endpoint": "192.0.2.10",
                "public_key": base64.b64encode(b"x" * 32).decode(),
                "tunnel_ip": "10.250.0.1",
                "port": 51820,
            },
            "nodes": [{"gateway_vpc_ip": "10.0.1.10", "node_tunnel_ip": "10.250.0.2"}],
            "allowed_cidrs": ["10.0.0.0/16", "172.20.0.0/16"],
            "eks_remote_node_cidrs": ["10.250.0.0/24"],
            "nodeadm_validation_skips": ["node-ip-validation", "cni-validation"],
        },
    }


def preview(profile):
    args = {
        "org_id": "example-org",
        "workspace_id": str(uuid4()),
        "request_id": str(uuid4()),
        "profile_id": "aws-remote",
        "profile": profile,
        "target": {
            k: profile[k]
            for k in (
                "cluster_id",
                "cluster_arn",
                "endpoint",
                "namespace",
                "provider_account_id",
            )
        },
        "name": "gpu-test",
        "model_options": {},
        "workload_kind": "batch",
        "batch_options": {k: profile["workload"][k] for k in BATCH_FIELDS},
    }
    result = build_deployment_preview(**args)
    plan = validate_request(
        result.request,
        args["target"],
        org_id=args["org_id"],
        workspace_id=args["workspace_id"],
    )
    return result, args, plan


def test_remote_profile_uses_existing_hybrid_steps_and_generic_sizing():
    source = profile()
    result, args, plan = preview(source)
    assert plan.data["version"] == 4 and plan.hybrid == source["hybrid"]
    assert (
        plan.cluster_region == "us-west-2"
        and plan.region_bindings[0]["region"] == "us-east-2"
    )
    assert [step["operation_kind"] for step in plan.steps] == [
        "launch",
        "wireguard-node-0",
        "wireguard-gateway-0",
        "join-node-0",
        "finalize-node-0",
        "delete_cluster",
        "cleanup-node-0",
    ]
    assert {step["provider"] for step in plan.steps} == {"aws"}
    plan.require_supported_join()
    operation = NS(
        request=result.request,
        grant=NS(
            lease=NS(
                org_id=args["org_id"],
                workspace_id=args["workspace_id"],
                operation_id=str(uuid4()),
                runtime_deadline=datetime.now(UTC) + timedelta(minutes=10),
            )
        ),
    )
    task = json.loads(plan.task(operation))
    assert [candidate["accelerators"] for candidate in task["resources"]["any_of"]] == [
        "A10G:1",
        "L4:1",
    ]
    assert task["resources"]["use_spot"] is True
    assert all(
        candidate["region"] == "us-east-2" for candidate in task["resources"]["any_of"]
    )
    assert (
        "nodeadm install" in task["setup"]
        and "--credential-provider ssm" in task["setup"]
    )
    assert "activation" not in json.dumps(task) and "nodeadm init" not in task["setup"]
    assert "nebius-setup-complete.json" in task["setup"]
    assert (
        launch_overrides(plan)["aws"]["remote_identity"]
        == source["regions"][0]["instance_profile"]
    )
    backend = AWSHybridBackend.from_plan(None, plan, lambda: None)
    assert backend.selected["region"] == "us-east-2"
    assert backend.selected["accelerators"] == source["accelerators"]


@pytest.mark.parametrize(
    "case",
    [
        "same-region",
        "two-regions",
        "wrong-account",
        "gpu-envelope",
        "extra-bootstrap",
        "extra-network",
        "batch-parallel",
    ],
)
def test_malformed_hybrid_profile_cannot_relax_native_or_spend_bounds(case):
    source = profile()
    if case == "same-region":
        source["regions"][0]["region"] = "us-west-2"
    elif case == "two-regions":
        source["regions"].append(
            {
                **source["regions"][0],
                "region": "eu-west-1",
                "image_id": "ami-fffffffffffffffff",
            }
        )
    elif case == "wrong-account":
        source["hybrid"]["role_arn"] = "arn:aws:iam::000000000003:role/hybrid-node"
    elif case == "gpu-envelope":
        source["accelerators"] = ["A10G:8"]
    elif case == "extra-bootstrap":
        source["node_bootstrap"] = {}
    elif case == "extra-network":
        source["network"] = {}
    elif case == "batch-parallel":
        source["batch_parallelism"] = 2
    with pytest.raises(OperationRefused):
        preview(source)


@pytest.mark.parametrize(
    "field,value",
    [
        ("registered_spot", "false"),
        ("registered_bootstrap", "skypilot-native"),
        ("registered_retention", "retain"),
        ("registered_regions", '["eu-west-1"]'),
        ("registered_execution_mode", "worker"),
    ],
)
def test_final_admission_cannot_change_hybrid_region_spot_or_execution(field, value):
    result, args, _ = preview(profile())
    # Plan validation independently checks admission; the API owns the full
    # installed-profile/handoff digest wrapper around these fields.
    from superplane_executor.plan import Plan

    parameters = {
        **result.request.parameters,
        "registered_spot": "true",
        "registered_bootstrap": "skypilot-hybrid",
        "registered_retention": "cleanup",
        "registered_regions": '["us-east-2"]',
        "registered_execution_mode": "issue-agent",
    }
    request = OperationRequest("provision", result.request.idempotency_key, parameters)
    kwargs = {
        "org_id": args["org_id"],
        "workspace_id": args["workspace_id"],
        "max_resource_units": 1,
        "max_runtime_seconds": 900,
        "max_cost_micros": 1000000,
    }
    assert Plan.validate_request(request, args["target"], **kwargs).spot_only
    parameters[field] = value
    with pytest.raises(OperationRefused):
        Plan.validate_request(
            OperationRequest("provision", request.idempotency_key, parameters),
            args["target"],
            **kwargs,
        )


def test_optional_management_hybrid_network_preserves_legacy_inputs():
    from superplane_executor.nebius_hybrid_plan import validate

    value = profile()
    legacy = value["hybrid"]
    assert validate(legacy, 1, value["cluster_arn"]) == legacy
    upgraded = {**legacy, "private_api_dns": True, "remote_pod_cidr": "10.211.0.0/22"}
    assert validate(upgraded, 1, value["cluster_arn"]) == upgraded


@pytest.mark.parametrize(
    "extra",
    [
        {"private_api_dns": "true"},
        {"private_api_dns": 1},
        {"remote_pod_cidr": "10.211.0.1/22"},
        {"remote_pod_cidr": "10.0.0.0/22"},
        {"remote_pod_cidr": "10.250.0.0/24"},
        {"remote_pod_cidr": "192.0.2.0/24"},
        {"remote_pod_cidr": "10.211.0.0/29"},
    ],
)
def test_optional_management_hybrid_network_refuses_invalid_scope(extra):
    from superplane_executor.nebius_hybrid_plan import validate

    value = profile()
    with pytest.raises(OperationRefused):
        validate({**value["hybrid"], **extra}, 1, value["cluster_arn"])
