"""Parent budget, slot ownership and durable receipt invariants."""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.exc import IntegrityError

from app.models.capacity_request import (
    CapacityRequest,
    CapacityAllocation,
    CapacitySlot,
)
from app.schemas.capacity_request import CapacityPreviewRequest, CapacityWorkloadReceipt
from app.services import capacity_requests as service
from app.services.provisioning import ProvisioningRefused


def parent():
    return CapacityRequest(
        id=str(uuid.uuid4()),
        org_id=str(uuid.uuid4()),
        workspace_id=str(uuid.uuid4()),
        requester="human-subject",
        product_run_id="original-run",
        approval_id=str(uuid.uuid4()),
        request_payload="{}",
        plan_digest="a" * 64,
        strategy_json="{}",
        deadline=datetime.now(UTC) + timedelta(hours=1),
        desired_nodes=4,
        max_cost_micros=1000,
        revoked=False,
    )


def child(owner, *, nodes=1, cost=300, state="reserved"):
    identifier = str(uuid.uuid4())
    return CapacityAllocation(
        id=identifier,
        capacity_request_id=owner.id,
        org_id=owner.org_id,
        workspace_id=owner.workspace_id,
        requester=owner.requester,
        request_id=str(uuid.uuid4()),
        request_digest=identifier.replace("-", "") * 2,
        request_payload="{}",
        body_json="{}",
        input_digest="a" * 64,
        profile_id="native",
        deployment_id=str(uuid.uuid4()),
        allocation_id=str(uuid.uuid4()),
        cluster_name="sp-" + uuid.uuid4().hex,
        nodes=nodes,
        cost_micros=cost,
        resource_units=nodes,
        runtime_seconds=3600,
        expires_at=owner.deadline,
        state=state,
    )


def test_cleaned_capacity_never_refunds_cumulative_budget():
    owner = parent()
    allocations = [child(owner, state="cleaned", cost=700)]
    assert service.aggregate(owner, allocations)["remaining_nodes"] == 4
    assert service.aggregate(owner, allocations)["remaining_cost_micros"] == 300
    with pytest.raises(ProvisioningRefused):
        service.assert_capacity(owner, allocations, 1, 301)


def test_child_sizing_can_change_but_model_precision_and_context_cannot():
    baseline = {
        "model_name": "Gemma",
        "precision": "bf16",
        "serving_framework": "vllm",
        "replicas": 4,
        "gpu_per_replica": 1,
        "tensor_parallel_size": 1,
        "max_model_len": 4096,
    }
    sized = {**baseline, "replicas": 1, "gpu_per_replica": 2, "tensor_parallel_size": 2}
    assert service.semantic_model(baseline) == service.semantic_model(sized)
    for field, value in (
        ("model_name", "other"),
        ("precision", "fp16"),
        ("max_model_len", 8192),
        ("serving_framework", "sglang"),
    ):
        assert service.semantic_model(baseline) != service.semantic_model(
            {**sized, field: value}
        )


def test_parent_has_no_invented_node_or_profile_cardinality_cap():
    body = CapacityPreviewRequest(
        request_id=uuid.uuid4(),
        name="serving",
        product_run_id="run",
        profile_ids=[f"profile-{i}" for i in range(100)],
        desired_nodes=100,
        model_options={"model_name": "Gemma", "replicas": 100},
        max_cost_micros=100000,
        deadline_utc=datetime.now(UTC) + timedelta(hours=1),
    )
    assert body.desired_nodes == 100


