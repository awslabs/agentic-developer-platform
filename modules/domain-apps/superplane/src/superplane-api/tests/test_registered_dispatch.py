"""A planning handoff cannot create or change a paid operation by itself."""

from copy import deepcopy
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.services.registered_dispatch import (
    RegisteredDispatchRefused,
    approved_preview,
    approved_request,
    dispatch_approved,
)
from app.adapters.operation_authority_source import (
    ActingPrincipal,
    reset_acting_principal,
    set_acting_principal,
)
from app.services.registered_profiles import render_registered_profiles
from harness_jobs.identity import ResolvedPrincipal, payload_digest

ACCOUNT = "000000000002"


def test_registered_teardown_retains_source_binding_after_workload_deadline(tmp_path):
    from superplane_executor.deployment_plan import teardown_request, validate_request
    from superplane_executor.plan import Plan

    preview, _, scope, _, _ = registered_scope(tmp_path)
    source = preview.request
    cleanup = teardown_request(
        source,
        org_id=scope["principal"].org_id,
        workspace_id=scope["principal"].workspace_id,
        request_id="62fb8cdb-5671-4aa3-b038-488aece10002",
        source_operation_id="original-paid-operation",
    )
    plan = validate_request(
        cleanup,
        preview.deployment_target,
        org_id=scope["principal"].org_id,
        workspace_id=scope["principal"].workspace_id,
    )
    assert plan.spot_only
    for key, value in source.parameters.items():
        if key.startswith("registered_") or key in {"allocation_id", "product_run_id"}:
            assert cleanup.parameters[key] == value
    assert (
        cleanup.parameters["controller_source_operation_id"]
        == "original-paid-operation"
    )
    assert cleanup.parameters["max_resource_units"] == "0"
    assert cleanup.parameters["max_cost_micros"] == "0"
    deadline = datetime.now(UTC) + timedelta(minutes=5)
    operation = SimpleNamespace(
        request=cleanup,
        grant=SimpleNamespace(lease=SimpleNamespace(runtime_deadline=deadline)),
    )
    assert datetime.strptime(
        cleanup.parameters["registered_deadline_utc"], "%Y-%m-%dT%H:%M:%SZ"
    ).replace(tzinfo=UTC) < datetime.now(UTC)
    assert Plan.operation_deadline(operation) == deadline


