"""Registered Spot planning enters the existing approval, quota and admission path."""

import json
import uuid
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from harness_jobs.identity import OperationRefused, decode_payload
from sqlalchemy import select
from superplane_executor.deployment_plan import compact, document_digest
from superplane_executor.deployment_registry import registration_values
from superplane_executor.registry import AssignmentRegistry

from app import database
from app.models.cloud_account import CloudAccount
from app.models.cluster import Cluster
from app.models.organization import Organization
from app.models.workspace import Workspace
from app.routers.proxy import create_deployment, preview_deployment
from app.schemas.proxy import CreateDeploymentRequest
from app.services import controller_deployments
from app.services.provisioning import ProvisioningRefused
from app.services.registered_profiles import render_registered_profiles
from tests.test_lifecycle_api_postgres import lifecycle as lifecycle
from tests.test_operation_budget_ledger_postgres import (
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
)
from tests.test_registered_dispatch import registered_scope

pytest_plugins = ("tests.test_controller_deployment_postgres",)


@pytest.fixture
async def registered(workload, monkeypatch, tmp_path):
    context = workload
    _, handoff, scope, _, installed = registered_scope(tmp_path)
    binding, profile = scope["binding"], scope["profile"]
    target = context.preview.deployment_target
    for key in ("cluster_arn", "endpoint", "namespace"):
        binding[key] = target[key]
        installed[key] = target[key]
    installed["cluster_id"] = target["cluster_id"]
    installed["network"]["cluster"]["cluster_id"] = target["cluster_id"]
    installed["provider_account_id"] = target["provider_account_id"]
    binding["aws_account_id"] = target["provider_account_id"]
    binding["credential_reference_id"] = "cred-fixture"
    binding["role_arn"] = f"arn:aws:iam::{binding['aws_account_id']}:role/fixture"
    profile["selector"].update(
        aws_account_id=binding["aws_account_id"],
        credential_reference_id=binding["credential_reference_id"],
        role_arn=binding["role_arn"],
    )
    installed["credential_reference"]["credential_id"] = "cred-fixture"
    profile["plan"] = {**installed, "provider": "aws", "spot": True}
    handoff["operation"].update(
        workspace=str(context.workload_id),
        target=binding["cluster_arn"].rsplit("/", 1)[-1],
        deadline_utc=(datetime.now(UTC) + timedelta(seconds=600)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
    )
    receipt = {
        **binding,
        "schema_version": 1,
        "name": "workspace",
        "cluster_name": "workspace",
    }
    async with context.sessions() as db:
        workspace = await db.get(Workspace, context.workload_id)
        cluster = await db.get(Cluster, workspace.cluster_id)
        account = await db.scalar(
            select(CloudAccount).where(CloudAccount.id == workspace.aws_account_id)
        )
        workspace.status = cluster.status = "registered"
        workspace.operation_request_json = compact(receipt)
        cluster.cloud_provider = "aws"
        cluster.workspace_id = workspace.id
        cluster.actual_state_json = {
            "external_registration": {
                "namespace_uid": binding["namespace_uid"],
                "cluster_created_at": binding["cluster_created_at"],
                "binding_digest": document_digest(receipt),
            }
        }
        account.cross_account_role_arn = binding["role_arn"]
        await db.commit()
        from app.services.registered_profiles import binding_for_registered_target

        organization = await db.get(Organization, context.org_id)
        assert (
            binding_for_registered_target(workspace, cluster, account, organization)
            == receipt
        )
    context.policy_path.write_text(
        render_registered_profiles(
            str(context.org_id), "adp-test", {"approved-model": profile}
        )
    )
    monkeypatch.setattr(database, "async_session_factory", context.sessions)
    monkeypatch.setattr(
        controller_deployments, "async_session_factory", context.sessions
    )
    from app.services import registered_dispatch

    monkeypatch.setattr(
        registered_dispatch, "async_session_factory", context.sessions, raising=False
    )
    context.registered_body = CreateDeploymentRequest(
        operation_id=uuid.uuid4(),
        profile_id="approved-model",
        name="model-server",
        planning=handoff,
        product_run_id="fixture-product-run",
        **installed["model_options"],
    )
    return context


async def review_and_create(context):
    body = context.registered_body
    with context.actor(workspace_id=context.workload_id):
        async with context.sessions() as db:
            preview = await preview_deployment(
                context.workload_id, body, context.org_id, db
            )
    body.approval_id = await context.approve(preview)
    body.plan_revision = preview["revision"]
    with context.actor(workspace_id=context.workload_id):
        async with context.sessions() as db:
            result = await create_deployment(
                context.workload_id,
                body,
                context.org_id,
                db,
                context.api_request,
            )
    return result, preview


async def test_registered_plan_reserves_one_governed_operation_on_replay(registered):
    result, preview = await review_and_create(registered)
    assert preview["controller_plan"]["workload"]["name"] == "model-server"
    assert preview["approval_request"]["parameters"]["registered_spot"] == "true"
    with registered.actor(workspace_id=registered.workload_id):
        async with registered.sessions() as db:
            repeated = await create_deployment(
                registered.workload_id,
                registered.registered_body,
                registered.org_id,
                db,
                registered.api_request,
            )
    assert repeated.operation_id == result.operation_id
    async with registered.connections.connect() as connection:
        for table in (
            "harness_operations",
            "operation_budget_reservations",
            "harness_dispatch_outbox",
            "controller_deployment_operations",
        ):
            assert await connection.fetchval(f"SELECT count(*) FROM {table}") == 1
        await registration_values(
            connection,
            operation_id=result.operation_id,
            org_id=str(registered.org_id),
            workspace_id=str(registered.workload_id),
            deployment_id=str(result.deployment_id),
        )


async def test_registered_plan_refuses_without_review(registered):
    with registered.actor(workspace_id=registered.workload_id):
        async with registered.sessions() as db:
            with pytest.raises(ProvisioningRefused, match="approval"):
                await create_deployment(
                    registered.workload_id,
                    registered.registered_body,
                    registered.org_id,
                    db,
                    registered.api_request,
                )
    async with registered.connections.connect() as connection:
        assert await connection.fetchval("SELECT count(*) FROM harness_operations") == 0


async def test_registered_namespace_uid_change_refuses_replay_and_registry(registered):
    result, _ = await review_and_create(registered)
    async with registered.connections.connect() as connection:
        raw = await connection.fetchval(
            "SELECT operation_request_json FROM workspaces WHERE id=$1",
            registered.workload_id,
        )
        receipt = json.loads(raw)
        receipt["namespace_uid"] = "recreated-namespace"
        await connection.execute(
            "UPDATE workspaces SET operation_request_json=$1 WHERE id=$2",
            compact(receipt),
            registered.workload_id,
        )
        with pytest.raises(OperationRefused, match="destination changed"):
            await registration_values(
                connection,
                operation_id=result.operation_id,
                org_id=str(registered.org_id),
                workspace_id=str(registered.workload_id),
                deployment_id=str(result.deployment_id),
            )
    with registered.actor(workspace_id=registered.workload_id):
        async with registered.sessions() as db:
            with pytest.raises(ProvisioningRefused, match="destination changed"):
                await create_deployment(
                    registered.workload_id,
                    registered.registered_body,
                    registered.org_id,
                    db,
                    registered.api_request,
                )


async def test_worker_target_requires_current_registration_receipt(
    registered, tmp_path
):
    result, _ = await review_and_create(registered)
    async with registered.connections.connect() as connection:
        await connection.execute(
            "CREATE TABLE observation_leases(scope text PRIMARY KEY, holder text, expires_at timestamptz)"
        )
        await connection.execute(
            "INSERT INTO observation_leases VALUES($1, $2, $3)",
            "controller_management/" + str(registered.org_id),
            "original-controller",
            datetime.now(UTC) + timedelta(minutes=5),
        )
        admitted = await connection.fetchrow(
            "SELECT plan_digest, request_payload FROM harness_operations WHERE operation_id=$1",
            result.operation_id,
        )
    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                operation_id=result.operation_id,
                org_id=str(registered.org_id),
                workspace_id=str(registered.workload_id),
            )
        ),
        request=decode_payload(admitted["request_payload"]),
        plan_digest=admitted["plan_digest"],
    )
    registry = AssignmentRegistry(
        domain_pool=SimpleNamespace(acquire=registered.connections.connect),
        execution_pool=None,
        authority=None,
        instance_file=tmp_path / "unused-instance",
        token_dir=tmp_path / "unused-tokens",
        submitter_id="controller",
        validate_plan=None,
    )
    target = await registry.target(operation, "original-controller")
    assert target["workspace_id"] == str(registered.workload_id)
    assert target["cluster_arn"] == registered.preview.deployment_target["cluster_arn"]
    async with registered.connections.connect() as connection:
        await connection.execute(
            "UPDATE workspaces SET operation_request_json=$1 WHERE id=$2",
            "{}",
            registered.workload_id,
        )
    with pytest.raises(OperationRefused, match="destination changed"):
        await registry.target(operation, "original-controller")


