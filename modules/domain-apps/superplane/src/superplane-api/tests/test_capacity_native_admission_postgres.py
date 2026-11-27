"""Real HTTP admission, parent approval and native child records; no provider calls."""

import asyncio
import json
import uuid
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy import select
from superplane_auth.policy import DomainTokenPolicy

from app.config import settings
from app.current_identity import CurrentIdentity
from app.database import get_session
from app.domain_guard import enforce_domain_authorization
from app.models.capacity_request import (
    CapacityAllocation,
    CapacityRequest,
    CapacitySlot,
)
from app.models.controller_execution import ControllerExecutionAccounting
from app.models.operation_approval import OperationApproval
from app.routers.capacity_requests import router
from app.services import capacity_requests as service
from app.services.provisioning import ProvisioningUnavailable
from tests.test_lifecycle_api_postgres import lifecycle as lifecycle  # noqa: F401
from tests.test_operation_budget_ledger_postgres import (
    installation_postgres_url as installation_postgres_url,  # noqa: F401
    ledger as ledger,  # noqa: F401
)
from tests.test_registered_admission_postgres import registered as registered  # noqa: F401

pytest_plugins = ("tests.test_controller_deployment_postgres",)


@pytest.fixture
async def capacity_native(registered, monkeypatch):  # noqa: F811
    context = registered
    policy = json.loads(context.policy_path.read_text())
    plan = policy["tenants"][str(context.org_id)]["registered_profiles"][
        "approved-model"
    ]["plan"]
    plan.pop("node_bootstrap")
    plan.pop("network")
    plan["bootstrap_mode"] = "skypilot-native"
    plan["regions"] = plan["regions"][:1]
    plan["accelerators"] = ["A10G:1"]
    context.policy_path.write_text(json.dumps(policy))
    region = plan["regions"][0]["region"]
    body = context.registered_body
    body.execution_mode = "issue-agent"
    body.planning["operation"].update(
        allowed_regions=[region], join_path_by_region={region: "native"}
    )
    body.planning["task"]["resources"] = {
        "cloud": "aws",
        "region": region,
        "use_spot": True,
        "accelerators": {"A10G": 1},
    }
    body.planning["task"]["run"] = "sleep 600"
    monkeypatch.setattr(service, "async_session_factory", context.sessions)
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
    async with context.sessions.kw["bind"].begin() as connection:
        for model in (
            CapacityRequest,
            CapacityAllocation,
            CapacitySlot,
            ControllerExecutionAccounting,
        ):
            await connection.run_sync(model.__table__.create)
    application = FastAPI(dependencies=[Depends(enforce_domain_authorization)])
    application.include_router(router)
    application.state.domain_policy = DomainTokenPolicy(
        allowed_client_ids=["client"], expected_issuer="https://issuer.example.invalid"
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
            assert route == "/issue-admission"
            assert payload["run_credential"] == "run-proof"
            assert payload["workload_token"] == "pod-proof"
            assert payload["workspace_id"] == str(context.workload_id)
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
    parent = {
        "request_id": str(uuid.uuid4()),
        "name": "shared-model",
        "product_run_id": body.product_run_id,
        "profile_ids": [body.profile_id],
        "desired_nodes": 2,
        "model_options": {**plan["model_options"], "replicas": 2},
        "max_cost_micros": 500000,
        "deadline_utc": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
    }
    context.capacity_body = parent
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application),
        base_url="https://fixture.invalid",
        headers={
            "X-Adp-Run-Credential": "run-proof",
            "X-Adp-Workload-Token": "pod-proof",
        },
    ) as client:
        context.capacity_client = client
        yield context


async def approved_parent(context):
    client = context.capacity_client
    base = f"/workspaces/{context.workload_id}/capacity-requests"
    preview = await client.post(base + "/preview", json=context.capacity_body)
    assert preview.status_code == 200, preview.text
    body = {
        **context.capacity_body,
        "approval_id": str(await context.approve(preview.json())),
        "plan_revision": preview.json()["revision"],
    }
    created = await client.post(base, json=body)
    assert created.status_code == 201, created.text
    return base + "/" + body["request_id"], body