@pytest.mark.asyncio
@pytest.mark.parametrize("replicas", [1, 4, 8])
@pytest.mark.parametrize(
    "retention,late", [("cleanup", False), ("retain", False), ("cleanup", True)]
)
async def test_packed_child_reaches_native_capacity_review_but_retains_cleanup(
    monkeypatch, replicas, retention, late
):
    from unittest.mock import AsyncMock
    from app.schemas.proxy import CreateDeploymentRequest

    owner = parent()
    body = CreateDeploymentRequest(
        name="packed-serving",
        model_name="org/model",
        replicas=replicas,
        profile_id="native",
        execution_mode="issue-agent",
        product_run_id=owner.product_run_id,
        planning={
            "task": {"num_nodes": 1},
            "operation": {
                "retention": retention,
                "deadline_utc": (
                    owner.deadline + timedelta(minutes=1 if late else -1)
                ).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        },
    )
    monkeypatch.setattr(service, "registered_destination", AsyncMock())
    monkeypatch.setattr(service, "parent_for", AsyncMock(return_value=owner))
    monkeypatch.setattr(
        service,
        "validate_parent",
        AsyncMock(
            return_value=(
                {"model_options": {"model_name": body.model_name}},
                {"native": {"plan": {}}},
                None,
            )
        ),
    )

    # Stop at the real native preview boundary: it remains responsible for GPU
    # fit, profile validation and approval; the parent must not impose 1:1 nodes.
    class ReachedNativeReview(Exception):
        pass

    review = AsyncMock(side_effect=ReachedNativeReview)
    monkeypatch.setattr(service.deployment_operations, "preview_create", review)
    db = SimpleNamespace(scalar=AsyncMock(return_value=None))
    valid = retention == "cleanup" and not late
    with pytest.raises(ReachedNativeReview if valid else ProvisioningRefused):
        await service.allocate(
            None, db, owner.org_id, owner.workspace_id, owner.id, body
        )
    if valid:
        assert review.await_args.args[-1].replicas == replicas
        assert review.await_args.args[-1].planning["task"]["num_nodes"] == 1
    else:
        review.assert_not_awaited()


def test_slots_exclude_either_address_and_preserve_exact_installed_subset():
    slots = [
        {"gateway_vpc_ip": f"10.0.0.{i}", "node_tunnel_ip": f"10.1.0.{i}"}
        for i in range(1, 5)
    ]
    plan = {"hybrid": {"gateway": {"instance_id": "gateway"}, "nodes": slots}}
    occupied = [("gateway", "10.0.0.1", "other"), ("gateway", "other", "10.1.0.2")]
    assert service.available_slots(plan, occupied, 2) == slots[2:]
    with pytest.raises(ProvisioningRefused):
        service.available_slots(plan, occupied, 3)


def manifest_fixture():
    obj = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"namespace": "workspace", "name": "child"},
    }
    manifest = {
        "workload_sha256": "b" * 64,
        "workload": [obj],
        "historical_workload": [obj],
    }
    receipt = {
        "product_run_id": "run",
        "workload_sha256": "b" * 64,
        "objects": [
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "namespace": "workspace",
                "name": "child",
                "uid": None,
                "manifest_sha256": service.digest(obj),
            }
        ],
    }
    return manifest, receipt


def test_receipt_pending_intent_then_confirmed_uid_is_monotonic():
    manifest, document = manifest_fixture()
    pending = service.merge_receipt(manifest, {}, CapacityWorkloadReceipt(**document))
    document["objects"][0]["uid"] = "observed-uid"
    confirmed = service.merge_receipt(
        manifest, pending, CapacityWorkloadReceipt(**document)
    )
    assert confirmed["objects"][0]["uid"] == "observed-uid"
    assert (
        service.merge_receipt(manifest, confirmed, CapacityWorkloadReceipt(**document))
        == confirmed
    )
    for uid in (None, "replacement"):
        document["objects"][0]["uid"] = uid
        with pytest.raises(ProvisioningRefused):
            service.merge_receipt(
                manifest, confirmed, CapacityWorkloadReceipt(**document)
            )


