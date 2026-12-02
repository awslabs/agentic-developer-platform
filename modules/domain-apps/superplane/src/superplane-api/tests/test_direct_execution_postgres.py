"""Real original-run admission/journals; only AWS, SkyPilot and Kubernetes are fake."""

import asyncio
import json
import time
import uuid
from types import SimpleNamespace

import httpx
import pytest
from app.adapters.harness_connection import HarnessConnections
from app.config import settings
from app.services import direct_execution as direct
from harness_jobs.identity import OperationRefused
from starlette.requests import Request
from superplane_executor.skypilot import SkyPilot
from superplane_executor.workspace import Workspace

from tests.controller_provider_support import Cloud, Kubernetes
from tests.test_lifecycle_api_postgres import lifecycle as lifecycle
from tests.test_operation_budget_ledger_postgres import (
    installation_postgres_url as installation_postgres_url,
)
from tests.test_operation_budget_ledger_postgres import (
    ledger as ledger,
)
from tests.test_registered_admission_postgres import registered as registered

pytest_plugins = ("tests.test_controller_deployment_postgres",)


@pytest.fixture
async def direct_run(registered, monkeypatch):  # noqa: F811
    context = registered
    policy = json.loads(context.policy_path.read_text())
    profile = policy["tenants"][str(context.org_id)]["registered_profiles"][
        "approved-model"
    ]
    plan = profile["plan"]
    plan.pop("node_bootstrap")
    plan.pop("network")
    plan["bootstrap_mode"] = "skypilot-native"
    plan["regions"] = plan["regions"][:1]
    plan["accelerators"] = ["A10G:1"]
    region = plan["regions"][0]["region"]
    from app.routers.proxy import create_batch, preview_batch
    from app.schemas.proxy import BatchOptions, CreateBatchRequest
    from superplane_executor.deployment_plan import BATCH_FIELDS

    old_body = context.registered_body
    plan["model_options"] = {}
    plan["serving_auth_contract"] = None
    plan["workload"].update(
        kind="batch",
        port=None,
        auth_secret=None,
        command=["/cuda-samples/sample"],
        args=[],
    )
    body = CreateBatchRequest(
        operation_id=old_body.operation_id,
        profile_id=old_body.profile_id,
        planning=old_body.planning,
        product_run_id=old_body.product_run_id,
        execution_mode="issue-agent",
        name="gpu-check",
        batch_options=BatchOptions(
            **{key: plan["workload"][key] for key in BATCH_FIELDS}
        ),
    )
    context.registered_body = body
    handoff = body.planning
    handoff["operation"].update(
        allowed_regions=[region], join_path_by_region={region: "native"}
    )
    handoff["task"]["resources"] = {
        "cloud": "aws",
        "region": region,
        "use_spot": True,
        "accelerators": {"A10G": 1},
    }
    handoff["task"]["run"] = "sleep 600"
    context.policy_path.write_text(json.dumps(policy))
    monkeypatch.setattr(settings, "superplane_direct_execution_enabled", True)
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)
    monkeypatch.setattr(
        settings, "superplane_direct_skypilot_url", "https://sky.example.invalid"
    )
    monkeypatch.setattr(
        settings, "superplane_direct_skypilot_token_file", str(context.policy_path)
    )
    monkeypatch.setattr(
        settings,
        "superplane_management_api_server",
        "https://management.example.invalid",
    )
    monkeypatch.setattr(direct, "async_session_factory", context.sessions)
    # Production has distinct pools; exercise that composition to expose lock bugs.
    domain = HarnessConnections(
        context.connections._dsn, context.connections._connect_args
    )
    await domain.open()
    context.composition.domain_connect = domain.connect
    async with context.connections.connect() as connection:
        await connection.execute("""
            CREATE TABLE controller_provider_requests(idempotency_key text PRIMARY KEY,operation_id text,org_id text,workspace_id text,cluster_name text,operation_kind text,request_id text,region text);
            CREATE TABLE controller_capacity(org_id text,workspace_id text,cluster_name text,state text,PRIMARY KEY(org_id,workspace_id,cluster_name));
            CREATE TABLE controller_execution_accounting(operation_id text PRIMARY KEY,org_id uuid,workspace_id uuid,observation json);
        """)
    with context.actor(workspace_id=context.workload_id):
        async with context.sessions() as db:
            preview = await preview_batch(context.workload_id, body, context.org_id, db)
    body.approval_id = await context.approve(preview)
    body.plan_revision = preview["revision"]
    with context.actor(workspace_id=context.workload_id):
        async with context.sessions() as db:
            created = await create_batch(
                context.workload_id, body, context.api_request, context.org_id, db
            )
    result = SimpleNamespace(
        deployment_id=uuid.UUID(str(created["job_id"])),
        operation_id=created["operation_id"],
    )
    data = json.loads(preview["approval_request"]["parameters"]["controller_plan"])
    data["certificate_authority"] = preview["approval_request"]["parameters"][
        "controller_certificate_authority"
    ]
    data["regions"] = json.loads(
        preview["approval_request"]["parameters"]["controller_regions"]
    )
    cloud = Cloud(data)
    cloud.sky_tasks = []
    cloud.launched_region = region
    cloud._superplane_role_arn = (
        f"arn:aws:iam::{data['provider_account_id']}:role/fixture"
    )
    original_cluster = cloud.describe_cluster
    cloud.describe_cluster = lambda **kw: {
        "cluster": {**original_cluster(**kw)["cluster"], "version": "1.32"}
    }
    cloud.describe_images = lambda ImageIds: {
        "Images": [
            {
                "ImageId": i,
                "State": "available",
                "OwnerId": "602401143452",
                "Architecture": "x86_64",
                "RootDeviceType": "ebs",
                "Name": "amazon-eks-node-al2023-x86_64-nvidia-1.32-v20260101",
            }
            for i in ImageIds
        ]
    }

    class CapacityKubernetes(Kubernetes):
        objects = direct.IssueWorkspace.objects
        approved_workload = Workspace.objects

    kube = CapacityKubernetes(cloud)
    monkeypatch.setattr(direct, "IssueWorkspace", lambda _: kube)

    async def session(_):
        return cloud

    monkeypatch.setattr(direct.Context, "session", session)
    handles, states, calls = {}, {}, []

    async def sky_transport(request):
        path = request.url.path
        calls.append(path)
        if path == "/internal/provider-identity":
            return httpx.Response(
                200,
                json={
                    "version": 1,
                    "provider": "aws",
                    "account_id": data["provider_account_id"],
                    "role_arn": cloud._superplane_role_arn,
                    "credential_source": "web_identity",
                    "allocation_tags": ["instance", "volume", "network-interface"],
                    "capacity_constraints": ["physical_gpu_limit"],
                    "spot_guard": 1,
                    "regional_binding_guard": 1,
                },
            )
        if path == "/api/status":
            handle = request.url.params["request_ids"]
            return httpx.Response(
                200, json=[{"request_id": handle, "status": states[handle]}]
            )
        body = json.loads(request.content)
        if path == "/launch":
            cloud.launches += 1
            cloud.exists = cloud.ever_created = True
            cloud.sky_tasks.append(json.loads(body["task"]))
            assert body["retry_until_up"] is False
            assert cloud.sky_tasks[-1]["resources"]["use_spot"] is True
            if cloud.lose_launch_response:
                raise httpx.ReadError("simulated lost provider reply")
        elif path == "/down":
            assert body["purge"] is False
            cloud.exists = False
        else:
            raise AssertionError(path)
        handle = str(uuid.uuid4())
        handles[path] = handle
        states[handle] = "RUNNING" if path == "/launch" else "SUCCEEDED"
        return httpx.Response(200, json=None, headers={"X-Skypilot-Request-ID": handle})

    def sky(origin, token_file, client):
        # Close the unused transport allocated by the production constructor.
        return SkyPilot(
            origin,
            token_file,
            httpx.AsyncClient(transport=httpx.MockTransport(sky_transport)),
        )

    monkeypatch.setattr(direct, "SkyPilot", sky)
    token = context.policy_path.parent / "sky-token"
    token.write_text("test-only-" + "a" * 40)
    monkeypatch.setattr(settings, "superplane_direct_skypilot_token_file", str(token))

    context.protected_delay = 0
    context.timings = []

    async def invoke(action=None, *, run_id="fixture-product-run", operation_id=None):
        protected_calls = 0
        started = time.monotonic()
        raw = (
            json.dumps(
                {
                    "action": action,
                    **({"operation_id": operation_id} if operation_id else {}),
                }
            ).encode()
            if action
            else b""
        )
        scope = {
            "type": "http",
            "method": "POST" if action else "GET",
            "path": f"/workspaces/{context.workload_id}/deployments/{result.deployment_id}/execution",
            "query_string": b"",
            "headers": [
                (b"x-adp-run-credential", b"original-run"),
                (b"x-adp-workload-token", b"original-pod"),
            ],
        }
        proof = {
            "version": 1,
            "subject": "requester",
            "user_id": "original-owner",
            "adp_org_id": "adp-test",
            "org_id": str(context.org_id),
            "workspace_id": str(context.workload_id),
            "product_run_id": run_id,
        }

        async def protected(route, payload, **kwargs):
            nonlocal protected_calls
            protected_calls += 1
            await asyncio.sleep(context.protected_delay)
            assert route == "/issue-admission"
            return {**proof, "request_sha256": payload["request_sha256"]}

        scope["app"] = SimpleNamespace(
            state=SimpleNamespace(
                trust_composition=context.composition,
                current_identity_reader=SimpleNamespace(
                    transport=SimpleNamespace(post=protected)
                ),
            )
        )
        request = Request(scope)
        request._body = raw
        request.state.issue_admission = proof
        with context.actor(workspace_id=context.workload_id):
            async with context.sessions() as db:
                from app.routers.proxy import direct_capacity_response

                answer = await direct_capacity_response(
                    request,
                    db,
                    context.org_id,
                    context.workload_id,
                    result.deployment_id,
                    action,
                    operation_id,
                )
                context.timings.append(
                    {
                        "action": action or "observe",
                        "seconds": time.monotonic() - started,
                        "protected_calls": protected_calls,
                    }
                )
                return answer

    context.direct_result = result
    context.invoke, context.cloud, context.kube = invoke, cloud, kube
    context.sky_handles, context.sky_states, context.sky_calls = handles, states, calls
    try:
        yield context
    finally:
        await domain.aclose()