def fixture(tmp_path):
    binding = {
        "aws_account_id": ACCOUNT,
        "region": "us-west-2",
        "cluster_arn": f"arn:aws:eks:us-west-2:{ACCOUNT}:cluster/existing",
        "endpoint": "https://existing.example.invalid",
        "namespace": "models",
        "namespace_uid": "namespace-uid",
        "cluster_created_at": "2026-01-01T00:00:00+00:00",
        "product_id": "product-a",
        "project_id": "project-a",
        "credential_reference_id": "credential-a",
        "role_arn": f"arn:aws:iam::{ACCOUNT}:role/provider-a",
    }
    profile = {
        "selector": {
            key: binding[key]
            for key in (
                "aws_account_id",
                "product_id",
                "project_id",
                "credential_reference_id",
                "role_arn",
            )
        },
        "plan": {
            "provider": "aws",
            "spot": True,
            "node_count": 1,
            "physical_gpus": 2,
            "max_cost_micros": 500_000,
            "max_runtime_seconds": 900,
            "model_options": {"model_name": "fixture/model"},
            "workload": {"kind": "serving"},
            "regions": ["us-west-2", "us-east-1"],
        },
    }
    path = tmp_path / "profiles.json"
    path.write_text(render_registered_profiles("org-a", "adp-a", {"gpu": profile}))
    now = datetime(2026, 1, 1, tzinfo=UTC)
    regions = profile["plan"]["regions"]
    handoff = {
        "status": "planned-not-submitted",
        "task": {
            "name": "gpu-node",
            "num_nodes": 1,
            "resources": {
                "use_spot": True,
                "any_of": [
                    {"cloud": "aws", "region": region, "accelerators": {"A10G": 2}}
                    for region in regions
                ],
            },
        },
        "operation": {
            "workspace": "workspace-a",
            "target": "existing",
            "eks_region": "us-west-2",
            "provider": "aws",
            "spot": True,
            "allowed_regions": regions,
            "budget_usd": "0.25",
            "deadline_utc": (now + timedelta(seconds=200)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "retention": "cleanup",
            "join_path_by_region": {"us-west-2": "native", "us-east-1": "hybrid"},
        },
    }
    scope = {
        "principal": ResolvedPrincipal(
            "org-a", "workspace-a", "human-a", frozenset({"workspace:provision"})
        ),
        "operation_id": "operation-a",
        "product_run_id": "run-a",
        "credential_label": "connected-product-role",
        "binding": binding,
        "profile_id": "gpu",
        "profile": profile,
        "profile_path": path,
        "adp_org_id": "adp-a",
        "now": now,
    }
    return handoff, scope


def registered_scope(tmp_path):
    from tests.test_controller_deployment_plan import native_profile_fixture

    handoff, scope = fixture(tmp_path)
    installed = native_profile_fixture()
    binding = scope["binding"]
    installed.update(
        cluster_arn=binding["cluster_arn"],
        endpoint=binding["endpoint"],
        namespace=binding["namespace"],
        provider_account_id=binding["aws_account_id"],
        credential_reference={
            "credential_id": binding["credential_reference_id"],
            "credential_service": "aws",
            "credential_label": scope["credential_label"],
        },
    )
    installed["max_cost_micros"] = 500_000
    installed["physical_gpus"] = 4
    scope["operation_id"] = "62fb8cdb-5671-4aa3-b038-488aece10001"
    scope["profile"]["plan"] = {**installed, "provider": "aws", "spot": True}
    scope["profile_path"].write_text(
        render_registered_profiles("org-a", "adp-a", {"gpu": scope["profile"]})
    )
    handoff["task"]["resources"]["any_of"] = [
        {"cloud": "aws", "region": region["region"], "accelerators": {gpu: 1}}
        for region in installed["regions"]
        for gpu in ("A10G", "L4")
    ]
    target = {
        "cluster_id": installed["cluster_id"],
        "cluster_arn": binding["cluster_arn"],
        "endpoint": binding["endpoint"],
        "namespace": binding["namespace"],
        "provider_account_id": binding["aws_account_id"],
    }
    planned = approved_preview(
        handoff,
        target=target,
        name="model-server",
        model_options=installed["model_options"],
        **scope,
    )
    return planned, handoff, scope, target, installed


def test_retention_changes_the_approved_effects_and_cannot_be_swapped(tmp_path):
    from dataclasses import replace

    from harness_jobs.identity import OperationRefused
    from superplane_executor.deployment_plan import validate_request

    cleanup, handoff, scope, target, installed = registered_scope(tmp_path)
    handoff["operation"]["retention"] = "retain"
    retained = approved_preview(
        handoff,
        target=target,
        name="model-server",
        model_options=installed["model_options"],
        **scope,
    )
    retained_steps = json.loads(retained.request.parameters["execution_steps"])
    assert [step["operation_kind"] for step in retained_steps] == [
        "launch",
        "run-node-bootstrap",
        "status",
        "run-node-probe",
        "deploy",
        "status",
    ]
    assert payload_digest(cleanup.request) != payload_digest(retained.request)
    changed = replace(
        cleanup.request,
        parameters={**cleanup.request.parameters, "registered_retention": "retain"},
    )
    with pytest.raises(OperationRefused):
        validate_request(
            changed,
            target,
            org_id=scope["principal"].org_id,
            workspace_id=scope["principal"].workspace_id,
        )


def test_installed_registered_profile_produces_canonical_reviewable_plan(tmp_path):
    planned, handoff, scope, target, installed = registered_scope(tmp_path)
    assert planned.request.parameters["registered_spot"] == "true"
    assert (
        planned.request.parameters["controller_deployment_id"] == planned.deployment_id
    )
    assert planned.request.parameters["controller_target_sha256"]
    assert planned.request.parameters["controller_node_bootstrap"]
    assert planned.request.parameters["max_cost_micros"] == "250000"
    steps = json.loads(planned.request.parameters["execution_steps"])
    assert [step["operation_kind"] for step in steps] == [
        "launch",
        "run-node-bootstrap",
        "status",
        "run-node-probe",
        "deploy",
        "status",
        "delete_cluster",
    ]
    assert planned.deployment_target["cluster_arn"] == scope["binding"]["cluster_arn"]
    assert (
        planned.deployment_target["controller_plan"]["workload"]["name"]
        == "model-server"
    )
    from superplane_executor.deployment_plan import teardown_request
    from superplane_executor.plan import Plan

    teardown = teardown_request(
        planned.request,
        org_id=scope["principal"].org_id,
        workspace_id=scope["principal"].workspace_id,
        request_id="1330dc0f-14ee-4909-8408-0123456789ab",
        source_operation_id=scope["operation_id"],
    )
    stopped = Plan.validate_request(
        teardown,
        planned.deployment_target,
        org_id=scope["principal"].org_id,
        workspace_id=scope["principal"].workspace_id,
        max_resource_units=0,
        max_runtime_seconds=int(teardown.parameters["max_runtime_seconds"]),
        max_cost_micros=0,
    )
    assert stopped.spot_only is True
    altered = deepcopy(handoff)
    altered["task"]["resources"]["any_of"][0]["accelerators"] = {"A10G": 2}
    with pytest.raises(RegisteredDispatchRefused):
        approved_preview(
            altered,
            target=target,
            name="model-server",
            model_options=installed["model_options"],
            **scope,
        )


@pytest.mark.parametrize(
    "field",
    [
        "cluster_arn",
        "endpoint",
        "namespace",
        "provider_account_id",
        "network_cluster_id",
    ],
)
def test_canonical_id_rebinding_does_not_replace_target_identity(tmp_path, field):
    from app.services.registered_dispatch import execution_profile

    _, _, scope, _, _ = registered_scope(tmp_path)
    changed = deepcopy(scope["profile"])
    if field == "network_cluster_id":
        changed["plan"]["network"]["cluster"]["cluster_id"] = (
            "62fb8cdb-5671-4aa3-b038-488aece10002"
        )
    else:
        changed["plan"][field] = "different-target"
    with pytest.raises(ValueError, match="identity changed"):
        execution_profile(
            changed, scope["binding"], "62fb8cdb-5671-4aa3-b038-488aece10003"
        )


def test_planned_spot_handoff_becomes_exact_reviewable_operation(tmp_path):
    handoff, scope = fixture(tmp_path)
    request = approved_request(handoff, **scope)
    parameters = request.parameters
    assert request.action == "provision"
    assert request.idempotency_key == "operation-a"
    assert parameters["product_run_id"] == "run-a"
    assert parameters["provider_account_id"] == ACCOUNT
    assert parameters["credential_id"] == "credential-a"
    assert parameters["registered_regions"] == '["us-west-2","us-east-1"]'
    assert parameters["registered_spot"] == "true"
    assert parameters["max_resource_units"] == "2"
    assert parameters["max_cost_micros"] == "250000"
    assert parameters["max_runtime_seconds"] == "900"
    assert payload_digest(
        approved_request(
            handoff, **{**scope, "now": scope["now"] + timedelta(seconds=1)}
        )
    ) == payload_digest(request)
    assert parameters["registered_retention"] == "cleanup"
    assert "actor_id" not in parameters and "workspace_id" not in parameters
    changed = deepcopy(handoff)
    changed["operation"]["retention"] = "retain"
    assert payload_digest(approved_request(changed, **scope)) != payload_digest(request)


@pytest.mark.parametrize(
    "part,key,value",
    [
        ("operation", "workspace", "other-workspace"),
        ("operation", "target", "another-cluster"),
        ("operation", "eks_region", "us-east-1"),
        ("operation", "provider", "nebius"),
        ("operation", "spot", False),
        ("operation", "allowed_regions", ["us-east-1"]),
        (
            "operation",
            "join_path_by_region",
            {"us-west-2": "hybrid", "us-east-1": "hybrid"},
        ),
        ("operation", "budget_usd", "0.51"),
        ("operation", "budget_usd", "0.0000001"),
        ("operation", "budget_usd", "NaN"),
        ("operation", "deadline_utc", "2026-01-01T01:00:00Z"),
        ("task", "num_nodes", 2),
        ("task", "num_nodes", True),
    ],
)
def test_changed_authority_or_limits_refuse_before_facade(tmp_path, part, key, value):
    handoff, scope = fixture(tmp_path)
    handoff[part][key] = value
    with pytest.raises(RegisteredDispatchRefused, match="registered handoff differs"):
        approved_request(handoff, **scope)


def test_uninstalled_profile_and_missing_human_authority_refuse(tmp_path):
    handoff, scope = fixture(tmp_path)
    scope["profile"]["plan"]["max_cost_micros"] = 600_000
    with pytest.raises(RegisteredDispatchRefused):
        approved_request(handoff, **scope)


def test_spot_and_gpu_candidates_cannot_be_substituted(tmp_path):
    handoff, scope = fixture(tmp_path)
    for change in (
        lambda resources: resources.update(use_spot=False),
        lambda resources: resources.update(cloud="nebius"),
        lambda resources: resources["any_of"][0].update(region="us-west-1"),
        lambda resources: resources["any_of"][0].update(accelerators={"A10G": 3}),
        lambda resources: resources["any_of"][0].update(cloud="nebius"),
        lambda resources: resources["any_of"][0].update(use_spot=False),
        lambda resources: resources["any_of"][0].update(use_spot=None),
        lambda resources: resources["any_of"][0].update(
            _cluster_config_overrides={"aws": {"remote_identity": "unapproved"}}
        ),
    ):
        changed = deepcopy(handoff)
        change(changed["task"]["resources"])
        with pytest.raises(RegisteredDispatchRefused):
            approved_request(changed, **scope)


@pytest.mark.asyncio
async def test_handoff_uses_authenticated_actor_and_approval_backed_facade(tmp_path):
    handoff, scope = fixture(tmp_path)
    facade = AsyncMock()
    facade.open_operation.return_value = {"status": "pending"}
    with pytest.raises(RegisteredDispatchRefused):
        await dispatch_approved(handoff, facade=facade, **scope)
    facade.open_operation.assert_not_awaited()
    token = set_acting_principal(ActingPrincipal("human-a", "org-a", "workspace-a"))
    try:
        assert await dispatch_approved(handoff, facade=facade, **scope) == {
            "status": "pending"
        }
        kwargs = facade.open_operation.await_args.kwargs
        assert (kwargs["org_id"], kwargs["workspace_id"], kwargs["permission"]) == (
            "org-a",
            "workspace-a",
            "workspace:provision",
        )
        assert kwargs["parameters"] == {
            **approved_request(handoff, **scope).parameters,
            "idempotency_key": "operation-a",
        }
        facade.open_operation.reset_mock()
        handoff["operation"]["spot"] = False
        with pytest.raises(RegisteredDispatchRefused):
            await dispatch_approved(handoff, facade=facade, **scope)
        facade.open_operation.assert_not_awaited()
    finally:
        reset_acting_principal(token)
    handoff["operation"]["spot"] = True
    token = set_acting_principal(
        ActingPrincipal("different-human", "org-a", "workspace-a")
    )
    try:
        facade.open_operation.reset_mock()
        with pytest.raises(
            RegisteredDispatchRefused, match="human operation authority"
        ):
            await dispatch_approved(handoff, facade=facade, **scope)
        facade.open_operation.assert_not_awaited()
    finally:
        reset_acting_principal(token)
    handoff, scope = fixture(tmp_path)
    scope["principal"] = ResolvedPrincipal("org-a", "workspace-a", "human-a")
    with pytest.raises(RegisteredDispatchRefused):
        approved_request(handoff, **scope)


def test_explicit_same_region_skypilot_bootstrap_needs_no_ssm_descriptor(tmp_path):
    from superplane_executor.deployment_plan import validate_request
    from dataclasses import replace
    from harness_jobs.identity import OperationRefused

    _, handoff, scope, target, _ = registered_scope(tmp_path)
    plan = scope["profile"]["plan"]
    plan.pop("node_bootstrap")
    plan.pop("network")
    plan["bootstrap_mode"] = "skypilot-native"
    plan["regions"] = plan["regions"][:1]
    handoff["operation"].update(
        allowed_regions=["us-west-2"], join_path_by_region={"us-west-2": "native"}
    )
    handoff["task"]["resources"]["any_of"] = [
        choice
        for choice in handoff["task"]["resources"]["any_of"]
        if choice["region"] == "us-west-2"
    ]
    scope["profile_path"].write_text(
        render_registered_profiles("org-a", "adp-a", {"gpu": scope["profile"]})
    )
    preview = approved_preview(
        handoff,
        target=target,
        name="model-server",
        model_options=plan["model_options"],
        **scope,
    )
    parsed = validate_request(
        preview.request,
        preview.deployment_target,
        org_id=scope["principal"].org_id,
        workspace_id=scope["principal"].workspace_id,
    )
    assert parsed.node_bootstrap is None and parsed.network is None
    assert preview.request.parameters["registered_bootstrap"] == "skypilot-native"
    operation = SimpleNamespace(
        request=preview.request,
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                org_id=scope["principal"].org_id,
                workspace_id=scope["principal"].workspace_id,
                runtime_deadline=scope["now"] + timedelta(minutes=15),
            )
        ),
    )
    # Keep the historical approved deadline independent of wall-clock test time.
    from unittest.mock import patch

    with patch.object(
        type(parsed),
        "operation_deadline",
        return_value=scope["now"] + timedelta(minutes=15),
    ):
        task = json.loads(parsed.task(operation))
    assert "sudo nodeadm init" in task["setup"]
    assert task["resources"]["use_spot"] is True
    assert all(
        "_cluster_config_overrides" not in choice
        for choice in task["resources"]["any_of"]
    )
    for mode in (None, "anything-else"):
        parameters = dict(preview.request.parameters)
        if mode is None:
            parameters.pop("registered_bootstrap")
        else:
            parameters["registered_bootstrap"] = mode
        with pytest.raises(OperationRefused):
            validate_request(
                replace(preview.request, parameters=parameters),
                preview.deployment_target,
                org_id=scope["principal"].org_id,
                workspace_id=scope["principal"].workspace_id,
            )