async def test_parent_approval_admits_two_real_children_and_exact_retry(
    capacity_native,
):
    context = capacity_native
    client = context.capacity_client
    path, parent = await approved_parent(context)
    body = context.registered_body.model_dump(mode="json", exclude_none=True)
    first = await client.post(path + "/allocations", json=body)
    assert first.status_code == 201, first.text
    partial = await client.get(path + "/workload")
    assert partial.status_code == 200, partial.text
    assert partial.json()["authorization_current"] is True
    assert partial.json()["replicas"] == 1
    retry = await client.post(path + "/allocations", json=body)
    assert retry.status_code == 201, retry.text
    assert retry.json()["operation_id"] == first.json()["operation_id"]
    collision = await client.post(
        path + "/allocations",
        json={**deepcopy(body), "operation_id": str(uuid.uuid4())},
    )
    assert collision.status_code == 409, collision.text
    async with context.connections.connect() as connection:
        assert (
            await connection.fetchval("SELECT count(*) FROM capacity_allocations") == 1
        )
        assert await connection.fetchval("SELECT count(*) FROM harness_operations") == 1
    second_body = {
        **deepcopy(body),
        "operation_id": str(uuid.uuid4()),
        "name": "model-server-two",
    }
    second = await client.post(path + "/allocations", json=second_body)
    assert second.status_code == 201, second.text
    assert second.json()["operation_id"] != first.json()["operation_id"]
    complete = await client.get(path + "/workload")
    assert complete.status_code == 200, complete.text
    assert complete.json()["replicas"] == 2
    assert complete.json()["target"] == partial.json()["target"]
    assert complete.json()["workload_sha256"] == partial.json()["workload_sha256"]
    assert complete.json()["workload"][-1] == partial.json()["workload"][-1]
    assert partial.json()["workload"][0] in complete.json()["workload"]
    overflow = await client.post(
        path + "/allocations",
        json={
            **deepcopy(body),
            "operation_id": str(uuid.uuid4()),
            "name": "model-overflow",
        },
    )
    assert overflow.status_code == 409, overflow.text
    async with context.sessions() as db:
        children = list((await db.scalars(select(CapacityAllocation))).all())
        approvals = list(
            (
                await db.scalars(
                    select(OperationApproval).where(
                        OperationApproval.approval_id == parent["approval_id"]
                    )
                )
            ).all()
        )
        assert len(approvals) == 1
        assert approvals[0].decided_by == "approver"
        assert len(children) == 2
        assert all(
            c.state == "admitted" and c.capacity_request_id == parent["request_id"]
            for c in children
        )
        assert {c.operation_id for c in children} == {
            first.json()["operation_id"],
            second.json()["operation_id"],
        }
    async with context.connections.connect() as connection:
        assert await connection.fetchval("SELECT count(*) FROM harness_operations") == 2
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_approval_consumption"
            )
            == 2
        )
        assert set(
            await connection.fetch(
                "SELECT approval_id FROM harness_approval_consumption"
            )
        ) == {(c.id,) for c in children}
    status = await client.get(path)
    assert status.status_code == 200, status.text
    assert status.json()["reserved_nodes"] == 2
    assert status.json()["remaining_cost_micros"] == 0


async def test_native_lost_response_retains_reservation_and_retry_recovers_same_operation(
    capacity_native, monkeypatch
):
    context = capacity_native
    client = context.capacity_client
    path, parent = await approved_parent(context)
    body = context.registered_body.model_dump(mode="json", exclude_none=True)
    original = service.deployment_operations.create
    calls = []

    async def lose_reply(*args, **kwargs):
        result = await original(*args, **kwargs)
        calls.append(result)
        raise ProvisioningUnavailable("simulated lost native admission reply")

    monkeypatch.setattr(service.deployment_operations, "create", lose_reply)
    lost = await client.post(path + "/allocations", json=body)
    assert lost.status_code == 503, lost.text
    status = await client.get(path)
    assert status.status_code == 200, status.text
    assert status.json()["reserved_nodes"] == 1
    assert status.json()["allocations"][0]["state"] == "reserved"
    monkeypatch.setattr(service.deployment_operations, "create", original)
    retried = await client.post(path + "/allocations", json=body)
    assert retried.status_code == 201, retried.text
    assert retried.json()["operation_id"] == calls[0]["operation_id"]
    changed = await client.post(
        path + "/allocations", json={**body, "model_name": "different/model"}
    )
    assert changed.status_code == 409, changed.text
    async with context.connections.connect() as connection:
        assert await connection.fetchval("SELECT count(*) FROM harness_operations") == 1
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_approval_consumption"
            )
            == 1
        )


