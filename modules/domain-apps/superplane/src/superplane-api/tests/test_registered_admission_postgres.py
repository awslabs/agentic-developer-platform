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
    from tests.controller_network_support import runtime_support

    installed["node_bootstrap"] = runtime_support().descriptor(
        installed["provider_account_id"], binding["cluster_arn"].split(":")[3]
    )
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


@pytest.mark.parametrize(
    "fault", [None, "run", "approval", "workspace", "workload", "kind"]
)
@pytest.mark.parametrize("workload_kind", ["serving", "batch"])
async def test_protected_issue_http_admission_preserves_real_approval_and_dispatch(
    registered, fault, workload_kind
):
    import hashlib
    import httpx
    from fastapi import Depends, FastAPI
    from superplane_auth.policy import DomainTokenPolicy
    from app.current_identity import CurrentIdentity
    from app.database import get_session
    from app.domain_guard import enforce_domain_authorization
    from app.routers.proxy import router

    context = registered
    original_policy = context.policy_path.read_text()
    if workload_kind == "batch" or fault == "kind":
        from app.schemas.proxy import CreateBatchRequest
        from superplane_executor.deployment_plan import BATCH_FIELDS

        policy = json.loads(context.policy_path.read_text())
        plan = policy["tenants"][str(context.org_id)]["registered_profiles"][
            "approved-model"
        ]["plan"]
        plan["model_options"] = {}
        plan["serving_auth_contract"] = None
        plan["workload"].update(
            kind="batch", port=None, auth_secret=None, command=["nvidia-smi"], args=[]
        )
        context.policy_path.write_text(json.dumps(policy))
        if workload_kind == "batch":
            original = context.registered_body
            context.registered_body = CreateBatchRequest(
                operation_id=original.operation_id,
                profile_id=original.profile_id,
                name="gpu-check",
                planning=original.planning,
                product_run_id=original.product_run_id,
                batch_options={key: plan["workload"][key] for key in BATCH_FIELDS},
            )
            if fault == "kind":
                context.policy_path.write_text(original_policy)
    application = FastAPI(dependencies=[Depends(enforce_domain_authorization)])
    application.include_router(router)
    application.state.domain_policy = DomainTokenPolicy(
        allowed_client_ids=["client"], expected_issuer="https://issuer.example.invalid"
    )
    application.state.trust_composition = context.composition
    admissions = []

    class Identity:
        @property
        def transport(self):
            return self

        async def read(self, **kwargs):
            return CurrentIdentity(
                "requester", "human", "adp-test", "membership", True, True
            )

        async def post(self, route, payload, **kwargs):
            assert route == "/issue-admission"
            assert payload["run_credential"] == "run-proof"
            assert payload["workload_token"] == "pod-proof"
            assert payload["workspace_id"] == str(context.workload_id)
            admissions.append(payload)
            return {
                "version": 1,
                "org_id": str(context.org_id),
                "adp_org_id": "adp-test",
                "workspace_id": str(context.workload_id),
                "product_run_id": "fixture-product-run",
                "subject": "requester",
                "request_sha256": payload["request_sha256"],
            }

    application.state.current_identity_reader = Identity()

    async def database_session():
        async with context.sessions() as session:
            yield session

    application.dependency_overrides[get_session] = database_session
    collection = "batch-jobs" if workload_kind == "batch" else "deployments"
    base = f"/workspaces/{context.workload_id}/{collection}"
    body = context.registered_body.model_dump(mode="json", exclude_none=True)
    headers = {"X-Adp-Run-Credential": "run-proof", "X-Adp-Workload-Token": "pod-proof"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application),
        base_url="https://fixture.invalid",
    ) as client:
        if fault == "run":
            body["product_run_id"] = "unrelated-run"
        preview = await client.post(base + "/preview", json=body, headers=headers)
        if fault in {"run", "kind"}:
            assert preview.status_code == (403 if fault == "run" else 409), preview.text
        else:
            assert preview.status_code == 200, preview.text
            assert (
                preview.json()["controller_plan"]["workload"]["kind"] == workload_kind
            )
            assert (
                admissions[-1]["request_sha256"]
                == hashlib.sha256(
                    b"POST\n"
                    + (base + "/preview").encode()
                    + b"\n"
                    + preview.request.content
                ).hexdigest()
            )
            body["approval_id"] = str(await context.approve(preview.json()))
            body["plan_revision"] = preview.json()["revision"]
            if fault == "approval":
                body.pop("approval_id")
            if fault == "workload":
                if workload_kind == "batch":
                    body["batch_options"]["command"] = ["unapproved-command"]
                else:
                    body["model_name"] = "unapproved/model"
            if fault == "workspace":
                async with context.connections.connect() as connection:
                    await connection.execute(
                        "UPDATE workspace_grants SET revoked_at=now() WHERE workspace_id=$1 AND principal='requester'",
                        context.workload_id,
                    )
            response = await client.post(base, json=body, headers=headers)
            if fault:
                assert response.status_code in {400, 403, 409, 422}, response.text
            else:
                assert response.status_code in {200, 201, 202}, response.text
                repeated = await client.post(base, json=body, headers=headers)
                assert (
                    repeated.json()["operation_id"] == response.json()["operation_id"]
                )
        async with context.connections.connect() as connection:
            assert await connection.fetchval(
                "SELECT count(*) FROM harness_operations"
            ) == (0 if fault else 1)
            if not fault:
                assert (
                    await connection.fetchval(
                        "SELECT workload_kind FROM deployments WHERE operation_id=$1",
                        context.registered_body.operation_id,
                    )
                    == workload_kind
                )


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
            operation_connection=connection,
            operation_id=result.operation_id,
            org_id=str(registered.org_id),
            workspace_id=str(registered.workload_id),
            deployment_id=str(result.deployment_id),
        )