@pytest.mark.parametrize("fault", ["implicit", "remote", "mixed"])
def test_native_skypilot_registration_refuses_implicit_remote_or_mixed_bootstrap(
    tmp_path, fault
):
    from app.services.registered_dispatch import execution_profile

    _, _, scope, target, _ = registered_scope(tmp_path)
    plan = scope["profile"]["plan"]
    if fault != "mixed":
        plan.pop("node_bootstrap")
    if fault != "implicit":
        plan["bootstrap_mode"] = "skypilot-native"
    if fault != "remote":
        plan["regions"] = plan["regions"][:1]
    with pytest.raises(ValueError):
        execution_profile(scope["profile"], scope["binding"], target["cluster_id"])


def test_registration_validates_actual_batch_profile_without_serving_options(tmp_path):
    from app.services.registered_dispatch import validate_registration_profile
    from app.services.registered_profiles import valid_profile

    _, _, scope, _, _ = registered_scope(tmp_path)
    profile = scope["profile"]
    plan = profile["plan"]
    plan["model_options"] = {}
    plan["serving_auth_contract"] = None
    plan["workload"].update(
        kind="batch", port=None, auth_secret=None, command=["nvidia-smi"], args=[]
    )
    assert valid_profile(profile)
    validate_registration_profile(
        "org-a",
        scope["operation_id"],
        {**scope["binding"], "name": "gpu-check"},
        "gpu",
        profile,
    )
    plan["model_options"] = {"model_name": "unrequested/model"}
    assert not valid_profile(profile)
    from harness_jobs.identity import OperationRefused

    with pytest.raises(OperationRefused):
        validate_registration_profile(
            "org-a",
            scope["operation_id"],
            {**scope["binding"], "name": "gpu-check"},
            "gpu",
            profile,
        )