async def test_concurrent_receipts_keep_every_uid_and_expiration_preserves_cleanup(
    capacity_native,
):
    context = capacity_native
    client = context.capacity_client
    path, parent = await approved_parent(context)
    body = context.registered_body.model_dump(mode="json", exclude_none=True)
    admitted = await client.post(path + "/allocations", json=body)
    assert admitted.status_code == 201, admitted.text
    workload = await client.get(path + "/workload")
    assert workload.status_code == 200, workload.text
    manifest = workload.json()
    documents = [
        {
            "product_run_id": body["product_run_id"],
            "workload_sha256": manifest["workload_sha256"],
            "objects": [
                {
                    "apiVersion": obj["apiVersion"],
                    "kind": obj["kind"],
                    "namespace": obj["metadata"]["namespace"],
                    "name": obj["metadata"]["name"],
                    "uid": "observed-" + str(i),
                    "manifest_sha256": service.digest(obj),
                }
            ],
        }
        for i, obj in enumerate(manifest["workload"])
    ]
    responses = await asyncio.gather(
        *(
            client.post(path + "/workload-receipt", json=document)
            for document in documents
        ),
        client.get(path + "/workload"),
    )
    assert all(response.status_code == 200 for response in responses), [
        r.text for r in responses
    ]
    status = await client.get(path)
    assert {obj["uid"] for obj in status.json()["receipt"]["objects"]} == {
        "observed-0",
        "observed-1",
    }
    async with context.sessions() as db:
        owner = await db.get(CapacityRequest, parent["request_id"])
        owner.deadline = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    expired = await client.get(path + "/workload")
    assert expired.status_code == 200, expired.text
    assert expired.json()["authorization_current"] is False
    assert expired.json()["workload"] == manifest["workload"]
    assert len(expired.json()["receipt"]["objects"]) == 2
    recovered_receipt = await client.post(path + "/workload-receipt", json=documents[0])
    assert recovered_receipt.status_code == 200, recovered_receipt.text
    denied = await client.post(
        path + "/allocations", json={**body, "operation_id": str(uuid.uuid4())}
    )
    assert denied.status_code == 409, denied.text


async def test_terminal_absence_releases_one_child_preserves_sibling_and_history(
    capacity_native,
):
    context = capacity_native
    client = context.capacity_client
    context.capacity_body["max_cost_micros"] = 750000
    path, parent = await approved_parent(context)
    body = context.registered_body.model_dump(mode="json", exclude_none=True)
    children = []
    for i in range(2):
        response = await client.post(
            path + "/allocations",
            json={**body, "operation_id": str(uuid.uuid4()), "name": f"model-{i}"},
        )
        assert response.status_code == 201, response.text
        children.append(response.json())
    previous = await client.get(path + "/workload")
    assert previous.status_code == 200, previous.text
    manifest = previous.json()
    # Only the native owner may write this evidence in production. This fixture
    # represents an observed failed launch followed by verified absence.
    async with context.connections.connect() as connection:
        await connection.execute(
            "UPDATE harness_operations SET state='failed' WHERE operation_id=$1",
            children[0]["operation_id"],
        )
    unchanged = await client.get(path)
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["reserved_nodes"] == 2
    async with context.sessions() as db:
        child = await db.scalar(
            select(CapacityAllocation).where(
                CapacityAllocation.operation_id == children[0]["operation_id"]
            )
        )
        db.add(
            ControllerExecutionAccounting(
                operation_id=child.operation_id,
                org_id=child.org_id,
                workspace_id=child.workspace_id,
                observation={
                    "operation_id": child.operation_id,
                    "allocation_id": child.allocation_id,
                    "inventory_complete": True,
                    "may_mark_released": True,
                },
            )
        )
        await db.commit()
    partial = await client.get(path + "/workload")
    assert partial.status_code == 200, partial.text
    assert partial.json()["replicas"] == 1
    assert partial.json()["workload"][-1] == manifest["workload"][-1]
    assert all(
        obj in partial.json()["historical_workload"] for obj in manifest["workload"]
    )
    old_object = next(
        obj for obj in manifest["workload"] if obj not in partial.json()["workload"]
    )
    receipt = {
        "product_run_id": body["product_run_id"],
        "workload_sha256": manifest["workload_sha256"],
        "objects": [
            {
                "apiVersion": old_object["apiVersion"],
                "kind": old_object["kind"],
                "namespace": old_object["metadata"]["namespace"],
                "name": old_object["metadata"]["name"],
                "uid": "historical-uid",
                "manifest_sha256": service.digest(old_object),
            }
        ],
    }
    recorded = await client.post(path + "/workload-receipt", json=receipt)
    assert recorded.status_code == 200, recorded.text
    replacement = await client.post(
        path + "/allocations",
        json={**body, "operation_id": str(uuid.uuid4()), "name": "model-replacement"},
    )
    assert replacement.status_code == 201, replacement.text
    final = await client.get(path + "/workload")
    assert final.status_code == 200, final.text
    assert final.json()["replicas"] == 2
    assert final.json()["target"] == manifest["target"]
    assert final.json()["receipt"]["objects"][0]["uid"] == "historical-uid"
    assert old_object in final.json()["historical_workload"]
    status = await client.get(path)
    assert status.json()["reserved_nodes"] == 2
    assert status.json()["committed_cost_micros"] == 750000
    assert len(status.json()["allocations"]) == 3