@pytest.mark.parametrize(
    "changed_field", ["product_run_id", "task", "budget_usd", "drop_planning"]
)
async def test_registered_replay_refuses_changed_run_or_handoff(
    registered, changed_field
):
    await review_and_create(registered)
    repeated = registered.registered_body.model_copy(deep=True)
    if changed_field == "product_run_id":
        repeated.product_run_id = "different-product-run"
    elif changed_field == "task":
        repeated.planning["task"]["name"] = "different-capacity"
    elif changed_field == "drop_planning":
        repeated.planning = None
    else:
        repeated.planning["operation"]["budget_usd"] = "0.01"
    with registered.actor(workspace_id=registered.workload_id):
        async with registered.sessions() as db:
            message = (
                "registered planning"
                if changed_field == "drop_planning"
                else "replay changed"
            )
            with pytest.raises(ProvisioningRefused, match=message):
                await create_deployment(
                    registered.workload_id,
                    repeated,
                    registered.org_id,
                    db,
                    registered.api_request,
                )
    async with registered.connections.connect() as connection:
        assert await connection.fetchval("SELECT count(*) FROM harness_operations") == 1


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


async def test_registered_deployment_teardown_uses_original_destination(registered):
    from harness_jobs.leases import acquire, close
    from app.routers.proxy import list_deployments
    from tests.test_controller_deployment_postgres import approved_teardown

    created, _ = await review_and_create(registered)
    async with registered.connections.connect() as connection:
        attempt = await connection.fetchval(
            "SELECT attempt_id FROM harness_operations WHERE operation_id=$1",
            created.operation_id,
        )
        lease = await acquire(
            connection,
            operation_id=created.operation_id,
            holder="isolated-original-worker",
            attempt_id=attempt,
        )
        await connection.execute(
            "UPDATE harness_operations SET state='failed' WHERE operation_id=$1",
            created.operation_id,
        )
        assert await close(
            connection,
            operation_id=created.operation_id,
            reason="isolated source stopped before effects",
            fence_token=lease.fence_token,
            holder=lease.holder,
        )
    with registered.actor(workspace_id=registered.workload_id):
        async with registered.sessions() as db:
            progress = await list_deployments(
                registered.workload_id, registered.org_id, db, registered.api_request
            )
    assert progress.total == 1
    assert progress.deployments[0].operation_id == created.operation_id
    assert progress.deployments[0].status == "NeedsRecovery"
    assert progress.deployments[0].cleanup_status == "review-required"
    stopped = await approved_teardown(registered, created)
    assert stopped.operation_id != created.operation_id
    assert stopped.cleanup_status == "unconfirmed"
    async with registered.connections.connect() as connection:
        payload = await connection.fetchval(
            "SELECT request_payload FROM harness_operations WHERE operation_id=$1",
            stopped.operation_id,
        )
        cleanup = decode_payload(payload)
        assert cleanup.action == "teardown"
        assert cleanup.parameters["registered_spot"] == "true"
        assert (
            cleanup.parameters["controller_source_operation_id"] == created.operation_id
        )
        assert cleanup.parameters["product_run_id"] == "fixture-product-run"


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
                operation_connection=connection,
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