def test_registered_batch_preview_preserves_real_batch_execution(tmp_path):
    from superplane_executor.deployment_plan import validate_request

    _, handoff, scope, target, _ = registered_scope(tmp_path)
    plan = scope["profile"]["plan"]
    plan["model_options"] = {}
    plan["serving_auth_contract"] = None
    plan["workload"].update(
        kind="batch", port=None, auth_secret=None, command=["nvidia-smi"], args=[]
    )
    scope["profile_path"].write_text(
        render_registered_profiles("org-a", "adp-a", {"gpu": scope["profile"]})
    )
    preview = approved_preview(
        handoff, target=target, name="gpu-check", model_options={}, **scope
    )
    validated = validate_request(
        preview.request,
        preview.deployment_target,
        org_id=scope["principal"].org_id,
        workspace_id=scope["principal"].workspace_id,
    )
    assert validated.data["workload"]["kind"] == "batch"
    assert validated.data["workload"]["command"] == ["nvidia-smi"]


@pytest.mark.parametrize(
    "changed",
    [
        None,
        "aws_account_id",
        "region",
        "namespace",
        "credential_reference_id",
        "cluster_arn",
    ],
)
def test_native_registration_uses_exact_installed_profile_without_lifecycle(
    tmp_path, monkeypatch, changed
):
    from app.config import settings
    from app.services.registration_target_policy import require_registered_target_policy
    from fastapi import HTTPException

    _, _, scope, _, _ = registered_scope(tmp_path)
    monkeypatch.setattr(
        settings, "superplane_controller_profiles_file", str(scope["profile_path"])
    )
    monkeypatch.setattr(settings, "superplane_lifecycle_config_file", "")
    # Explicitly bound profiles retain the existing exact-namespace contract.
    profile = {"binding": scope["binding"], "plan": scope["profile"]["plan"]}
    scope["profile_path"].write_text(
        render_registered_profiles("org-a", "adp-a", {"gpu": profile})
    )
    binding = {**scope["binding"], "name": "gpu-check"}
    if changed:
        binding[changed] = {
            "aws_account_id": "000000000003",
            "region": "eu-west-1",
            "namespace": "different",
            "credential_reference_id": "different",
            "cluster_arn": "arn:aws:eks:us-west-2:000000000002:cluster/different",
        }[changed]
        with pytest.raises(HTTPException) as error:
            require_registered_target_policy(
                "org-a", "adp-a", scope["operation_id"], binding
            )
        assert error.value.status_code == 403
    else:
        require_registered_target_policy(
            "org-a", "adp-a", scope["operation_id"], binding
        )