async def test_registered_cleanup_removes_only_original_workload_objects(
    registered, tmp_path, monkeypatch
):
    """Resume a settled source with captured workload UIDs and no live compute."""
    from harness_jobs import OperationStore
    from harness_jobs.execution import CallOutcome, observe, record_intent
    from harness_jobs.execution_plan import admitted_steps, step_key
    from harness_jobs.inventory import AllocationResource
    from harness_jobs.leases import close
    from app.models.controller_node_command import ControllerNodeCommand
    from app.models.deployment import Deployment
    from app.routers.proxy import delete_deployment
    from app.services.deployment_operations import stored_preview
    from superplane_executor.plan import Plan
    from tests.test_controller_deployment_postgres import (
        approved_teardown,
        worker_runtime,
    )

    created, _ = await review_and_create(registered)
    async with registered.sessions.kw["bind"].begin() as db:
        await db.run_sync(ControllerNodeCommand.__table__.create)
    async with registered.sessions() as db:
        intent = await db.get(Deployment, created.deployment_id)
        registered.preview = stored_preview(intent)
    async for runtime in worker_runtime.__wrapped__(registered, tmp_path):
        source = await runtime.publish(created)
        lease = source.operation.grant.lease
        target = registered.preview.deployment_target
        runtime.cloud.ever_created = True
        runtime.cloud.launched_region = source.plan.region_bindings[0]["region"]
        resources = []
        async with runtime.pool.acquire() as db:
            record = await OperationStore().get(
                db, source.operation.grant.principal, created.operation_id
            )
            step = next(
                step
                for step in admitted_steps(record)
                if step.operation_kind == "deploy"
            )
            key = step_key(record, step)
            await record_intent(
                db,
                lease,
                idempotency_key=key,
                provider="aws",
                operation_kind="deploy",
                target=source.plan.cluster_name,
            )
            launch = next(
                step
                for step in admitted_steps(record)
                if step.operation_kind == "launch"
            )
            launch_key = step_key(record, launch)
            await record_intent(
                db,
                lease,
                idempotency_key=launch_key,
                provider="aws",
                operation_kind="launch",
                target=source.plan.cluster_name,
            )
            instance = source.plan.resource_reference(
                "instance",
                runtime.cloud.instance["InstanceId"],
                runtime.cloud.launched_region,
            )
            resources.append(
                AllocationResource(
                    instance, "aws", instance, "instance", frozenset({launch_key})
                )
            )
            for obj in runtime.kube.objects(source.operation, target, source.plan):
                obj = deepcopy(obj)
                obj["metadata"]["uid"] = "original-" + obj["kind"]
                path = runtime.kube.path(target, obj["kind"], obj["metadata"]["name"])
                runtime.kube.stored[path] = obj
                reference = runtime.kube.reference(obj["kind"], obj)
                resources.append(
                    AllocationResource(
                        reference,
                        "aws",
                        reference,
                        "workspace_object",
                        frozenset({key}),
                    )
                )
            await source.finalizer.authority.enumerate_resources(
                db, lease, resources=tuple(resources)
            )
            for operation_key in (key, launch_key):
                await observe(
                    db,
                    lease,
                    idempotency_key=operation_key,
                    outcome=CallOutcome.SUCCEEDED,
                )
            await db.execute(
                "INSERT INTO controller_capacity VALUES($1,$2,$3,'active')",
                lease.org_id,
                lease.workspace_id,
                source.plan.cluster_name,
            )
            await db.execute(
                "UPDATE harness_operations SET state='failed' WHERE operation_id=$1",
                created.operation_id,
            )
            assert await close(
                db,
                operation_id=created.operation_id,
                reason="isolated partial source",
                fence_token=lease.fence_token,
                holder=lease.holder,
            )
        original_paths = set(runtime.kube.stored)
        assert original_paths
        source_deadline = datetime.strptime(
            source.operation.request.parameters["registered_deadline_utc"],
            "%Y-%m-%dT%H:%M:%SZ",
        ).replace(tzinfo=UTC)

        class ExpiredWorkloadClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return (source_deadline + timedelta(seconds=1)).astimezone(tz)

        monkeypatch.setattr("superplane_executor.plan.datetime", ExpiredWorkloadClock)
        with pytest.raises(OperationRefused, match="workload deadline expired"):
            Plan.operation_deadline(source.operation)
        stopped = await approved_teardown(registered, created)
        cleanup = await runtime.publish(stopped)
        assert cleanup.plan.spot_only
        assert (
            Plan.operation_deadline(cleanup.operation)
            == cleanup.operation.grant.lease.runtime_deadline
        )
        runtime.cloud.network.sides = {
            region["region"]: deepcopy(
                cleanup.plan.network["cluster"]["network"]
                if region["region"] == cleanup.plan.cluster_region
                else cleanup.plan.network["regions"][region["region"]]["network"]
            )
            for region in cleanup.plan.region_bindings
        }
        respond = runtime.cloud.network.respond

        def registered_provider_response(region, service, name, arguments):
            response = respond(region, service, name, arguments)
            if name == "describe_cluster":
                response["cluster"]["resourcesVpcConfig"]["vpcId"] = (
                    cleanup.plan.network["cluster"]["network"]["vpc_id"]
                )
            return response

        monkeypatch.setattr(
            runtime.cloud.network, "respond", registered_provider_response
        )
        external_network = deepcopy(runtime.cloud.network.sides)
        await runtime.execute(cleanup)
        assert not runtime.kube.stored
        assert {
            path for method, path in runtime.kube.requests if method == "DELETE"
        } == original_paths
        assert runtime.cloud.launches == 0
        assert runtime.cloud.downs == 1
        assert runtime.cloud.network.sides == external_network
        assert all(
            name.startswith(("describe_", "get_"))
            for _, name, _ in runtime.cloud.network.calls
        )
        with registered.actor(workspace_id=registered.workload_id):
            async with registered.sessions() as db:
                replayed = await delete_deployment(
                    registered.workload_id,
                    created.deployment_id,
                    registered.teardown_body,
                    registered.api_request,
                    registered.org_id,
                    db,
                )
        assert replayed.operation_id == stopped.operation_id
        assert runtime.cloud.downs == 1
        async with registered.sessions() as db:
            workspace = await db.get(Workspace, registered.workload_id)
            cluster = await db.get(Cluster, workspace.cluster_id)
            assert workspace.status == cluster.status == "registered"
            assert workspace.namespace_name == target["namespace"]
            assert cluster.actual_state_json["external_registration"]
        async with runtime.pool.acquire() as db:
            assert await db.fetchval("SELECT count(*) FROM harness_operations") == 2
            assert (
                await db.fetchval(
                    "SELECT state FROM harness_operations WHERE operation_id=$1",
                    stopped.operation_id,
                )
                == "succeeded"
            )
            await db.execute(
                "UPDATE workspaces SET operation_request_json='{}' WHERE id=$1",
                registered.workload_id,
            )
        with pytest.raises(OperationRefused, match="destination changed"):
            await cleanup.registry.target(
                cleanup.operation, cleanup.operation.grant.lease.holder
            )
