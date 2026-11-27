"""Workspace CRUD endpoints — scoped to org_id from JWT."""

import json
import logging
import uuid
from typing import Annotated, Literal
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi import Response, APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.middleware.auth import get_current_org
from app.models.cluster import Cluster
from app.models.cloud_account import CloudAccount
from app.models.workspace import STATUS_ACTIVE, Workspace
from app.schemas.workspace import (
    CreateWorkspaceRequest,
    EligibleClusterListResponse,
    EligibleClusterResponse,
    KubeconfigResponse,
    WorkspaceDeleteResponse,
    WorkspaceListResponse,
    WorkspaceResponse,
)
from app.services.external_ownership import is_external_cluster
from app.services.provisioning import (
    ProvisioningError,
    ProvisioningRefused,
    get_operation_facade,
    observe,
    start_teardown,
    summarize,
)
from app.services.quota import enforce_workspace_creation_quota

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/workspaces", tags=["workspaces"])

# Heartbeat staleness threshold — if no heartbeat for this long, mark as Degraded
HEARTBEAT_STALE_THRESHOLD = timedelta(minutes=5)

# Default budget guardrails for research workspaces (when not explicitly set)
RESEARCH_DEFAULT_BUDGET: dict[str, Decimal | int] = {
    "max_daily_usd": Decimal("100.00"),
    "max_gpus": 8,
}


def _make_display_name(name: str, isolation_mode: str) -> str:
    """Generate display name with isolation mode tag (e.g. 'ml-research [research]')."""
    if isolation_mode == "research":
        return f"{name} [research]"
    return name


def _effective_health_status(cluster: Cluster) -> str:
    """Compute effective health status, degrading if heartbeat is stale.

    If the last heartbeat is older than HEARTBEAT_STALE_THRESHOLD, the cluster
    is considered Degraded regardless of the last reported health status.
    """
    if is_external_cluster(cluster):
        return "Unknown"
    if cluster.last_heartbeat is None:
        return cluster.health_status or "Unknown"

    now = datetime.now(timezone.utc)
    heartbeat_age = now - cluster.last_heartbeat
    if heartbeat_age > HEARTBEAT_STALE_THRESHOLD:
        logger.info(
            "Cluster %s heartbeat stale (age=%s). Marking as Degraded (was %s).",
            cluster.id,
            heartbeat_age,
            cluster.health_status,
        )
        return "Degraded"

    return cluster.health_status or "Unknown"


def _workspace_to_response(
    ws: Workspace, cluster: Cluster | None = None, account: CloudAccount | None = None
) -> WorkspaceResponse:
    """Convert a Workspace model + optional Cluster to a response schema."""
    cluster_health = None
    external = is_external_cluster(cluster)
    if cluster:
        cluster_health = _effective_health_status(cluster)

    placement = json.loads(ws.operation_request_json or "{}")
    arn_parts = (cluster.eks_cluster_arn or "").split(":") if cluster else []
    observed_region = arn_parts[3] if len(arn_parts) == 6 else None
    return WorkspaceResponse(
        account_id=account.account_identifier if account else None,
        requested_region=placement.get("region"),
        cluster_id=cluster.id if cluster else None,
        cluster_name=cluster.name if cluster else None,
        cluster_region=observed_region,
        cloud_provider=cluster.cloud_provider
        if cluster
        else (account.provider if account else None),
        id=ws.id,
        org_id=ws.org_id,
        name=ws.name,
        isolation_mode=ws.isolation_mode,
        display_name=_make_display_name(ws.name, ws.isolation_mode),
        status="registered"
        if external and ws.status in {"Ready", "Active", "active"}
        else ws.status,
        provisioning_operation_id=ws.provisioning_operation_id,
        is_default=ws.is_default,
        budget_max_daily_usd=ws.budget_max_daily_usd,
        budget_max_hourly_usd=ws.budget_max_hourly_usd,
        budget_max_gpus=ws.budget_max_gpus,
        agent_iam_role_arn=ws.agent_iam_role_arn,
        cluster_health=cluster_health,
        last_heartbeat=cluster.last_heartbeat if cluster and not external else None,
        created_at=ws.created_at,
        updated_at=ws.updated_at,
    )


def _operation_request(body: CreateWorkspaceRequest) -> str:
    from app.services.onboarding import placement_document

    return json.dumps(
        placement_document(body, exclude={"operation_id", "approval_id"}),
        sort_keys=True,
        separators=(",", ":"),
    )