def test_direct_native_batch_seals_only_capacity_effects_and_real_helper_shape(
    tmp_path,
):
    from dataclasses import replace
    from harness_jobs.identity import OperationRefused
    from superplane_executor.deployment_plan import validate_request

    _, handoff, scope, target, _ = registered_scope(tmp_path)
    plan = scope["profile"]["plan"]
    plan.pop("node_bootstrap")
    plan.pop("network")
    plan.update(
        bootstrap_mode="skypilot-native",
        accelerators=["A10G:1"],
        model_options={},
        serving_auth_contract=None,
    )
    plan["regions"] = plan["regions"][:1]
    plan["workload"].update(
        kind="batch",
        port=None,
        auth_secret=None,
        command=["/cuda-samples/sample"],
        args=[],
    )
    handoff["operation"].update(
        allowed_regions=["us-west-2"], join_path_by_region={"us-west-2": "native"}
    )
    handoff["task"]["resources"] = {
        "cloud": "aws",
        "region": "us-west-2",
        "use_spot": True,
        "accelerators": {"A10G": 1},
    }
    handoff["task"]["run"] = "sleep 600"
    scope["profile_path"].write_text(
        render_registered_profiles("org-a", "adp-a", {"gpu": scope["profile"]})
    )
    preview = approved_preview(
        handoff,
        target=target,
        name="gpu-check",
        model_options={},
        execution_mode="issue-agent",
        **scope,
    )
    assert preview.deployment_request["execution_mode"] == "issue-agent"
    assert preview.request.parameters["registered_execution_mode"] == "issue-agent"
    assert [
        step["operation_kind"]
        for step in json.loads(preview.request.parameters["execution_steps"])
    ] == ["launch", "delete_cluster"]
    validated = validate_request(
        preview.request,
        target,
        org_id=scope["principal"].org_id,
        workspace_id=scope["principal"].workspace_id,
    )
    assert validated.data["workload"]["kind"] == "batch"
    for key, value in (
        ("registered_execution_mode", "other"),
        ("registered_retention", "retain"),
    ):
        changed = replace(
            preview.request, parameters={**preview.request.parameters, key: value}
        )
        with pytest.raises(OperationRefused):
            validate_request(
                changed,
                target,
                org_id=scope["principal"].org_id,
                workspace_id=scope["principal"].workspace_id,
            )