async def test_original_agent_capacity_launch_replay_join_and_cleanup(direct_run):
    c = direct_run
    c.protected_delay = 0.25
    first = await c.invoke("launch")
    assert first["requests"][0]["status"] == "RUNNING"
    assert c.cloud.launches == 1
    replay = await c.invoke("launch")
    assert replay["requests"] == first["requests"]
    assert c.cloud.launches == 1
    async with c.connections.connect() as connection:
        assert await connection.fetchval(
            "SELECT delivered_at IS NOT NULL FROM harness_dispatch_outbox"
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent"
            )
            == 1
        )
    c.sky_states[c.sky_handles["/launch"]] = "SUCCEEDED"
    ready = await c.invoke()
    assert ready["nodes"][0]["uid"] == "allocated-node-uid"
    assert ready["operation_state"] == "running"
    assert ready["workload"][0]["metadata"]["namespace"] == ready["target"]["namespace"]
    assert ready["workload"][0]["spec"]["template"]["spec"]["tolerations"] == [
        {
            "key": "superplane.ai/capacity",
            "operator": "Equal",
            "value": ready["cluster_name"],
            "effect": "NoSchedule",
        }
    ]
    # A workload controlled by the original agent must not be adopted into the
    # API's capacity journal or make its capacity polling fail.
    workload = json.loads(json.dumps(ready["workload"][0]))
    workload["metadata"]["uid"] = "agent-owned-uid"
    c.kube.stored["agent-workload"] = workload
    assert (await c.invoke())["requests"][0]["status"] == "SUCCEEDED"
    stopped = await c.invoke("down")
    assert stopped["operation_state"] == "running"  # original Node still exists
    assert not c.cloud.exists
    c.kube.node = None
    c.kube.node_deleted = True  # simulated original agent's UID-bound cleanup
    completed = await c.invoke()
    assert completed["operation_state"] == "succeeded"
    assert (await c.invoke("down"))["operation_state"] == "succeeded"
    assert c.sky_calls.count("/launch") == c.sky_calls.count("/down") == 1
    assert all(item["seconds"] < 25 for item in c.timings)
    print("direct request timing:", json.dumps(c.timings))
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval("SELECT state FROM controller_capacity")
            == "retired"
        )
        assert await connection.fetchval("SELECT status FROM deployments") == "Deleted"