@pytest.mark.parametrize("paid_task", [False, True])
async def test_worker_target_requires_current_registration_receipt(
    registered, tmp_path, paid_task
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
    from superplane_executor.task_registry import TaskRegistry

    registry_class = TaskRegistry if paid_task else AssignmentRegistry
    options = (
        {"original": operation, "write_private": None, "assignment_file": None}
        if paid_task
        else {}
    )
    registry = registry_class(
        **options,
        domain_pool=SimpleNamespace(acquire=registered.connections.connect),
        execution_pool=SimpleNamespace(acquire=registered.connections.connect),
        authority=None,
        instance_file=tmp_path / "unused-instance",
        token_dir=tmp_path / "unused-tokens",
        submitter_id="controller",
        validate_plan=None,
    )
    target = await registry.target(operation, "original-controller")
    assert target["workspace_id"] == str(registered.workload_id)
    assert target["cluster_arn"] == registered.preview.deployment_target["cluster_arn"]
    assert target["namespace_uid"] == "namespace-uid"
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
        # This fixture simulates the provider, including its selected Product
        # session. Retain the real operation preflight and avoid ambient AWS.
        from superplane_executor import provider_session

        async def selected_session(authority, operation, region, **kwargs):
            await authority.preflight(operation)
            identity = runtime.cloud.get_caller_identity()
            runtime.cloud._superplane_role_arn = (
                f"arn:aws:iam::{identity['Account']}:role/"
                + identity["Arn"].split("/")[1]
            )
            return runtime.cloud

        monkeypatch.setattr(provider_session, "session_for", selected_session)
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


@pytest.mark.parametrize("kind", ["serving", "batch"])
@pytest.mark.parametrize(
    "fault", [None, "disabled", "revoked", "read-only", "foreign-org", "receipt"]
)
async def test_registered_catalog_discovers_current_regional_profiles_without_admission(
    registered,
    monkeypatch,
    kind,
    fault,
):
    from app.config import settings
    from app.models.workspace_grant import WorkspaceGrantRecord
    from app.routers.proxy import batch_profiles, deployment_profiles
    from tests.test_nebius_deployment_plan import hybrid_fixture

    context = registered
    document = json.loads(context.policy_path.read_text())
    tenant = document["tenants"][str(context.org_id)]
    original = tenant["registered_profiles"]["approved-model"]
    profiles = {}
    regions = [
        "us-east-1",
        "us-east-2",
        "us-west-1",
        "eu-west-1",
        "eu-west-2",
        "eu-central-1",
        "ap-south-1",
    ]
    for region in regions:
        profile = deepcopy(original)
        plan = profile["plan"]
        for key in ("network", "node_bootstrap"):
            plan.pop(key, None)
        plan.update(bootstrap_mode="skypilot-hybrid", hybrid=hybrid_fixture(1))
        plan["regions"] = [{**plan["regions"][1], "region": region}]
        plan.update(accelerators=["L4:1"], max_gpus_per_node=1, physical_gpus=1)
        profiles[region] = profile
    batch = deepcopy(profiles[regions[0]])
    batch["plan"]["model_options"] = {}
    batch["plan"]["serving_auth_contract"] = None
    batch["plan"]["workload"].update(
        kind="batch", port=None, auth_secret=None, command=["nvidia-smi"], args=[]
    )
    profiles["batch-check"] = batch
    foreign = deepcopy(profiles[regions[0]])
    foreign["selector"]["project_id"] = "other-project"
    profiles["foreign-project"] = foreign
    stale = deepcopy(profiles[regions[0]])
    # Selector namespaces bind from the receipt; cluster identity remains pinned.
    stale["plan"]["endpoint"] = "https://stale.example.invalid"
    profiles["stale-target"] = stale
    malformed = deepcopy(profiles[regions[0]])
    malformed["plan"]["workload"]["image"] = "not-a-pinned-image"
    profiles["invalid-plan"] = malformed
    tenant["registered_profiles"] = profiles
    context.policy_path.write_text(json.dumps(document))
    monkeypatch.setattr(
        settings, "superplane_direct_execution_enabled", fault != "disabled"
    )
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)

    async def forbidden(*args, **kwargs):
        pytest.fail("registered configuration discovery contacted managed execution")

    monkeypatch.setattr(context.composition.dispatcher, "ready", forbidden)
    if fault in {"revoked", "read-only"}:
        async with context.sessions() as db:
            grant = await db.scalar(
                select(WorkspaceGrantRecord).where(
                    WorkspaceGrantRecord.workspace_id == context.workload_id,
                    WorkspaceGrantRecord.principal == "requester",
                )
            )
            if fault == "revoked":
                grant.revoked_at = datetime.now(UTC)
            else:
                grant.permissions = "workspace:read"
            await db.commit()
    if fault == "receipt":
        async with context.sessions() as db:
            workspace = await db.get(Workspace, context.workload_id)
            workspace.namespace_name = "changed-namespace"
            await db.commit()
    org_id = uuid.uuid4() if fault == "foreign-org" else context.org_id
    from app.services.proxy import ProxyError

    with context.actor(workspace_id=context.workload_id):
        async with context.sessions() as db:
            if fault == "foreign-org":
                with pytest.raises(ProxyError, match="Workspace not found"):
                    await deployment_profiles(
                        context.workload_id, context.api_request, org_id, db
                    )
                return
            route = batch_profiles if kind == "batch" else deployment_profiles
            result = await route(context.workload_id, context.api_request, org_id, db)
    assert result["capacity_verified"] is False
    assert result["can_submit"] is (fault is None)
    if fault in {None, "disabled"}:
        cluster_arn = context.preview.deployment_target["cluster_arn"]
        assert result["target"] == {
            "cluster_name": cluster_arn.rsplit("/", 1)[-1],
            "region": cluster_arn.split(":")[3],
        }
        expected = ["batch-check"] if kind == "batch" else sorted(regions)
        assert [item["profile_id"] for item in result["profiles"]] == expected
        for item in result["profiles"]:
            assert item["workload_kind"] == kind
            assert item["provider"] == "aws" and item["spot"] is True
            assert item["accelerators"] == ["L4:1"]
            assert item["max_resource_units"] == 1
            assert item["execution_mode"] == ("issue-agent" if fault is None else None)
            assert item["can_submit"] is (fault is None)
        assert not any(
            key in json.dumps(result)
            for key in (
                "credential_reference",
                "role_arn",
                "auth_secret",
                "certificate_authority",
                "instance_profile",
                "subnet_id",
                "security_group",
                "namespace_uid",
                "cluster_arn",
                "endpoint",
            )
        )
    else:
        assert result["profiles"] == []
        assert "target" not in result
    async with context.connections.connect() as connection:
        for table in (
            "harness_operations",
            "controller_deployment_operations",
            "operation_budget_reservations",
        ):
            assert await connection.fetchval("SELECT count(*) FROM " + table) == 0