@pytest.mark.parametrize(
    "nodes,replicas,model",
    [(1, 1, "org/model-a"), (2, 2, "org/model-b"), (4, 4, "org/model-c")],
)
def test_reusable_nebius_serving_profile_resolves_each_request(
    tmp_path, nodes, replicas, model
):
    from tests.test_nebius_deployment_plan import nebius_profile
    from tests.test_controller_deployment_plan import profile_fixture
    from superplane_executor.deployment_plan import validate_request

    handoff, scope = fixture(tmp_path)
    binding = scope["binding"]
    defaults = profile_fixture("00000000-0000-0000-0000-000000000003")
    plan = nebius_profile(spot=True, count=4)
    plan.update(
        provider="nebius",
        bootstrap_mode="skypilot-hybrid",
        serving_runtime="vllm",
        physical_gpus=1,
        model_options=defaults["model_options"],
        workload=defaults["workload"],
        serving_auth_contract=defaults["serving_auth_contract"],
        cluster_arn=binding["cluster_arn"],
        endpoint=binding["endpoint"],
        namespace=binding["namespace"],
        credential_reference={
            "credential_id": binding["credential_reference_id"],
            "credential_service": "aws",
            "credential_label": scope["credential_label"],
        },
    )
    scope["profile"]["plan"] = plan
    scope["operation_id"] = "62fb8cdb-5671-4aa3-b038-488aece10001"
    scope["execution_mode"] = "issue-agent"
    scope["profile_path"].write_text(
        render_registered_profiles("org-a", "adp-a", {"gpu": scope["profile"]})
    )
    handoff["task"].update(
        num_nodes=nodes,
        resources={
            "cloud": "nebius",
            "region": "eu-north1",
            "accelerators": {"H100": 1},
            "use_spot": True,
        },
    )
    handoff["operation"].update(
        provider="nebius",
        allowed_regions=["eu-north1"],
        join_path_by_region={"eu-north1": "hybrid"},
    )
    options = defaults["model_options"] | {"replicas": replicas, "model_name": model}
    target = {
        key: plan[key]
        for key in (
            "cluster_id",
            "cluster_arn",
            "endpoint",
            "namespace",
            "provider_account_id",
        )
    }
    preview = approved_preview(
        handoff, target=target, name="request-model", model_options=options, **scope
    )
    validated = validate_request(
        preview.request, target, org_id="org-a", workspace_id="workspace-a"
    )
    assert validated.data["node_count"] == nodes
    assert validated.data.get("serving_replicas", 1) == replicas
    assert validated.data["workload"]["command"] == [
        "python3",
        "/opt/adp-serving/serve.py",
    ]
    assert validated.data["workload"]["args"][1] == model
    assert len(validated.hybrid["nodes"]) == nodes
    assert scope["profile"]["plan"]["node_count"] == 4
    assert scope["profile"]["plan"]["model_options"]["model_name"] == "fixture/model"
    # An exact approved model/count change must create a different request digest.
    changed = approved_preview(
        handoff,
        target=target,
        name="request-model",
        model_options=options | {"model_name": "org/other"},
        **scope,
    )
    assert (
        changed.request.parameters["controller_request_sha256"]
        != preview.request.parameters["controller_request_sha256"]
    )


