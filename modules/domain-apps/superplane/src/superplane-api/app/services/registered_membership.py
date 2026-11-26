"""Read canonical namespace membership alongside its registration receipt."""

from sqlalchemy import select

from app.models.cluster_membership import ClusterMembership
from app.models.cluster_registration_request import ClusterRegistrationRequest


async def registration_membership(db, workspace, *, for_update=False):
    if getattr(workspace, "shared_cluster_id", None) is None:
        return None, None
    query = (
        select(ClusterMembership)
        .where(
            ClusterMembership.org_id == workspace.org_id,
            ClusterMembership.workspace_id == workspace.id,
            ClusterMembership.state == "active",
        )
        .execution_options(populate_existing=True)
    )
    receipt = (
        select(ClusterRegistrationRequest)
        .where(
            ClusterRegistrationRequest.org_id == workspace.org_id,
            ClusterRegistrationRequest.operation_id == workspace.operation_id,
            ClusterRegistrationRequest.workspace_id == workspace.id,
        )
        .execution_options(populate_existing=True)
    )
    if for_update:
        query, receipt = query.with_for_update(), receipt.with_for_update()
    return await db.scalar(query), await db.scalar(receipt)
