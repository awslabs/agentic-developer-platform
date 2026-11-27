"""One approved serving request, bounded native children, and durable observations.

The parent is authority, never a paid operation. Each child uses the existing
native admission/execution/cleanup owner. Reservations survive uncertain replies;
cleanup releases node slots but never refunds the cumulative parent spend cap.
"""

import hashlib
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from harness_jobs.identity import (
    OperationRequest,
    decode_payload,
    encode_payload,
    payload_digest,
)
from sqlalchemy import delete, select

from app.adapters.operation_authority_source import GrantBackedAuthority
from app.config import settings
from app.database import async_session_factory
from app.models.capacity_request import (
    CapacityAllocation,
    CapacityRequest,
    CapacitySlot,
)
from app.models.deployment import Deployment
from app.schemas.capacity_request import CapacityPreviewRequest
from app.schemas.proxy import CreateDeploymentRequest
from app.services import deployment_operations
from app.services.controller_deployments import require_current_approval
from app.services.provisioning import ProvisioningRefused
from app.services.registered_dispatch import registered_destination
from app.services.registered_profiles import REGISTRATION_FIELDS, installed_profile


def compact(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(compact(value).encode()).hexdigest()


def semantic_model(value):
    return {
        key: item
        for key, item in value.items()
        if key not in {"replicas", "gpu_per_replica", "tensor_parallel_size"}
    }


async def principal_for(request, org_id, workspace_id, product_run_id=None):
    principal = await GrantBackedAuthority(async_session_factory).resolve(
        org_id=str(org_id),
        workspace_id=str(workspace_id),
        permission="workspace:provision",
    )
    admitted = getattr(request.state, "issue_admission", None)
    if (
        principal is None
        or not isinstance(admitted, dict)
        or admitted.get("subject") != principal.subject
        or (
            product_run_id is not None
            and admitted.get("product_run_id") != product_run_id
        )
    ):
        raise ProvisioningRefused(
            "capacity strategies require their original authenticated issue run"
        )
    return principal


async def strategy_for(db, org_id, workspace_id, body, *, lock=False):
    row, receipt = await registered_destination(
        db, org_id, workspace_id, for_update=lock
    )
    binding = {key: receipt[key] for key in REGISTRATION_FIELDS}
    profiles = {}
    for profile_id in sorted(body.profile_ids):
        try:
            profile = installed_profile(
                settings.superplane_controller_profiles_file,
                str(org_id),
                row[3].adp_org_id,
                profile_id,
                binding,
            )
            plan = profile["plan"]
            if (
                plan["provider"] not in {"aws", "nebius"}
                or plan.get("bootstrap_mode")
                not in {"skypilot-native", "skypilot-hybrid"}
                or plan["workload"]["kind"] != "serving"
            ):
                raise ValueError("unsupported native serving choice")
            profiles[profile_id] = profile
        except (KeyError, TypeError, ValueError, OSError):
            raise ProvisioningRefused(
                "capacity choice is not an installed native serving profile"
            ) from None
    strategy = body.model_dump(mode="json", exclude={"approval_id", "plan_revision"})
    strategy.update(
        profile_ids=sorted(body.profile_ids),
        profiles={key: digest(value) for key, value in profiles.items()},
        binding_sha256=digest(binding),
    )
    request = OperationRequest(
        "provision",
        str(body.request_id),
        {
            "capacity_strategy_sha256": digest(strategy),
            "capacity_outcome": compact(
                {
                    key: strategy[key]
                    for key in (
                        "name",
                        "desired_nodes",
                        "model_options",
                        "deadline_utc",
                    )
                }
            ),
            "product_run_id": body.product_run_id,
            "max_resource_units": str(
                body.desired_nodes
                * max(p["plan"]["physical_gpus"] for p in profiles.values())
            ),
            "max_runtime_seconds": str(
                max(p["plan"]["max_runtime_seconds"] for p in profiles.values())
            ),
            "max_cost_micros": str(body.max_cost_micros),
        },
    )
    return strategy, request, profiles, binding


async def preview(request, db, org_id, workspace_id, body):
    await principal_for(request, org_id, workspace_id, body.product_run_id)
    if body.deadline_utc <= datetime.now(UTC):
        raise ProvisioningRefused("capacity deadline must be in the future")
    strategy, operation, _, _ = await strategy_for(db, org_id, workspace_id, body)
    return {
        "capacity_request_id": str(body.request_id),
        "revision": payload_digest(operation),
        "strategy": strategy,
        "approval_request": {
            "workspace_id": str(workspace_id),
            "action": operation.action,
            "idempotency_key": operation.idempotency_key,
            "parameters": operation.parameters,
        },
    }


async def create(request, db, org_id, workspace_id, body):
    principal = await principal_for(request, org_id, workspace_id, body.product_run_id)
    strategy, operation, _, _ = await strategy_for(
        db, org_id, workspace_id, body, lock=True
    )
    if body.plan_revision != payload_digest(
        operation
    ) or body.deadline_utc <= datetime.now(UTC):
        raise ProvisioningRefused("capacity strategy changed or expired since review")
    await require_current_approval(
        org_id=org_id,
        workspace_id=workspace_id,
        request=operation,
        approval_id=body.approval_id,
    )
    parent = await db.get(CapacityRequest, str(body.request_id))
    if parent is not None:
        if (
            parent.org_id,
            parent.workspace_id,
            parent.requester,
            parent.plan_digest,
            parent.approval_id,
        ) != (
            str(org_id),
            str(workspace_id),
            principal.subject,
            body.plan_revision,
            str(body.approval_id),
        ):
            raise ProvisioningRefused(
                "capacity request identity already belongs to another intent"
            )
    else:
        parent = CapacityRequest(
            id=str(body.request_id),
            org_id=str(org_id),
            workspace_id=str(workspace_id),
            requester=principal.subject,
            product_run_id=body.product_run_id,
            approval_id=str(body.approval_id),
            request_payload=encode_payload(operation),
            plan_digest=body.plan_revision,
            strategy_json=compact(strategy),
            deadline=body.deadline_utc,
            desired_nodes=body.desired_nodes,
            max_cost_micros=body.max_cost_micros,
            revoked=False,
        )
        db.add(parent)
    await db.commit()
    return await status(request, db, org_id, workspace_id, parent.id)


async def parent_for(
    request, db, org_id, workspace_id, capacity_request_id, *, lock=False, current=True
):
    principal = await principal_for(request, org_id, workspace_id)
    query = (
        select(CapacityRequest)
        .where(
            CapacityRequest.id == str(capacity_request_id),
            CapacityRequest.org_id == str(org_id),
            CapacityRequest.workspace_id == str(workspace_id),
            CapacityRequest.requester == principal.subject,
        )
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update()
    parent = await db.scalar(query)
    if parent is None or parent.product_run_id != request.state.issue_admission.get(
        "product_run_id"
    ):
        raise ProvisioningRefused("capacity request does not belong to this issue run")
    if current:
        await validate_parent(db, parent)
        await require_current_approval(
            org_id=org_id,
            workspace_id=workspace_id,
            request=decode_payload(parent.request_payload),
            approval_id=parent.approval_id,
        )
    return parent


async def validate_parent(db, parent):
    if parent.revoked or parent.deadline <= datetime.now(UTC):
        raise ProvisioningRefused("capacity authorization is revoked or expired")
    strategy = json.loads(parent.strategy_json)
    body = CapacityPreviewRequest.model_validate(
        {
            key: value
            for key, value in strategy.items()
            if key not in {"profiles", "binding_sha256"}
        }
    )
    current, request, profiles, binding = await strategy_for(
        db, uuid.UUID(parent.org_id), uuid.UUID(parent.workspace_id), body
    )
    if (
        current != strategy
        or encode_payload(request) != parent.request_payload
        or payload_digest(request) != parent.plan_digest
    ):
        raise ProvisioningRefused("capacity target or installed choices changed")
    return strategy, profiles, binding


async def children_for(db, parent):
    return list(
        (
            await db.scalars(
                select(CapacityAllocation)
                .where(CapacityAllocation.capacity_request_id == parent.id)
                .order_by(CapacityAllocation.id)
            )
        ).all()
    )


def aggregate(parent, children):
    committed = sum(child.cost_micros for child in children)
    reserved = sum(child.nodes for child in children if child.state != "cleaned")
    return {
        "desired_nodes": parent.desired_nodes,
        "reserved_nodes": reserved,
        "remaining_nodes": max(0, parent.desired_nodes - reserved),
        "committed_cost_micros": committed,
        "remaining_cost_micros": max(0, parent.max_cost_micros - committed),
    }


def assert_capacity(parent, children, nodes, cost):
    remaining = aggregate(parent, children)
    if (
        nodes <= 0
        or cost <= 0
        or nodes > remaining["remaining_nodes"]
        or cost > remaining["remaining_cost_micros"]
    ):
        raise ProvisioningRefused(
            "allocation exceeds remaining capacity or cumulative spend authorization"
        )


def slot_identity(plan, slot):
    return (
        plan["hybrid"]["gateway"]["instance_id"],
        slot["gateway_vpc_ip"],
        slot["node_tunnel_ip"],
    )


def hybrid_layout(operation):
    encoded = operation.parameters.get("registered_hybrid")
    if encoded is not None:
        return json.loads(encoded)
    return json.loads(operation.parameters.get("controller_plan", "{}")).get("hybrid")


async def occupied_slots(request, db, *, exclude_child=None):
    claims = list((await db.scalars(select(CapacitySlot))).all())
    occupied = [
        (claim.gateway_instance_id, claim.gateway_vpc_ip, claim.node_tunnel_ip)
        for claim in claims
        if claim.allocation_id != exclude_child
    ]
    cleaned_ids = set(
        (
            await db.scalars(
                select(CapacityAllocation.deployment_id).where(
                    CapacityAllocation.state == "cleaned"
                )
            )
        ).all()
    )
    # Existing exact-plan deployments predate the slot table. Conservatively hold
    # their slots until the native cleanup owner has persisted terminal absence.
    legacy = (
        await db.scalars(
            select(Deployment).where(
                Deployment.status.notin_(["Deleted", "CancelledBeforeDispatch"])
            )
        )
    ).all()
    own = await db.get(CapacityAllocation, exclude_child) if exclude_child else None
    for deployment in legacy:
        if str(deployment.id) in cleaned_ids or (
            own is not None and str(deployment.id) == own.deployment_id
        ):
            continue
        try:
            original = decode_payload(deployment.controller_request_payload)
            layout = hybrid_layout(original)
            if layout is not None:
                from app.models.controller_deployment import (
                    ControllerDeploymentOperation,
                )

                registration = await db.scalar(
                    select(ControllerDeploymentOperation).where(
                        ControllerDeploymentOperation.deployment_id
                        == str(deployment.id),
                        ControllerDeploymentOperation.org_id == str(deployment.org_id),
                        ControllerDeploymentOperation.workspace_id
                        == str(deployment.workspace_id),
                        ControllerDeploymentOperation.action == "provision",
                    )
                )
                if (
                    registration is not None
                    and registration.plan_digest == payload_digest(original)
                    and registration.allocation_id
                    == original.parameters.get("allocation_id")
                    and await cleanup_proven(
                        request,
                        db,
                        str(deployment.org_id),
                        str(deployment.workspace_id),
                        registration.operation_id,
                        registration.allocation_id,
                    )
                ):
                    continue
                occupied.extend(
                    slot_identity({"hybrid": layout}, slot) for slot in layout["nodes"]
                )
        except (KeyError, TypeError, ValueError):
            continue
    return occupied


def available_slots(plan, occupied, nodes):
    chosen = []
    for slot in plan["hybrid"]["nodes"]:
        gateway, vpc, tunnel = slot_identity(plan, slot)
        if not any(g == gateway and (v == vpc or t == tunnel) for g, v, t in occupied):
            chosen.append(slot)
    if len(chosen) < nodes:
        raise ProvisioningRefused("installed hybrid node slots are already reserved")
    return chosen[:nodes]


async def require_unclaimed_slots(request, db, review, approval_id):
    """Called under the registered cluster lock for legacy and delegated create."""
    layout = hybrid_layout(review.request)
    if layout is None:
        return
    occupied = await occupied_slots(request, db, exclude_child=str(approval_id))
    available_slots({"hybrid": layout}, occupied, len(layout["nodes"]))


def render_review(review, org_id, workspace_id):
    """Render an immutable reviewed plan; this projection carries no execution credential."""
    from superplane_executor.deployment_plan import validate_request
    from superplane_executor.workspace import Workspace as WorkloadRenderer

    plan = validate_request(
        review.request,
        review.deployment_target,
        org_id=str(org_id),
        workspace_id=str(workspace_id),
    )
    projection = SimpleNamespace(
        request=review.request,
        plan_digest=payload_digest(review.request),
        grant=SimpleNamespace(lease=SimpleNamespace(workspace_id=str(workspace_id))),
    )
    return list(
        WorkloadRenderer.objects(None, projection, review.deployment_target, plan)
    )


async def allocate(request, db, org_id, workspace_id, capacity_request_id, body):
    # Same destination lock as exact deployment create, then parent lock. This
    # serializes competing groups and legacy deployment claims without a queue.
    await registered_destination(db, org_id, workspace_id, for_update=True)
    parent = await parent_for(
        request, db, org_id, workspace_id, capacity_request_id, lock=True
    )
    strategy, profiles, _ = await validate_parent(db, parent)
    input_document = body.model_dump(
        mode="json", exclude={"approval_id", "plan_revision"}
    )
    input_digest = digest(input_document)
    if (
        body.product_run_id != parent.product_run_id
        or body.execution_mode != "issue-agent"
        or body.planning is None
        or body.profile_id not in profiles
        or semantic_model(
            {key: getattr(body, key) for key in strategy["model_options"]}
        )
        != semantic_model(strategy["model_options"])
    ):
        raise ProvisioningRefused(
            "allocation differs from authorized native serving strategy"
        )
    child = await db.scalar(
        select(CapacityAllocation).where(
            CapacityAllocation.org_id == str(org_id),
            CapacityAllocation.workspace_id == str(workspace_id),
            CapacityAllocation.request_id == str(body.operation_id),
        )
    )
    if child is not None:
        if (
            child.capacity_request_id != parent.id
            or child.input_digest != input_digest
            or child.state == "cleaned"
        ):
            raise ProvisioningRefused(
                "allocation retry differs from original reservation"
            )
        native_body = CreateDeploymentRequest.model_validate(
            json.loads(child.body_json)
        )
        await db.commit()
    else:
        document = json.loads(compact(input_document))
        try:
            operation = document["planning"]["operation"]
            nodes = document["planning"]["task"]["num_nodes"]
            deadline = datetime.strptime(
                operation["deadline_utc"], "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=UTC)
        except (KeyError, ValueError, TypeError):
            raise ProvisioningRefused("allocation deadline is invalid") from None
        if (
            deadline > parent.deadline
            or operation.get("retention") != "cleanup"
            or nodes != body.replicas
        ):
            raise ProvisioningRefused(
                "allocation must use one replica per node and the parent cleanup deadline"
            )
        if "hybrid_node_slots" in operation:
            raise ProvisioningRefused("hybrid slots are selected by the capacity owner")
        plan = profiles[body.profile_id]["plan"]
        if "hybrid" in plan:
            selected_slots = available_slots(
                plan, await occupied_slots(request, db), nodes
            )
            if "serving_runtime" in plan:
                operation["hybrid_node_slots"] = selected_slots
            elif (
                nodes != plan["node_count"] or selected_slots != plan["hybrid"]["nodes"]
            ):
                raise ProvisioningRefused(
                    "exact hybrid profile requires its installed node roster"
                )
        native_body = CreateDeploymentRequest.model_validate(document)
        review = await deployment_operations.preview_create(
            db, org_id, workspace_id, native_body
        )
        from superplane_executor.grouped_serving import workload_fingerprint

        fingerprint = workload_fingerprint(
            review.deployment_target, render_review(review, org_id, workspace_id)
        )
        pinned = json.loads(parent.workload_manifest_json or "{}")
        if pinned and pinned["workload_sha256"] != fingerprint:
            raise ProvisioningRefused(
                "allocation serving runtime or authentication differs from the capacity group"
            )
        if not pinned:
            parent.workload_manifest_json = compact(
                {
                    "workload_sha256": fingerprint,
                    "workload": [],
                    "historical_workload": [],
                }
            )
        parameters = review.request.parameters
        cost = int(parameters["max_cost_micros"])
        siblings = await refresh_cleanup(request, db, parent)
        if any(
            json.loads(sibling.body_json).get("name") == native_body.name
            for sibling in siblings
        ):
            raise ProvisioningRefused(
                "each native allocation requires a distinct workload name"
            )
        assert_capacity(parent, siblings, nodes, cost)
        child_id = str(uuid.uuid4())
        native_body.approval_id = uuid.UUID(child_id)
        native_body.plan_revision = payload_digest(review.request)
        allocation_id = parameters["allocation_id"]
        cluster_name = (
            "sp-"
            + hashlib.sha256(
                json.dumps([str(org_id), str(workspace_id), allocation_id]).encode()
            ).hexdigest()[:32]
        )
        child = CapacityAllocation(
            id=child_id,
            capacity_request_id=parent.id,
            org_id=parent.org_id,
            workspace_id=parent.workspace_id,
            requester=parent.requester,
            request_id=str(body.operation_id),
            request_digest=payload_digest(review.request),
            request_payload=encode_payload(review.request),
            body_json=compact(native_body.model_dump(mode="json")),
            input_digest=input_digest,
            profile_id=body.profile_id,
            deployment_id=review.deployment_id,
            allocation_id=allocation_id,
            cluster_name=cluster_name,
            nodes=nodes,
            cost_micros=cost,
            resource_units=int(parameters["max_resource_units"]),
            runtime_seconds=int(parameters["max_runtime_seconds"]),
            expires_at=deadline,
            state="reserved",
        )
        db.add(child)
        await db.flush()
        reserved_layout = hybrid_layout(review.request)
        for slot in (reserved_layout or {}).get("nodes", []):
            gateway, vpc, tunnel = slot_identity(plan, slot)
            db.add(
                CapacitySlot(
                    key=digest([gateway, vpc, tunnel]),
                    allocation_id=child.id,
                    cluster_arn=plan["cluster_arn"],
                    gateway_instance_id=gateway,
                    gateway_vpc_ip=vpc,
                    node_tunnel_ip=tunnel,
                )
            )
        # Native authority reads a separate transaction; reserve durably first.
        await db.commit()
    result = await deployment_operations.create(
        request, db, org_id, workspace_id, native_body
    )
    # Re-lock after the native owner's commit. A parallel cleanup/status call
    # must never be overwritten by a delayed allocation response.
    parent = await parent_for(
        request, db, org_id, workspace_id, capacity_request_id, lock=True, current=False
    )
    await db.refresh(child, with_for_update=True)
    if child.state != "cleaned":
        child.state = "admitted"
        child.operation_id = result.get("operation_id")
    await db.commit()
    return {
        **result,
        "capacity_request_id": parent.id,
        "allocation_authorization_id": child.id,
        "authorization_kind": "strategy-delegation",
        "parent_approval_id": parent.approval_id,
    }


async def cleanup_proven(
    request, db, org_id, workspace_id, operation_id, allocation_id
):
    """Read each owner's store; no provider polling and no cross-store SQL join."""
    from app.models.controller_execution import ControllerExecutionAccounting

    owner = deployment_operations.composition(request)
    async with owner.operation_connect() as connection:
        terminal = await connection.fetchval(
            "SELECT o.state FROM harness_operations o WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3 "
            "AND (o.state<>'cancelled' OR (NOT o.cleanup_required AND EXISTS "
            "(SELECT 1 FROM harness_operation_leases l WHERE l.operation_id=o.operation_id AND l.closed_at IS NOT NULL)))",
            operation_id,
            org_id,
            workspace_id,
        )
    if terminal not in {"succeeded", "failed", "cancelled"}:
        return False
    accounting = await db.scalar(
        select(ControllerExecutionAccounting).where(
            ControllerExecutionAccounting.operation_id == operation_id,
            ControllerExecutionAccounting.org_id == org_id,
            ControllerExecutionAccounting.workspace_id == workspace_id,
        )
    )
    observation = accounting.observation if accounting else None
    return (
        isinstance(observation, dict)
        and observation.get("operation_id") == operation_id
        and observation.get("allocation_id") == allocation_id
        and observation.get("inventory_complete") is True
        and observation.get("may_mark_released") is True
    )


async def refresh_cleanup(request, db, parent):
    """Release slots only from the native terminal state AND complete finalizer proof."""
    children = await children_for(db, parent)
    for child in children:
        if child.state == "cleaned" or not child.operation_id:
            continue
        if await cleanup_proven(
            request,
            db,
            parent.org_id,
            parent.workspace_id,
            child.operation_id,
            child.allocation_id,
        ):
            child.state = "cleaned"
            await db.execute(
                delete(CapacitySlot).where(CapacitySlot.allocation_id == child.id)
            )
    await db.flush()
    return children


async def refresh_owner_cancelled_child(
    request, db, principal, intent, original, registration, *, unused_receipt=None
):
    """Project native cleanup during authenticated owner cancellation.

    This is bookkeeping for the exact original child, not capacity admission.
    Complete finalizer proof or a freshly validated native unused-cancellation
    receipt gates slot release. Parent approvals and cumulative spend are unchanged.
    """
    child = await db.scalar(
        select(CapacityAllocation).where(
            CapacityAllocation.id == intent.controller_approval_id,
            CapacityAllocation.org_id == principal.org_id,
            CapacityAllocation.workspace_id == principal.workspace_id,
            CapacityAllocation.requester == principal.subject,
        )
    )
    if child is None:
        return
    parent = await db.scalar(
        select(CapacityRequest)
        .where(
            CapacityRequest.id == child.capacity_request_id,
            CapacityRequest.org_id == principal.org_id,
            CapacityRequest.workspace_id == principal.workspace_id,
            CapacityRequest.requester == principal.subject,
        )
        .with_for_update()
    )
    await db.refresh(child)
    if (
        parent is None
        or child.capacity_request_id != parent.id
        or (child.org_id, child.workspace_id, child.requester)
        != (principal.org_id, principal.workspace_id, principal.subject)
        or parent.product_run_id != original.request.parameters.get("product_run_id")
        or child.deployment_id != str(intent.id)
        or child.operation_id != registration.operation_id
        or child.allocation_id != registration.allocation_id
        or child.request_id != registration.request_id
        or child.request_digest != registration.plan_digest
        or child.request_payload != encode_payload(original.request)
    ):
        raise ProvisioningRefused("Original capacity cancellation binding changed")
    if unused_receipt is not None:
        # The caller obtained this receipt from the existing ledger release in
        # this cancellation request. That owner rechecks the closed native fence,
        # original authorization, and absence of shared and domain effects.
        from app.models.operation_approval import OperationSettlementReceipt

        receipt = await db.get(OperationSettlementReceipt, unused_receipt)
        if receipt is None:
            raise ProvisioningRefused(
                "Original unused cancellation receipt unavailable"
            )
        payload = json.loads(receipt.payload_json)
        digest = hashlib.sha256(receipt.payload_json.encode()).hexdigest()
        if (
            receipt.receipt_id != "unused-cancellation:" + digest
            or receipt.payload_digest != digest
            or receipt.operation_id != registration.operation_id
            or receipt.disposition != "released"
            or any(
                payload.get(key) != value
                for key, value in {
                    "kind": "recovered-cancellation-before-provider",
                    "operation_id": registration.operation_id,
                    "deployment_id": str(intent.id),
                    "org_id": principal.org_id,
                    "workspace_id": principal.workspace_id,
                    "requester": principal.subject,
                    "allocation_id": registration.allocation_id,
                    "plan_digest": registration.plan_digest,
                    "source_fence": receipt.claim_fence_token,
                    "reservation_id": receipt.reservation_id,
                    "provider_calls": 0,
                    "domain_effects": 0,
                }.items()
            )
        ):
            raise ProvisioningRefused("Original unused cancellation receipt changed")
        child.state = "cleaned"
        await db.execute(
            delete(CapacitySlot).where(CapacitySlot.allocation_id == child.id)
        )
        await db.flush()
        return
    await refresh_cleanup(request, db, parent)


async def status(request, db, org_id, workspace_id, capacity_request_id):
    parent = await parent_for(
        request, db, org_id, workspace_id, capacity_request_id, lock=True, current=False
    )
    children = await refresh_cleanup(request, db, parent)
    await db.commit()
    return {
        "capacity_request_id": parent.id,
        "workspace_id": parent.workspace_id,
        "approval_id": parent.approval_id,
        "deadline_utc": parent.deadline.isoformat(),
        "revoked": parent.revoked,
        **aggregate(parent, children),
        "allocations": [
            {
                key: getattr(child, key)
                for key in (
                    "id",
                    "deployment_id",
                    "operation_id",
                    "allocation_id",
                    "cluster_name",
                    "profile_id",
                    "nodes",
                    "cost_micros",
                    "state",
                )
            }
            for child in children
        ],
        "receipt": json.loads(parent.workload_receipt_json or "{}"),
        "workload_manifest": json.loads(parent.workload_manifest_json or "{}"),
    }


async def workload(request, db, org_id, workspace_id, capacity_request_id):
    from app.services.compute_connection import require_current_consent
    from superplane_executor.grouped_serving import compose_serving_workload

    parent = await parent_for(
        request, db, org_id, workspace_id, capacity_request_id, lock=True, current=False
    )
    children = await refresh_cleanup(request, db, parent)
    previous = json.loads(parent.workload_manifest_json or "{}")
    response_scope = {
        "capacity_request_id": parent.id,
        "group_id": parent.id,
        "workspace_id": parent.workspace_id,
        "deadline_utc": parent.deadline.isoformat(),
        "receipt": json.loads(parent.workload_receipt_json or "{}"),
    }
    if parent.revoked or parent.deadline <= datetime.now(UTC):
        await db.commit()
        return {**previous, **response_scope, "authorization_current": False}
    await validate_parent(db, parent)
    await require_current_approval(
        org_id=org_id,
        workspace_id=workspace_id,
        request=decode_payload(parent.request_payload),
        approval_id=parent.approval_id,
    )
    rendered = []
    target = None
    for child in children:
        if child.state != "admitted":
            continue
        intent = await db.scalar(
            select(Deployment).where(
                Deployment.id == uuid.UUID(child.deployment_id),
                Deployment.org_id == org_id,
                Deployment.workspace_id == workspace_id,
            )
        )
        if intent is None or not child.operation_id:
            raise ProvisioningRefused(
                "capacity child lacks its native admitted deployment"
            )
        review = deployment_operations.stored_preview(intent)
        if (
            encode_payload(review.request) != child.request_payload
            or payload_digest(review.request) != child.request_digest
        ):
            raise ProvisioningRefused(
                "capacity child no longer matches its native admission"
            )
        await require_current_approval(
            org_id=org_id,
            workspace_id=workspace_id,
            request=review.request,
            approval_id=child.id,
        )
        await require_current_consent(request, db, review.request)
        next_target = {
            key: review.deployment_target[key]
            for key in (
                "cluster_id",
                "cluster_arn",
                "endpoint",
                "namespace",
                "provider_account_id",
            )
        }
        if target is not None and any(
            target[key] != next_target[key]
            for key in ("cluster_arn", "namespace", "endpoint")
        ):
            raise ProvisioningRefused("capacity child destination differs")
        target = next_target
        rendered.append(
            {
                "deployment_id": child.deployment_id,
                "operation_id": child.operation_id,
                "allocation_id": child.allocation_id,
                "cluster_name": child.cluster_name,
                "workload": render_review(review, org_id, workspace_id),
            }
        )
    if not rendered:
        await db.commit()
        return {
            **previous,
            **response_scope,
            "authorization_current": False,
            "active_allocations": [],
        }
    result = compose_serving_workload(
        group_id=parent.id,
        workspace_id=parent.workspace_id,
        name=json.loads(parent.strategy_json)["name"],
        target=target,
        children=rendered,
        workload_sha256=previous["workload_sha256"],
    )
    history = {
        object_key(obj): obj
        for obj in previous.get("historical_workload", previous.get("workload", []))
    }
    history.update({object_key(obj): obj for obj in result["workload"]})
    result["historical_workload"] = list(history.values())
    parent.workload_manifest_json = compact(result)
    await db.commit()
    return {**result, **response_scope, "authorization_current": True}


def object_key(obj):
    return "|".join(
        (
            obj["apiVersion"],
            obj["kind"],
            obj["metadata"]["namespace"],
            obj["metadata"]["name"],
        )
    )


def merge_receipt(manifest, previous, body):
    if body.workload_sha256 != manifest.get("workload_sha256"):
        raise ProvisioningRefused("receipt does not match generated group workload")
    expected = {
        object_key(obj): digest(obj)
        for obj in manifest.get("historical_workload", manifest["workload"])
    }
    merged = {
        "|".join((obj["apiVersion"], obj["kind"], obj["namespace"], obj["name"])): obj
        for obj in previous.get("objects", [])
    }
    for item in body.objects:
        obj = item.model_dump()
        key = "|".join((obj["apiVersion"], obj["kind"], obj["namespace"], obj["name"]))
        if expected.get(key) != obj["manifest_sha256"]:
            raise ProvisioningRefused(
                "receipt object differs from server-generated manifest"
            )
        old = merged.get(key)
        if old and old.get("uid") is not None and old["uid"] != obj["uid"]:
            raise ProvisioningRefused("a confirmed workload UID cannot be overwritten")
        merged[key] = obj
    return {
        "workload_sha256": body.workload_sha256,
        "objects": list(merged.values()),
        "observation_kind": "caller-reported",
    }


async def receipt(request, db, org_id, workspace_id, capacity_request_id, body):
    parent = await parent_for(
        request, db, org_id, workspace_id, capacity_request_id, lock=True, current=False
    )
    if (
        body.product_run_id != parent.product_run_id
        or not parent.workload_manifest_json
    ):
        raise ProvisioningRefused("receipt requires this run's generated workload")
    observed = merge_receipt(
        json.loads(parent.workload_manifest_json),
        json.loads(parent.workload_receipt_json or "{}"),
        body,
    )
    parent.workload_receipt_json = compact(observed)
    await db.commit()
    return {"capacity_request_id": parent.id, **observed}
