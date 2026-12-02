"""Recognize infrastructure registered without transferring its ownership."""

from sqlalchemy import select

from app.models.cluster import Cluster


def is_external_cluster(cluster):
    state = cluster.actual_state_json if cluster is not None else None
    return isinstance(state, dict) and "external_registration" in state


async def workspace_has_external_cluster(db, workspace, *, lock=False):
    if workspace.cluster_id is None:
        return False
    query = select(Cluster).where(
        Cluster.id == workspace.cluster_id, Cluster.org_id == workspace.org_id
    )
    if lock:
        query = query.with_for_update()
    return is_external_cluster(await db.scalar(query))


async def reject_external_adoption(db, org_id, body):
    if body.mode != "adopt" or not body.cluster_reference:
        return
    clusters = (
        await db.scalars(
            select(Cluster).where(
                Cluster.org_id == org_id,
                Cluster.name == body.cluster_reference,
            )
        )
    ).all()
    if any(is_external_cluster(cluster) for cluster in clusters):
        from app.services.provisioning import ProvisioningRefused

        raise ProvisioningRefused("externally managed cluster cannot be adopted")