async def test_aws_hybrid_serving_selects_free_slots_and_requested_gpu_shape(
    capacity_native,
):
    """Exercise the actual API owner, registered preview and native admission together."""
    from app.models.deployment import Deployment
    from tests.test_controller_deployment_plan import regional_profile_fixture
    from tests.test_nebius_deployment_plan import hybrid_fixture

    context = capacity_native
    policy = json.loads(context.policy_path.read_text())
    plan = policy["tenants"][str(context.org_id)]["registered_profiles"][
        "approved-model"
    ]["plan"]
    remote = regional_profile_fixture(uuid.uuid4())["regions"][1]
    plan.update(
        bootstrap_mode="skypilot-hybrid",
        serving_runtime="vllm",
        regions=[remote],
        node_count=4,
        physical_gpus=4,
        max_gpus_per_node=4,
        accelerators=["A10G:1", "A10G:4"],
        hybrid=hybrid_fixture(4),
    )
    context.policy_path.write_text(json.dumps(policy))
    body = context.registered_body
    body.gpu_per_replica = body.tensor_parallel_size = 4
    body.planning["operation"].update(
        allowed_regions=[remote["region"]],
        join_path_by_region={remote["region"]: "hybrid"},
    )
    body.planning["task"]["resources"].update(
        region=remote["region"], accelerators={"A10G": 4}
    )
    path, _ = await approved_parent(context)
    document = body.model_dump(mode="json", exclude_none=True)
    results = []
    for index in range(2):
        response = await context.capacity_client.post(
            path + "/allocations",
            json={
                **document,
                "operation_id": str(uuid.uuid4()),
                "name": f"hybrid-serving-{index}",
            },
        )
        assert response.status_code == 201, response.text
        results.append(response.json())
    async with context.sessions() as db:
        rows = (
            await db.scalars(
                select(CapacityAllocation).where(
                    CapacityAllocation.capacity_request_id == path.rsplit("/", 1)[-1]
                )
            )
        ).all()
        assert len(rows) == 2
        chosen = []
        for allocation in rows:
            native = await db.get(Deployment, uuid.UUID(allocation.deployment_id))
            target = json.loads(native.operation_target_json)
            selected = target["controller_plan"]
            assert selected["node_count"] == 1
            assert selected["accelerators"] == ["A10G:4"]
            assert selected["workload"]["gpu_count"] == 4
            assert (
                selected["workload"]["args"][
                    selected["workload"]["args"].index("--tensor-parallel-size") + 1
                ]
                == "4"
            )
            from harness_jobs.identity import decode_payload
            from superplane_executor.deployment_plan import validate_request

            original = decode_payload(native.controller_request_payload)
            native_plan = validate_request(
                original,
                target,
                org_id=str(context.org_id),
                workspace_id=str(context.workload_id),
            )
            layout = json.loads(original.parameters["registered_hybrid"])
            assert native_plan.hybrid == layout
            assert len(layout["nodes"]) == 1
            stored_body = json.loads(allocation.body_json)
            assert (
                stored_body["planning"]["operation"]["hybrid_node_slots"]
                == layout["nodes"]
            )
            chosen.extend(layout["nodes"])
        assert {service.digest(slot) for slot in chosen} == {
            service.digest(slot) for slot in plan["hybrid"]["nodes"][:2]
        }
        claims = list((await db.scalars(select(CapacitySlot))).all())
        assert len(claims) == 2
    composed = await context.capacity_client.get(path + "/workload")
    assert composed.status_code == 200, composed.text
    assert composed.json()["replicas"] == 2