async def _workspace_for_operation(
    db: AsyncSession,
    org_id: uuid.UUID,
    body: CreateWorkspaceRequest,
    operation_request: str,
    *,
    for_update: bool = False,
) -> Workspace | None:
    query = (
        select(Workspace)
        .where(
            Workspace.org_id == org_id,
            Workspace.operation_id == body.operation_id,
        )
        .execution_options(populate_existing=True)
    )
    if for_update:
        query = query.with_for_update()
    workspace = await db.scalar(query)
    if workspace is None:
        return None
    if workspace.operation_request_json != operation_request:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Operation ID was already used for a different workspace request",
        )
    return workspace


async def _reconcile_workspace_provisioning(
    db: AsyncSession,
    org_id: uuid.UUID,
    body: CreateWorkspaceRequest,
    operation_request: str,
) -> WorkspaceResponse:
    workspace = await _workspace_for_operation(
        db, org_id, body, operation_request, for_update=True
    )
    if workspace is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Workspace operation disappeared before it could be reconciled",
        )
    if workspace.status == "Failed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "create_operation_failed",
                "message": "Workspace operation failed; inspect the workspace and use a new operation ID for a new request",
            },
        )
    if workspace.status != "Provisioning":
        return _workspace_to_response(workspace)

    opening = workspace.provisioning_operation_id is None
    try:
        if opening:
            raise ProvisioningError(
                "Legacy workspace has no admitted operation; reconcile its original request before retrying"
            )
        else:
            progress = await _observe_workspace(
                workspace, workspace.provisioning_operation_id
            )
    except ProvisioningRefused as exc:
        if opening:
            workspace.status = "Failed"
            await db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    except ProvisioningError as exc:
        logger.error("Provisioning unavailable for workspace %s: %s", workspace.id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc

    if progress.is_conclusive_failure:
        workspace.status = "Failed"
    # A completed preparation/apply phase is not workspace readiness. Bootstrap
    # registration owns Active after scoped credentials and observations verify it.
    await db.commit()
    await db.refresh(workspace)
    logger.info("Workspace %s provisioning: %s", workspace.id, summarize(progress))
    if workspace.status == "Failed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "create_operation_failed",
                "message": "Workspace provisioning operation reported failure",
            },
        )
    return _workspace_to_response(workspace)


async def _observe_workspace(workspace, operation_id):
    """Scope org-level replay to the registered workspace, restoring the context."""
    from dataclasses import replace
    from app.adapters.operation_authority_source import (
        acting_principal,
        set_acting_principal,
        reset_acting_principal,
    )

    caller = acting_principal()
    if (
        caller is None
        or caller.org_id != str(workspace.org_id)
        or caller.workspace_id not in ("", str(workspace.id))
    ):
        raise ProvisioningRefused("workspace observation principal mismatch")
    token = set_acting_principal(replace(caller, workspace_id=str(workspace.id)))
    try:
        return await observe(operation_id)
    finally:
        reset_acting_principal(token)


def _teardown_request_id(org_id: uuid.UUID, workspace_id: uuid.UUID) -> str:
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"adp:superplane:{org_id}:workspace:{workspace_id}:teardown",
        )
    )


async def _reconcile_workspace_teardown(
    workspace: Workspace,
    org_id: uuid.UUID,
    db: AsyncSession,
    *,
    open_if_missing: bool,
) -> None:
    await db.refresh(workspace, with_for_update=True)
    if workspace.status != "Teardown":
        return
    try:
        if workspace.teardown_operation_id:
            progress = await _observe_workspace(
                workspace, workspace.teardown_operation_id
            )
        elif open_if_missing:
            progress = await start_teardown(
                operation_id=_teardown_request_id(org_id, workspace.id),
                workspace_id=str(workspace.id),
                org_id=str(org_id),
                workspace_name=workspace.name,
            )
            workspace.teardown_operation_id = progress.operation_id
        else:
            return
    except ProvisioningError:
        if open_if_missing:
            raise
        return

    if progress.is_conclusive_success:
        workspace.status = "Deleted"
    elif progress.is_conclusive_failure:
        workspace.status = "Failed"
    await db.commit()
    await db.refresh(workspace)
    logger.info("Workspace %s teardown: %s", workspace.id, summarize(progress))