async def test_selector_profile_reuses_one_installation_for_two_workspace_namespaces(
    tmp_path, monkeypatch
):
    from app.config import settings
    from app.services.registration_target_policy import require_registered_target_policy
    from app.services.registered_profiles import (
        installed_profile,
        probe_installed_adapter,
    )
    from superplane_executor.deployment_plan import document_digest, validate_request

    _, handoff, scope, target, _ = registered_scope(tmp_path)
    path = scope["profile_path"]
    original = path.read_bytes()
    monkeypatch.setattr(settings, "superplane_controller_profiles_file", str(path))
    digests = []
    for suffix in ("1" * 32, "2" * 32):
        namespace = "sp-ws-" + suffix
        binding = {**scope["binding"], "namespace": namespace}
        require_registered_target_policy(
            "org-a", "adp-a", scope["operation_id"], {**binding, "name": "gpu-check"}
        )
        profile = installed_profile(path, "org-a", "adp-a", "gpu", binding)
        assert profile["plan"]["namespace"] == namespace
        assert profile["plan"]["cluster_arn"] == target["cluster_arn"]

        async def inspect(observed_binding, profile_id, observed_profile):
            assert observed_binding == binding
            assert observed_profile == profile
            return {
                "version": 1,
                "binding_digest": document_digest(binding),
                "profile_digest": document_digest(profile),
                "operation_id": scope["operation_id"],
                "profile_id": profile_id,
                "checked_at": datetime.now(UTC).isoformat(),
                "checks": {"execution_plan": True},
            }

        readiness = await probe_installed_adapter(
            path,
            "org-a",
            "adp-a",
            binding,
            inspect,
            operation_id=scope["operation_id"],
            required_checks=("execution_plan",),
        )
        assert readiness == {"available": True, "profiles": ["gpu"], "missing": []}
        selected_scope = {**scope, "binding": binding, "profile": profile}
        selected_target = {**target, "namespace": namespace}
        preview = approved_preview(
            handoff,
            target=selected_target,
            name="model-server",
            model_options=profile["plan"]["model_options"],
            **selected_scope,
        )
        validated = validate_request(
            preview.request,
            preview.deployment_target,
            org_id=scope["principal"].org_id,
            workspace_id=scope["principal"].workspace_id,
        )
        assert validated.data["namespace"] == namespace
        assert preview.request.parameters[
            "registered_profile_sha256"
        ] == document_digest(profile)
        digests.append(document_digest(profile))
        assert path.read_bytes() == original
    assert digests[0] != digests[1]


@pytest.mark.parametrize(
    "changed", ["cluster_arn", "endpoint", "aws_account_id", "credential_reference_id"]
)
def test_selector_namespace_binding_keeps_installed_cluster_identity(
    tmp_path, monkeypatch, changed
):
    from app.config import settings
    from app.services.registration_target_policy import require_registered_target_policy
    from fastapi import HTTPException

    _, _, scope, _, _ = registered_scope(tmp_path)
    monkeypatch.setattr(
        settings, "superplane_controller_profiles_file", str(scope["profile_path"])
    )
    binding = {
        **scope["binding"],
        "name": "gpu-check",
        "namespace": "sp-ws-" + "1" * 32,
    }
    binding[changed] = {
        "cluster_arn": f"arn:aws:eks:us-west-2:{ACCOUNT}:cluster/other",
        "endpoint": "https://other.example.invalid",
        "aws_account_id": "000000000003",
        "credential_reference_id": "other-credential",
    }[changed]
    with pytest.raises(HTTPException) as error:
        require_registered_target_policy(
            "org-a", "adp-a", scope["operation_id"], binding
        )
    assert error.value.status_code == 403
