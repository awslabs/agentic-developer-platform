"""Remove only one registered namespace after its workload/credential cleanup."""

import asyncio
from datetime import UTC, datetime

from sqlalchemy import select

from app.adapters.product_aws_session import refusal
from app.database import async_session_factory
from app.models.capacity_request import CapacityAllocation
from app.models.cluster_membership import ClusterMembership
from app.models.controller_execution import ControllerCapacity
from app.models.deployment import Deployment
from app.models.membership_credential import MembershipCredential
from app.models.workspace import Workspace
from app.services.management_registration import (
    configuration,
    installed,
    management_clients,
)


async def require_empty(db, workspace):
    # These are the existing allocation/cleanup receipts. Failed or expired work
    # is not treated as deleted; use the normal workload cleanup first.
    checks = (
        select(Deployment.id).where(
            Deployment.org_id == workspace.org_id,
            Deployment.workspace_id == workspace.id,
            Deployment.status.notin_(["Deleted", "CancelledBeforeDispatch"]),
        ),
        select(ControllerCapacity.cluster_name).where(
            ControllerCapacity.org_id == str(workspace.org_id),
            ControllerCapacity.workspace_id == str(workspace.id),
            ControllerCapacity.state != "retired",
        ),
        select(CapacityAllocation.id).where(
            CapacityAllocation.org_id == str(workspace.org_id),
            CapacityAllocation.workspace_id == str(workspace.id),
            CapacityAllocation.state != "cleaned",
        ),
    )
    for statement in checks:
        if await db.scalar(statement.limit(1)) is not None:
            raise refusal(
                409,
                "workspace_resources_present",
                "Clean up this workspace's workloads and nodes before removing its namespace",
            )


async def remove_namespace(config, authority, workspace_id, member):
    from superplane_bootstrap.membership import SharedMembership

    identity = SharedMembership.create(
        org_id=str(member.org_id),
        workspace_id=str(workspace_id),
        cluster_id=str(member.cluster_id),
        cluster_arn=authority.document["target"]["cluster_arn"],
        endpoint=authority.document["target"]["endpoint"],
        request_id=str(member.operation_id),
    )
    if (
        identity.generation != member.generation
        or identity.namespace != member.namespace
    ):
        raise refusal(
            409, "namespace_ownership_conflict", "Namespace membership changed"
        )

    async def current():
        async with async_session_factory() as db:
            _, observed = await installed(db, member.org_id, member.cluster_id)
            workspace = await db.get(Workspace, workspace_id)
            row = await db.get(ClusterMembership, member.id)
            active = await db.scalar(
                select(MembershipCredential.membership_id)
                .where(
                    MembershipCredential.membership_id == member.id,
                    MembershipCredential.state != "revoked",
                )
                .limit(1)
            )
            if (
                observed != authority
                or workspace is None
                or workspace.status != "Teardown"
                or row is None
                or row.state != "removed"
                or row.namespace_uid != member.namespace_uid
                or row.generation != identity.generation
                or active is not None
            ):
                raise refusal(
                    409,
                    "namespace_removal_changed",
                    "Namespace removal evidence changed",
                )
            await require_empty(db, workspace)

    loop = asyncio.get_running_loop()

    def perform():
        from kubernetes.dynamic.exceptions import NotFoundError

        def verify():
            future = asyncio.run_coroutine_threadsafe(current(), loop)
            try:
                future.result(timeout=20)
            except BaseException:
                future.cancel()
                raise

        with management_clients(config, authority, str(workspace_id), verify) as (
            issuer,
            _,
        ):
            namespaces = issuer.client.resources.get(api_version="v1", kind="Namespace")
            verify()
            try:
                actual = namespaces.get(name=member.namespace).to_dict()
            except NotFoundError:
                return True
            metadata = actual.get("metadata", {})
            if (
                metadata.get("uid") != member.namespace_uid
                or not member.namespace_uid
                or metadata.get("annotations", {}).get("superplane.aws-e/membership")
                != identity.encode()
            ):
                raise refusal(
                    409,
                    "namespace_ownership_conflict",
                    "Namespace incarnation changed; refusing deletion",
                )
            verify()
            if not metadata.get("deletionTimestamp"):
                namespaces.delete(
                    name=member.namespace,
                    body={
                        "apiVersion": "v1",
                        "kind": "DeleteOptions",
                        "preconditions": {
                            "uid": member.namespace_uid,
                            "resourceVersion": metadata["resourceVersion"],
                        },
                    },
                )
            # Namespace deletion is asynchronous. Only absence means Deleted.
            try:
                namespaces.get(name=member.namespace)
            except NotFoundError:
                return True
            return False

    return await asyncio.to_thread(perform)


async def remove_workspace(db, workspace, expected_revision=None):
    from app.schemas.workspace import WorkspaceDeleteResponse

    if workspace.is_default:
        raise refusal(
            403, "default_workspace", "The platform default workspace cannot be removed"
        )
    _, authority = await installed(db, workspace.org_id, workspace.shared_cluster_id)
    config, entry = configuration(None)
    if entry["cluster_id"] != str(workspace.shared_cluster_id):
        raise refusal(
            409, "management_target_changed", "Installed management target changed"
        )
    if expected_revision is not None:
        from app.services.cli_lifecycle import workspace_snapshot

        _, snapshot = await workspace_snapshot(
            db, workspace.org_id, workspace.id, lock=True
        )
        if snapshot["revision"] != expected_revision:
            raise refusal(
                409, "workspace_changed", "Workspace lifecycle changed; review again"
            )
    if workspace.status == "Deleted":
        return WorkspaceDeleteResponse(
            id=workspace.id, status="Deleted", message="Workspace namespace removed"
        )
    if workspace.status not in {"registering", "registered", "Teardown"}:
        raise refusal(
            409, "workspace_changed", "Workspace registration is not removable"
        )
    await require_empty(db, workspace)
    member = await db.scalar(
        select(ClusterMembership)
        .where(
            ClusterMembership.workspace_id == workspace.id,
            ClusterMembership.org_id == workspace.org_id,
            ClusterMembership.cluster_id == workspace.shared_cluster_id,
            ClusterMembership.operation_id == workspace.operation_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if member is None:
        raise refusal(
            409,
            "namespace_ownership_conflict",
            "Original namespace membership unavailable",
        )
    workspace.status = "Teardown"
    member.state, member.removal_reason = "removed", "workspace namespace removal"
    member.removed_at = member.removed_at or datetime.now(UTC)
    await db.commit()
    # The existing credential controller revokes each revision and removes only
    # this workspace's projected key; sibling workspaces continue to renew.
    pending = await db.scalar(
        select(MembershipCredential.membership_id)
        .where(
            MembershipCredential.membership_id == member.id,
            MembershipCredential.state != "revoked",
        )
        .limit(1)
    )
    if pending is not None:
        return WorkspaceDeleteResponse(
            id=workspace.id,
            status="Teardown",
            message="Revoking namespace credentials; repeat delete to observe completion",
        )
    if await remove_namespace(config, authority, workspace.id, member):
        workspace.status = "Deleted"
        await db.commit()
    return WorkspaceDeleteResponse(
        id=workspace.id,
        status=workspace.status,
        message="Workspace namespace removed"
        if workspace.status == "Deleted"
        else "Namespace deletion in progress; repeat delete to observe completion",
    )