@router.post("", response_model=WorkspaceResponse, status_code=status.HTTP_201_CREATED)
async def create_workspace(
    body: CreateWorkspaceRequest,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
) -> WorkspaceResponse:
    """Admit an approved plan before creating its workspace and ownership grant."""
    from app.operation_activation import require_installed_lifecycle_binding

    try:
        await require_installed_lifecycle_binding(str(org_id))
    except ProvisioningError as error:
        raise HTTPException(503, str(error)) from None
    from app.adapters.operation_authority_source import (
        acting_principal,
        GrantBackedAuthority,
    )
    from app.database import async_session_factory
    from app.models.workspace_grant import WorkspaceGrantRecord
    from app.services.onboarding import normalized_request, preview
    from app.services.provisioning import start_planned_provision
    from harness_jobs.identity import OperationRequest
    from workspace_provisioning.runtime_config import LifecycleRefused
    from workspace_provisioning.shared_membership import approved_membership

    body = normalized_request(body)
    from app.services.external_ownership import reject_external_adoption

    try:
        await reject_external_adoption(db, org_id, body)
    except ProvisioningRefused as error:
        raise HTTPException(409, str(error)) from None
    operation_request = _operation_request(body)
    existing = await _workspace_for_operation(db, org_id, body, operation_request)
    if existing is not None:
        return await _reconcile_workspace_provisioning(
            db, org_id, body, operation_request
        )
    if get_operation_facade() is None:
        raise HTTPException(503, "Workspace provisioning service is unavailable")
    if not body.plan_revision:
        raise HTTPException(422, "A reviewed workspace plan revision is required")
    await enforce_workspace_creation_quota(org_id, db)
    try:
        plan = await preview(db, org_id, body)
        if plan["revision"] != body.plan_revision:
            raise HTTPException(
                409, "Workspace plan changed; review and approve the current revision"
            )
        approved_request = plan["approval_request"]
        membership = None
        if (
            body.cluster_placement == "shared"
            or "shared_membership" in approved_request["parameters"]
        ):
            membership = approved_membership(
                approved_request["parameters"],
                org_id=str(org_id),
                workspace_id=plan["workspace_id"],
            )
        if body.cluster_placement == "dedicated" and membership is not None:
            raise ProvisioningRefused(
                "shared membership differs from requested placement"
            )
        if body.cluster_placement == "shared" and (
            membership is None or membership.request_id != str(body.operation_id)
        ):
            raise ProvisioningRefused(
                "approved membership names another creation request"
            )
        if body.approval_id is not None:
            authority = GrantBackedAuthority(async_session_factory)
            principal = await authority.resolve(
                org_id=str(org_id),
                workspace_id=plan["workspace_id"],
                permission="workspace:provision",
            )
            context = await authority.approval_for(
                principal=principal,
                request=OperationRequest(
                    action="provision",
                    idempotency_key=str(body.operation_id),
                    parameters=approved_request["parameters"],
                ),
            )
            if context.record is None or context.record.approval_id != str(
                body.approval_id
            ):
                raise ProvisioningRefused(
                    "approval reference does not match this request"
                )
        progress = await start_planned_provision(
            operation_id=str(body.operation_id),
            workspace_id=plan["workspace_id"],
            org_id=str(org_id),
            parameters=approved_request["parameters"],
        )
    except (ProvisioningRefused, LifecycleRefused) as error:
        raise HTTPException(403, str(error)) from None
    except ProvisioningError:
        raise HTTPException(
            503, "Workspace admission is unavailable; retain the request identity"
        ) from None
    caller = acting_principal()
    if caller is None:
        raise HTTPException(503, "Workspace ownership principal is unavailable")
    workspace = Workspace(
        id=uuid.UUID(plan["workspace_id"]),
        org_id=org_id,
        name=body.name,
        operation_id=body.operation_id,
        operation_request_json=operation_request,
        provisioning_operation_id=progress.operation_id,
        isolation_mode=body.isolation_mode,
        quotas_json=body.quotas_json,
        aws_account_id=uuid.UUID(plan["cloud_account_id"])
        if plan.get("cloud_account_id")
        else None,
        budget_max_daily_usd=body.budget_max_daily_usd,
        budget_max_gpus=body.budget_max_gpus,
        status={
            "succeeded": "Provisioning",
            "failed": "Failed",
            "cancelled": "Failed",
            "unknown": "Unknown",
        }.get(progress.state, "Provisioning"),
    )
    db.add(workspace)
    try:
        await db.flush()
        if body.cluster_placement == "shared":
            from app.adapters.shared_membership import reserve_workspace_membership

            await reserve_workspace_membership(db, membership)
        db.add(
            WorkspaceGrantRecord(
                workspace_id=workspace.id,
                org_id=org_id,
                principal=caller.subject,
                principal_type=caller.account_type,
                permissions="workspace:administer",
            )
        )
        await db.commit()
    except LifecycleRefused:
        await db.rollback()
        raise HTTPException(
            409,
            "Approved shared membership changed; retain the admitted request identity",
        ) from None
    except IntegrityError:
        await db.rollback()
        existing = await _workspace_for_operation(db, org_id, body, operation_request)
        if existing is None:
            raise
        return await _reconcile_workspace_provisioning(
            db, org_id, body, operation_request
        )
    await db.refresh(workspace)
    return _workspace_to_response(workspace).model_copy(
        update={"operation_state": progress.state}
    )