def test_historical_manifest_survives_child_cleanup_and_forged_receipt_denied():
    manifest, document = manifest_fixture()
    manifest["workload"] = []
    assert service.merge_receipt(manifest, {}, CapacityWorkloadReceipt(**document))[
        "objects"
    ]
    document["objects"][0]["manifest_sha256"] = "c" * 64
    with pytest.raises(ProvisioningRefused):
        service.merge_receipt(manifest, {}, CapacityWorkloadReceipt(**document))


@pytest.fixture
async def capacity_db():
    url = os.environ.get("SUPERPLANE_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("isolated PostgreSQL URL required")
    schema = "capacity_test_" + uuid.uuid4().hex
    admin = create_async_engine(url)
    async with admin.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema}}
    )
    async with engine.begin() as connection:
        for model in (CapacityRequest, CapacityAllocation, CapacitySlot):
            await connection.run_sync(model.__table__.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    yield sessions
    await engine.dispose()
    async with admin.begin() as connection:
        await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await admin.dispose()


@pytest.mark.asyncio
async def test_postgres_competing_reservations_serialize_aggregate_budget(capacity_db):
    owner = parent()
    async with capacity_db() as db:
        db.add(owner)
        await db.commit()

    async def reserve():
        async with capacity_db() as db:
            locked = await db.scalar(
                select(CapacityRequest)
                .where(CapacityRequest.id == owner.id)
                .with_for_update()
            )
            existing = await service.children_for(db, locked)
            try:
                service.assert_capacity(locked, existing, 3, 600)
            except ProvisioningRefused:
                return "refused"
            db.add(child(locked, nodes=3, cost=600))
            await asyncio.sleep(0.03)
            await db.commit()
            return "reserved"

    assert sorted(await asyncio.gather(reserve(), reserve())) == ["refused", "reserved"]


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", ["gateway_vpc_ip", "node_tunnel_ip"])
async def test_postgres_slot_addresses_are_independently_unique(capacity_db, duplicate):
    owner = parent()
    first = child(owner)
    second = child(owner)
    async with capacity_db() as db:
        db.add(owner)
        await db.flush()
        db.add_all([first, second])
        await db.flush()
        db.add(
            CapacitySlot(
                key="a" * 64,
                allocation_id=first.id,
                cluster_arn="arn",
                gateway_instance_id="gateway",
                gateway_vpc_ip="10.0.0.1",
                node_tunnel_ip="10.1.0.1",
            )
        )
        await db.commit()
    fields = {"gateway_vpc_ip": "10.0.0.2", "node_tunnel_ip": "10.1.0.2"}
    fields[duplicate] = "10.0.0.1" if duplicate == "gateway_vpc_ip" else "10.1.0.1"
    async with capacity_db() as db:
        db.add(
            CapacitySlot(
                key="b" * 64,
                allocation_id=second.id,
                cluster_arn="other-cluster",
                gateway_instance_id="gateway",
                **fields,
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal,complete,expected",
    [
        ("running", True, "admitted"),
        ("succeeded", False, "admitted"),
        ("succeeded", True, "cleaned"),
        ("failed", True, "cleaned"),
    ],
)
async def test_cleanup_requires_separate_operation_store_terminal_and_domain_proof(
    monkeypatch, terminal, complete, expected
):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    owner = parent()
    allocation = child(owner, state="admitted")
    allocation.operation_id = str(uuid.uuid4())
    monkeypatch.setattr(service, "children_for", AsyncMock(return_value=[allocation]))
    calls = []

    class OperationConnection:
        async def fetchval(self, sql, *args):
            assert "harness_operations" in sql
            assert "controller_execution_accounting" not in sql
            calls.append((sql, args))
            return terminal

    @asynccontextmanager
    async def operation_connect():
        yield OperationConnection()

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                trust_composition=SimpleNamespace(operation_connect=operation_connect)
            )
        )
    )
    observation = {
        "operation_id": allocation.operation_id,
        "allocation_id": allocation.allocation_id,
        "inventory_complete": complete,
        "may_mark_released": True,
    }
    db = SimpleNamespace(
        scalar=AsyncMock(return_value=SimpleNamespace(observation=observation)),
        execute=AsyncMock(),
        flush=AsyncMock(),
    )
    await service.refresh_cleanup(request, db, owner)
    assert calls and allocation.state == expected
    assert db.execute.await_count == (1 if expected == "cleaned" else 0)
    assert allocation.cost_micros == 300
    if terminal == "running":
        db.scalar.assert_not_awaited()
    else:
        query = str(db.scalar.call_args.args[0])
        assert (
            "controller_execution_accounting" in query
            and "harness_operations" not in query
        )