@pytest.mark.parametrize("collection", ["deployment-profiles", "batch-profiles"])
@pytest.mark.parametrize("direct_enabled", [False, True])
@pytest.mark.parametrize(
    "fault", [None, "query", "body", "mixed-human", "foreign-workspace", "revoked"]
)
async def test_issue_catalog_http_preserves_original_authority_without_paid_admission(
    registered,
    monkeypatch,
    collection,
    direct_enabled,
    fault,
):
    import hashlib
    import httpx
    from fastapi import Depends, FastAPI
    from superplane_auth.policy import DomainTokenPolicy
    from app.current_identity import CurrentIdentity
    from app.database import get_session
    from app.domain_guard import enforce_domain_authorization
    from app.management import enforce_management_surface
    from app.config import settings
    from app.models.workspace_grant import WorkspaceGrantRecord
    from app.routers.proxy import router
    from tests.test_nebius_deployment_plan import hybrid_fixture

    context = registered
    document = json.loads(context.policy_path.read_text())
    plan = document["tenants"][str(context.org_id)]["registered_profiles"][
        "approved-model"
    ]["plan"]
    for key in ("network", "node_bootstrap"):
        plan.pop(key, None)
    plan.update(
        bootstrap_mode="skypilot-hybrid",
        hybrid=hybrid_fixture(1),
        regions=[plan["regions"][1]],
        accelerators=["L4:1"],
        max_gpus_per_node=1,
        physical_gpus=1,
    )
    if collection == "batch-profiles":
        plan["model_options"] = {}
        plan["serving_auth_contract"] = None
        plan["workload"].update(
            kind="batch", port=None, auth_secret=None, command=["nvidia-smi"], args=[]
        )
    context.policy_path.write_text(json.dumps(document))
    calls = []
    monkeypatch.setenv("SUPERPLANE_MANAGEMENT_ONLY", "true")
    monkeypatch.setattr(settings, "superplane_direct_execution_enabled", direct_enabled)
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)
    application = FastAPI(
        dependencies=[
            Depends(enforce_domain_authorization),
            Depends(enforce_management_surface),
        ]
    )
    application.include_router(router)
    application.state.domain_policy = DomainTokenPolicy(
        allowed_client_ids=["client"],
        expected_issuer="https://issuer.example.invalid",
    )
    application.state.trust_composition = context.composition

    class Identity:
        @property
        def transport(self):
            return self

        async def read(self, **kwargs):
            return CurrentIdentity(
                "requester", "human", "adp-test", "membership", True, True
            )

        async def post(self, route, payload, **kwargs):
            calls.append(payload)
            assert route == "/issue-admission"
            assert payload["run_credential"] == "run-proof"
            assert payload["workload_token"] == "pod-proof"
            assert payload["workspace_id"] == str(context.workload_id)
            return {
                "version": 1,
                "org_id": str(context.org_id),
                "adp_org_id": "adp-test",
                "workspace_id": str(uuid.uuid4())
                if fault == "foreign-workspace"
                else str(context.workload_id),
                "product_run_id": "fixture-product-run",
                "subject": "requester",
                "request_sha256": payload["request_sha256"],
            }

    application.state.current_identity_reader = Identity()

    async def database_session():
        async with context.sessions() as session:
            yield session

    application.dependency_overrides[get_session] = database_session
    if fault == "revoked":
        async with context.sessions() as db:
            grant = await db.scalar(
                select(WorkspaceGrantRecord).where(
                    WorkspaceGrantRecord.workspace_id == context.workload_id,
                    WorkspaceGrantRecord.principal == "requester",
                )
            )
            grant.revoked_at = datetime.now(UTC)
            await db.commit()
    path = f"/workspaces/{context.workload_id}/{collection}"
    headers = {"X-Adp-Run-Credential": "run-proof", "X-Adp-Workload-Token": "pod-proof"}
    if fault == "mixed-human":
        headers["Authorization"] = "Bearer borrowed-session"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application),
        base_url="https://fixture.invalid",
    ) as client:
        response = await client.request(
            "GET",
            path + ("?workspace=other" if fault == "query" else ""),
            headers=headers,
            content=b"{}" if fault == "body" else b"",
        )
    assert response.status_code == (200 if fault is None else 403), response.text
    if fault is None:
        result = response.json()
        assert result["workspace_id"] == str(context.workload_id)
        assert result["capacity_verified"] is False
        assert result["can_submit"] is direct_enabled
        assert len(result["profiles"]) == 1
        cluster_arn = context.preview.deployment_target["cluster_arn"]
        assert result["target"] == {
            "cluster_name": cluster_arn.rsplit("/", 1)[-1],
            "region": cluster_arn.split(":")[3],
        }
        assert result["profiles"][0]["regions"] != [result["target"]["region"]]
        assert (
            calls[0]["request_sha256"]
            == hashlib.sha256(b"GET\n" + path.encode() + b"\n").hexdigest()
        )
    async with context.connections.connect() as connection:
        for table in (
            "harness_operations",
            "controller_deployment_operations",
            "operation_budget_reservations",
        ):
            assert await connection.fetchval("SELECT count(*) FROM " + table) == 0