@router.get("", response_model=WorkspaceListResponse | EligibleClusterListResponse)
async def list_workspaces(
    request: Request,
    view: Literal["workspaces", "eligible-clusters"] = "workspaces",
    product_id: str | None = None,
    project_id: str | None = None,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
) -> WorkspaceListResponse | EligibleClusterListResponse:
    """List all workspaces for the authenticated organization.

    Research workspaces appear with a [research] tag in the display_name.
    """
    if view == "eligible-clusters":
        return await list_eligible_clusters(request=request, org_id=org_id, db=db)
    result = await db.execute(
        select(Workspace)
        .where(Workspace.org_id == org_id)
        .order_by(Workspace.created_at.desc())
    )
    workspaces = result.scalars().all()
    product_scope = None
    if product_id is not None:
        from app.adapters.product_context import product_context
        from app.auth import authorized_workspace_ids
        from superplane_auth.policy import Permission

        product_scope = getattr(request.state, "product_context", None)
        if (
            not product_scope
            or product_scope.get("product_id") != product_id
            or (
                project_id is not None and product_scope.get("project_id") != project_id
            )
        ):
            product_scope = await product_context(
                request.headers.get("authorization"), product_id, project_id
            )
        caller = getattr(request.state, "caller", None)
        if caller is None:
            raise HTTPException(403, "Verified Product workspace identity required")
        allowed = await authorized_workspace_ids(db, caller, Permission.READ)

        def matches(ws):
            try:
                receipt = json.loads(ws.operation_request_json or "{}")
                return (
                    isinstance(receipt, dict)
                    and ws.id in allowed
                    and all(receipt.get(k) == v for k, v in product_scope.items())
                )
            except (ValueError, TypeError):
                return False

        from app.services.management_authorization import managed_binding

        visible = []
        for ws in workspaces:
            binding = await managed_binding(db, ws)
            if (
                binding is not None
                and all(binding.get(k) == v for k, v in product_scope.items())
            ) or matches(ws):
                visible.append(ws)
        workspaces = visible
    pending = [
        ws
        for ws in workspaces
        if ws.status == "registering" and ws.shared_cluster_id is not None
    ]
    if pending:
        from app.services.management_registration import observe_registration

        for ws in pending:
            await observe_registration(db, ws)
        await db.commit()
        for ws in pending:
            await db.refresh(ws)
    cluster_ids = {ws.cluster_id for ws in workspaces if ws.cluster_id}
    account_ids = {ws.aws_account_id for ws in workspaces if ws.aws_account_id}
    clusters = (
        {
            c.id: c
            for c in (
                await db.scalars(
                    select(Cluster).where(
                        Cluster.org_id == org_id, Cluster.id.in_(cluster_ids)
                    )
                )
            ).all()
        }
        if cluster_ids
        else {}
    )
    accounts = (
        {
            c.id: c
            for c in (
                await db.scalars(
                    select(CloudAccount).where(
                        CloudAccount.org_id == org_id, CloudAccount.id.in_(account_ids)
                    )
                )
            ).all()
        }
        if account_ids
        else {}
    )
    return WorkspaceListResponse(
        workspaces=[
            _workspace_to_response(
                ws, clusters.get(ws.cluster_id), accounts.get(ws.aws_account_id)
            )
            for ws in workspaces
        ],
        total=len(workspaces),
        **(product_scope or {}),
    )