async def test_unknown_launch_reply_is_never_reissued(direct_run):
    c = direct_run
    c.cloud.lose_launch_response = True
    with pytest.raises(OperationRefused, match="SkyPilot"):
        await c.invoke("launch")
    result = await c.invoke("launch")
    assert result["requests"] == [
        {"action": "launch", "request_id": None, "status": "UNKNOWN"}
    ]
    assert c.cloud.launches == 1
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT reservation_state FROM harness_approval_consumption"
            )
            == "confirmed"
        )
        assert not await connection.fetchval(
            "SELECT closed_at IS NOT NULL FROM harness_operation_leases"
        )


async def test_partial_failed_launch_can_stop_without_claiming_launch_success(
    direct_run,
):
    c = direct_run
    await c.invoke("launch")
    c.sky_states[c.sky_handles["/launch"]] = "FAILED"
    failed = await c.invoke()
    assert failed["requests"][0]["status"] == "FAILED"
    assert c.cloud.exists
    stopped = await c.invoke("down")
    assert c.sky_calls.count("/down") == 1
    assert not c.cloud.exists
    assert stopped["operation_state"] != "succeeded"
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT outcome FROM harness_provider_call_intent WHERE operation_kind='launch'"
            )
            is None
        )
        assert (
            await connection.fetchval(
                "SELECT reservation_state FROM harness_approval_consumption"
            )
            == "confirmed"
        )