def test_allocation_requires_explicit_replay_identity_and_forbids_caller_approval():
    from pydantic import ValidationError
    from app.schemas.capacity_request import CapacityAllocationRequest

    fields = {
        "name": "model-test",
        "model_name": "model",
        "execution_mode": "issue-agent",
    }
    with pytest.raises(ValidationError):
        CapacityAllocationRequest(**fields)
    for extra in ({"approval_id": str(uuid.uuid4())}, {"plan_revision": "a" * 64}):
        with pytest.raises(ValidationError):
            CapacityAllocationRequest(**fields, operation_id=uuid.uuid4(), **extra)


@pytest.mark.asyncio
async def test_migration_downgrade_preserves_nonempty_capacity_authority(capacity_db):
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.exc import DBAPIError

    path = Path(__file__).parents[1] / "alembic/versions/065_capacity_requests.py"
    specification = importlib.util.spec_from_file_location(
        "capacity_migration_under_test", path
    )
    migration = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(migration)
    owner = parent()
    async with capacity_db() as db:
        db.add(owner)
        await db.commit()
    engine = capacity_db.kw["bind"]

    def downgrade(connection):
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()

    with pytest.raises(DBAPIError, match="capacity authority and workload ownership"):
        async with engine.begin() as connection:
            await connection.run_sync(downgrade)
    async with capacity_db() as db:
        assert (await db.get(CapacityRequest, owner.id)).request_payload == "{}"
        await db.delete(await db.get(CapacityRequest, owner.id))
        await db.commit()
    async with engine.begin() as connection:
        await connection.run_sync(downgrade)
        assert (
            await connection.scalar(text("SELECT to_regclass('capacity_requests')"))
            is None
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", [False, True])
async def test_legacy_hybrid_slot_uses_sealed_request_until_native_cleanup(
    monkeypatch, cleanup
):
    from harness_jobs.identity import OperationRequest, encode_payload, payload_digest
    from unittest.mock import AsyncMock

    layout = {
        "gateway": {"instance_id": "gateway"},
        "nodes": [{"gateway_vpc_ip": "10.0.0.1", "node_tunnel_ip": "10.1.0.1"}],
    }
    original = OperationRequest(
        "provision",
        "request",
        {"registered_hybrid": service.compact(layout), "allocation_id": "allocation"},
    )
    deployment = SimpleNamespace(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        controller_request_payload=encode_payload(original),
        operation_target_json="{}",
    )
    registration = SimpleNamespace(
        plan_digest=payload_digest(original),
        allocation_id="allocation",
        operation_id="native-operation",
    )
    db = SimpleNamespace(
        scalars=AsyncMock(
            side_effect=[
                SimpleNamespace(all=lambda: []),
                SimpleNamespace(all=lambda: []),
                SimpleNamespace(all=lambda: [deployment]),
            ]
        ),
        scalar=AsyncMock(return_value=registration),
    )
    proof = AsyncMock(return_value=cleanup)
    monkeypatch.setattr(service, "cleanup_proven", proof)
    request = object()
    occupied = await service.occupied_slots(request, db)
    assert occupied == ([] if cleanup else [("gateway", "10.0.0.1", "10.1.0.1")])
    proof.assert_awaited_once_with(
        request,
        db,
        str(deployment.org_id),
        str(deployment.workspace_id),
        "native-operation",
        "allocation",
    )