async def list_eligible_clusters(
    request: Request,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
) -> EligibleClusterListResponse:
    """List clusters the verified caller has explicit live authority to use.

    Issue #6048. Selected through GET /workspaces?view=eligible-clusters,
    retaining the existing Gateway route contract. Returns only
    clusters explicitly ``sharing_enabled`` under the caller's own
    authenticated organization — never another organization's, even one in
    the same AWS account. See ``app/services/cluster_sharing.py``.
    """
    from app.services.cluster_sharing import (
        list_eligible_clusters as resolve_eligible_clusters,
    )

    try:
        eligible = await resolve_eligible_clusters(
            db,
            org_id,
            caller=getattr(request.state, "caller", None),
            identity_reader=getattr(request.app.state, "current_identity_reader", None),
        )
    except ProvisioningRefused as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return EligibleClusterListResponse(
        clusters=[
            EligibleClusterResponse(
                id=cluster.id,
                name=cluster.name,
                cluster_arn=cluster.cluster_arn,
                platform_eligible=cluster.platform_eligible,
                member_count=cluster.member_count,
            )
            for cluster in eligible
        ]
    )


@router.get("/{workspace_id}", response_model=WorkspaceResponse)
async def get_workspace(
    workspace_id: uuid.UUID,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
    request: Request = None,
) -> WorkspaceResponse:
    """Get workspace details including cluster health from last heartbeat."""
    result = await db.execute(
        select(Workspace).where(
            Workspace.id == workspace_id, Workspace.org_id == org_id
        )
    )
    workspace = result.scalar_one_or_none()

    if workspace is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found"
        )

    if workspace.shared_cluster_id is not None and workspace.status == "registering":
        from app.services.management_registration import observe_registration

        await observe_registration(db, workspace)
        await db.commit()
        # Registration expires the database-generated updated_at value.
        # Load it asynchronously before the synchronous response serializer.
        await db.refresh(workspace)
    elif workspace.shared_cluster_id is None:
        await _reconcile_workspace_teardown(
            workspace, org_id, db, open_if_missing=False
        )

    # Fetch associated cluster health if available
    cluster: Cluster | None = None
    if workspace.cluster_id:
        cluster_result = await db.execute(
            select(Cluster).where(
                Cluster.id == workspace.cluster_id, Cluster.org_id == org_id
            )
        )
        cluster = cluster_result.scalar_one_or_none()

    account = (
        await db.scalar(
            select(CloudAccount).where(
                CloudAccount.id == workspace.aws_account_id,
                CloudAccount.org_id == org_id,
            )
        )
        if workspace.aws_account_id
        else None
    )
    response = _workspace_to_response(workspace, cluster, account)
    composition = (
        getattr(request.app.state, "trust_composition", None) if request else None
    )
    if composition is not None and workspace.provisioning_operation_id:
        from app.services.provisioning_progress import read_progress
        from app.schemas.workspace import ProvisioningProgress

        try:
            response.provisioning_progress = ProvisioningProgress.model_validate(
                await read_progress(composition, workspace, cluster=cluster)
            )
        except Exception:
            logger.exception(
                "Workspace provisioning progress unavailable for %s", workspace.id
            )
    return response


@router.get("/{workspace_id}/provider-authority")
async def workspace_provider_authority(
    workspace_id: uuid.UUID,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
    request: Request = None,
):
    """Workspace-authorized metadata; Gateway resolves live provider evidence."""
    workspace = await db.scalar(
        select(Workspace).where(
            Workspace.id == workspace_id, Workspace.org_id == org_id
        )
    )
    if workspace is None:
        raise HTTPException(404, "Workspace not found")
    account = (
        await db.scalar(
            select(CloudAccount).where(
                CloudAccount.id == workspace.aws_account_id,
                CloudAccount.org_id == org_id,
            )
        )
        if workspace.aws_account_id
        else None
    )
    handles = json.loads(account.adp_credential_ids_json or "[]") if account else []
    if workspace.provisioning_operation_id:
        from app.services.workspace_provider_reading import provisioning_credential

        composition = (
            getattr(request.app.state, "trust_composition", None) if request else None
        )
        if composition is None:
            raise HTTPException(503, "Workspace provider observation is unavailable")
        # Multiple workspaces can share one account, but their installation-owned
        # provider credentials are bound to individual provisioning requests.
        handles = [await provisioning_credential(composition, workspace)]
    managed = [h for h in handles if h.startswith("spda1:")]
    if managed and (len(managed) != 1 or len(handles) != 1):
        raise HTTPException(409, "Workspace provider authority is ambiguous")
    return {
        "workspace_id": str(workspace_id),
        "org_id": str(org_id),
        "managed": bool(managed),
        "credential_id": managed[0] if managed else None,
        "account_id": account.account_identifier if account else None,
    }