async def test_changed_original_issue_cannot_launch_or_observe(direct_run):
    from fastapi import HTTPException

    c = direct_run
    with pytest.raises(HTTPException) as refused:
        await c.invoke("launch", run_id="other-issue")
    assert refused.value.status_code == 403
    assert c.cloud.launches == 0


async def test_direct_disable_preserves_paid_worker_pause(direct_run, monkeypatch):
    from app.services.provisioning import ProvisioningUnavailable

    monkeypatch.setattr(settings, "superplane_direct_execution_enabled", False)
    with pytest.raises(ProvisioningUnavailable, match="disabled"):
        await direct_run.invoke("launch")
    assert direct_run.cloud.launches == 0
    assert settings.superplane_operation_dispatch_enabled is False


async def test_original_failed_launch_without_resources_settles_after_down(
    direct_run, monkeypatch
):
    from app.models.operation_approval import OperationSettlementReceipt
    from app.services.provisioning import get_operation_facade
    from harness_jobs.approval import SpendEnvelope

    c = direct_run
    c.composition.ledger = get_operation_facade()._service.ledger
    async with c.sessions() as db:
        await (await db.connection()).run_sync(
            lambda connection: OperationSettlementReceipt.__table__.create(
                connection, checkfirst=True
            )
        )
        await db.commit()
    await c.composition.ledger.reserve(
        job_id="other-job",
        attempt_id="other-attempt",
        org_id=str(c.org_id),
        workspace_id=str(c.workload_id),
        envelope=SpendEnvelope(1, 60, 100),
    )
    await c.invoke("launch")
    c.cloud.exists = c.cloud.ever_created = False
    c.sky_states[c.sky_handles["/launch"]] = "FAILED"
    failed = await c.invoke()
    assert failed["requests"][0]["status"] == "FAILED"
    assert failed["operation_state"] == "running"
    assert failed["cleanup_confirmed"] is False
    assert failed["budget_released"] is False
    cleaned = await c.invoke("down")
    assert cleaned["operation_state"] == "failed"
    assert cleaned["cleanup_confirmed"] is True
    assert cleaned["budget_released"] is True
    assert [r["status"] for r in cleaned["requests"]] == ["FAILED", "SUCCEEDED"]
    assert c.cloud.launches == 1
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_allocation_resource"
            )
            == 0
        )
        assert (
            await connection.fetchval("SELECT state FROM harness_operations")
            == "failed"
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_recovery_settlements"
            )
            == 1
        )
        raw = await connection.fetchval(
            "SELECT observation FROM controller_execution_accounting"
        )
        accounting = json.loads(raw) if isinstance(raw, str) else raw
        assert accounting["zero_resource_failure"] is True
        assert (
            await connection.fetchval(
                "SELECT state FROM operation_budget_reservations WHERE job_id='other-job'"
            )
            == "reserved"
        )
        assert all(
            v["billed_cost"]["status"] == "unknown"
            for v in accounting["cost_evidence"]["categories"].values()
        )
    original_verify = direct.Context.verify
    terminal_checks = []

    async def verify_terminal_read(self, *args, **kwargs):
        result = await original_verify(self, *args, **kwargs)
        if self.terminal:
            with pytest.raises(
                OperationRefused, match="original execution is terminal"
            ):
                await original_verify(self, require_active=True)
            terminal_checks.append(self.record.operation_id)
        return result

    monkeypatch.setattr(direct.Context, "verify", verify_terminal_read)
    terminal = await c.invoke()
    assert terminal_checks
    assert terminal["operation_state"] == "failed" and terminal["budget_released"]
    assert terminal["requests"][0]["status"] == "FAILED"