@router.get("/{workspace_id}/lifecycle")
async def get_workspace_lifecycle(
    workspace_id: uuid.UUID,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    """Bounded read-only review; does not reconcile or open a teardown operation."""
    from app.services.cli_lifecycle import workspace_snapshot

    return (await workspace_snapshot(db, org_id, workspace_id))[1]


@router.delete("/{workspace_id}", response_model=WorkspaceDeleteResponse)
async def delete_workspace(
    workspace_id: uuid.UUID,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
    expected_revision: Annotated[str | None, Query(pattern=r"^[a-f0-9]{64}$")] = None,
) -> WorkspaceDeleteResponse:
    """Teardown a workspace — updates status and triggers teardown workflow."""
    from app.config import settings
    from app.operation_activation import require_admission_enabled

    result = await db.execute(
        select(Workspace)
        .where(Workspace.id == workspace_id, Workspace.org_id == org_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    workspace = result.scalar_one_or_none()

    if workspace is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found"
        )

    if (
        workspace.shared_cluster_id is not None
        and workspace.provisioning_operation_id is None
    ):
        from app.services.management_removal import remove_workspace

        return await remove_workspace(db, workspace, expected_revision)

    try:
        require_admission_enabled(
            lifecycle=settings.superplane_paid_worker_mode != "legacy"
        )
    except ProvisioningError as error:
        raise HTTPException(503, str(error)) from None
    if settings.superplane_paid_worker_mode != "legacy":
        raise HTTPException(
            503, "native worker has no approved teardown phase; review retirement first"
        )

    if expected_revision is not None:
        from app.services.cli_lifecycle import workspace_snapshot

        _, snapshot = await workspace_snapshot(db, org_id, workspace_id, lock=True)
        if snapshot["revision"] != expected_revision:
            raise HTTPException(409, "Workspace lifecycle changed; review again")

    from app.services.external_ownership import workspace_has_external_cluster

    if await workspace_has_external_cluster(db, workspace, lock=True):
        raise HTTPException(409, "Externally managed cluster cannot be torn down")

    # Prevent deletion of the platform's default workspace
    if workspace.is_default:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot delete the platform's default workspace. "
            "The default workspace is managed by the platform and cannot be removed via CLI.",
        )

    try:
        require_admission_enabled(lifecycle=True)
    except ProvisioningError as error:
        raise HTTPException(503, str(error)) from None
    if workspace.status == "Deleted":
        return WorkspaceDeleteResponse(id=workspace.id, status="Deleted")
    if workspace.status == "Teardown":
        try:
            await _reconcile_workspace_teardown(
                workspace, org_id, db, open_if_missing=True
            )
        except ProvisioningError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
            ) from exc
        if workspace.status == "Failed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Workspace teardown operation reported failure",
            )
        return WorkspaceDeleteResponse(id=workspace.id, status=workspace.status)

    # Captured before the transition so a refused or unavailable teardown can be
    # rolled back to the status the workspace actually had.
    previous_status = workspace.status

    if get_operation_facade() is None:
        raise HTTPException(503, "Workspace provisioning service is unavailable")

    workspace.status = "Teardown"
    await db.commit()

    # Begin teardown under an authorized operation. Teardown is the same authority
    # question as provisioning with the opposite effect, so it goes through the
    # same facade and the same permission rather than a weaker local check.
    try:
        await _reconcile_workspace_teardown(
            workspace,
            org_id,
            db,
            open_if_missing=True,
        )
    except ProvisioningRefused as exc:
        # Restore the prior status: the workspace was not torn down, and leaving it
        # in Teardown would make a refused request look like one in progress.
        await db.refresh(workspace, with_for_update=True)
        if workspace.status == "Teardown" and workspace.teardown_operation_id is None:
            workspace.status = previous_status
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    except ProvisioningError as exc:
        # Admission may have committed before its reply was lost. Keep the
        # durable teardown intent, blocking new use until the same request is
        # reconciled. Restoring Active here would advertise capacity being removed.
        logger.error("Teardown unavailable for workspace %s: %s", workspace.id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc

    if workspace.status == "Failed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Workspace teardown operation reported failure",
        )

    return WorkspaceDeleteResponse(id=workspace.id, status=workspace.status)


@router.post("/{workspace_id}/kubeconfig", response_model=KubeconfigResponse)
async def generate_kubeconfig(
    workspace_id: uuid.UUID,
    response: Response,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
) -> KubeconfigResponse:
    """Generate a scoped kubeconfig for direct cluster access.

    Registered namespace workspaces export their verified, short-lived member
    credential. Dedicated exports require full execution activation and use an
    ``aws eks get-token`` exec plugin under the caller's workspace role authority.
    Both paths pin the cluster CA.
    """
    from app.services.eks_auth import EksAuthError, describe_cluster_ca
    from app.services.kubeconfig import KubeconfigError
    from app.services.kubeconfig import generate_kubeconfig as gen_kubeconfig
    from app.services.proxy import ProxyError

    result = await db.execute(
        select(Workspace).where(
            Workspace.id == workspace_id, Workspace.org_id == org_id
        )
    )
    workspace = result.scalar_one_or_none()

    if workspace is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found"
        )

    if (
        workspace.shared_cluster_id is not None
        and workspace.provisioning_operation_id is None
    ):
        from app.services.management_access import kubeconfig

        result = await kubeconfig(db, workspace)
        response.headers["Cache-Control"] = "no-store"
        return result

    from app.management import management_only

    if management_only():
        raise HTTPException(503, "Workspace execution is not activated")

    if workspace.status not in {STATUS_ACTIVE, "Active"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Workspace is not active (status: {workspace.status}). Kubeconfig requires an active workspace.",
        )

    if not workspace.cluster_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No cluster associated with this workspace",
        )

    # Fetch cluster details
    cluster_result = await db.execute(
        select(Cluster).where(Cluster.id == workspace.cluster_id)
    )
    cluster = cluster_result.scalar_one_or_none()

    if cluster is None or not cluster.endpoint:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cluster endpoint not available",
        )

    # Account, region and EKS cluster name all come from the cluster's ARN, which is
    # authoritative: the workspace cluster need not be in the control plane's own region,
    # and its real EKS name need not match the display name on the row.
    from app.services.proxy import (
        _get_aws_account_from_cluster,
        _get_cluster_name_from_arn,
        _get_region_from_cluster,
        _get_workspace_external_id,
        assume_role_for_cluster,
    )

    workspace_aws_account_id = _get_aws_account_from_cluster(cluster)

    if not workspace_aws_account_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot determine AWS account for kubeconfig generation",
        )

    eks_cluster_name = _get_cluster_name_from_arn(cluster)
    cluster_region = _get_region_from_cluster(cluster)

    # Read the tenant's ExternalId from their stored cloud-account record (U16a, #5051)
    # so the exported config's exec plugin can satisfy a trust policy that requires it.
    external_id = await _get_workspace_external_id(workspace, db)

    # Resolve the cluster CA from EKS, which is authoritative for it. Generation is
    # refused if it cannot be resolved rather than emitting a config that would connect
    # without verifying the cluster's identity.
    try:
        credentials = assume_role_for_cluster(
            workspace_aws_account_id,
            workspace.name,
            session_suffix="kubeconfig",
            external_id=external_id,
        )
        cluster_ca_cert = describe_cluster_ca(
            cluster_name=eks_cluster_name,
            credentials=credentials,
            region=cluster_region,
        )
    except (EksAuthError, ProxyError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Cannot generate kubeconfig: {exc}",
        ) from exc

    try:
        kubeconfig_yaml, expires_at = gen_kubeconfig(
            cluster_endpoint=cluster.endpoint,
            cluster_ca_cert=cluster_ca_cert,
            cluster_name=eks_cluster_name,
            workspace_aws_account_id=workspace_aws_account_id,
            workspace_name=workspace.name,
            region=cluster_region,
            external_id=external_id,
        )
    except KubeconfigError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        logger.error(
            "Kubeconfig generation failed for workspace %s: %s", workspace_id, exc
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to generate kubeconfig. Check server logs for details.",
        ) from exc

    return KubeconfigResponse(kubeconfig=kubeconfig_yaml, expires_at=expires_at)