async def test_failed_launch_with_leaked_volume_is_not_empty_settlement(direct_run):
    c = direct_run
    await c.invoke("launch")
    c.cloud.exists = c.cloud.ever_created = False
    c.cloud.leaked_volume = True
    c.sky_states[c.sky_handles["/launch"]] = "FAILED"
    answer = await c.invoke("down")
    assert answer["operation_state"] == "running"
    assert answer["cleanup_confirmed"] is False and answer["budget_released"] is False
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_recovery_settlements"
            )
            == 0
        )
        assert (
            await connection.fetchval(
                "SELECT outcome FROM harness_provider_call_intent WHERE operation_kind='launch'"
            )
            is None
        )


async def test_runtime_heartbeat_renews_batch_lease_without_provider_work(direct_run):
    c = direct_run
    await c.invoke("launch")
    async with c.connections.connect() as connection:
        before = await connection.fetchrow("SELECT * FROM harness_operation_leases")
    provider_calls = list(c.sky_calls)
    for _ in range(3):
        result = await c.invoke("heartbeat", operation_id=c.direct_result.operation_id)
        assert result["operation_id"] == c.direct_result.operation_id
        assert result["runtime_deadline"] == before["runtime_deadline"].isoformat()
    async with c.connections.connect() as connection:
        after = await connection.fetchrow("SELECT * FROM harness_operation_leases")
    assert after["expires_at"] > before["expires_at"]
    assert after["fence_token"] == before["fence_token"]
    assert after["runtime_deadline"] == before["runtime_deadline"]
    assert c.sky_calls == provider_calls
    assert c.cloud.launches == 1


@pytest.mark.parametrize(
    "condition", ["expired", "deadline", "cancelled", "foreign", "wrong_operation"]
)
async def test_runtime_heartbeat_does_not_revive_or_take_over(direct_run, condition):
    from harness_jobs.leases import LeaseRefused

    c = direct_run
    await c.invoke("launch")
    operation_id = c.direct_result.operation_id
    async with c.connections.connect() as connection:
        if condition == "expired":
            await connection.execute(
                "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second'"
            )
        elif condition == "deadline":
            await connection.execute(
                "UPDATE harness_operation_leases SET runtime_deadline=clock_timestamp()-interval '1 second'"
            )
        elif condition == "cancelled":
            await connection.execute(
                "UPDATE harness_operations SET cancel_requested_at=now()"
            )
        elif condition == "foreign":
            await connection.execute(
                "UPDATE harness_operation_leases SET holder='other-worker',fence_token=fence_token+1"
            )
        else:
            operation_id = str(uuid.uuid4())
        before = dict(
            await connection.fetchrow("SELECT * FROM harness_operation_leases")
        )
    provider_calls = list(c.sky_calls)
    with pytest.raises((OperationRefused, LeaseRefused)):
        await c.invoke("heartbeat", operation_id=operation_id)
    async with c.connections.connect() as connection:
        after = dict(
            await connection.fetchrow("SELECT * FROM harness_operation_leases")
        )
    assert after == before
    assert c.sky_calls == provider_calls


async def test_runtime_heartbeat_cannot_acquire_unstarted_operation(direct_run):
    c = direct_run
    with pytest.raises(OperationRefused, match="cannot start"):
        await c.invoke("heartbeat", operation_id=c.direct_result.operation_id)
    assert c.cloud.launches == 0


def test_heartbeat_body_requires_original_operation_and_preserves_other_actions():
    from app.routers.proxy import DirectCapacityAction
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        DirectCapacityAction(action="heartbeat")
    with pytest.raises(ValidationError):
        DirectCapacityAction(action="launch", operation_id=uuid.uuid4())
    assert (
        DirectCapacityAction(action="heartbeat", operation_id=uuid.uuid4()).action
        == "heartbeat"
    )


async def test_expired_lease_is_a_conflict_not_an_internal_server_error():
    from fastapi import APIRouter, FastAPI
    from harness_jobs.leases import LeaseRefused, LeaseRefusal
    from app.routers.proxy import DeploymentRoute

    app = FastAPI()
    router = APIRouter(route_class=DeploymentRoute)

    @router.post("/execution")
    async def refused():
        raise LeaseRefused(LeaseRefusal.HELD, "execution lease expired")

    app.include_router(router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/execution")
    assert response.status_code == 409
    assert response.json()["detail"] == "execution lease expired"
