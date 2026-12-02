"""Use live Product access for canonical management namespace workspaces."""

import json
from urllib.parse import quote

import httpx
from sqlalchemy import select
from superplane_auth.policy import Permission, WorkspaceGrant, expand_permissions

from app.adapters.product_aws_session import refusal, trusted_origin
from app.adapters.product_context import product_context
from app.config import settings
from app.models.cluster import Cluster
from app.models.cluster_membership import ClusterMembership
from app.models.cluster_registration_request import ClusterRegistrationRequest
from app.services.existing_cluster_registration import _digest

MEMBER_PERMISSIONS = frozenset(
    {Permission.READ, Permission.PROVISION, Permission.SPEND, Permission.RECOVER}
)


async def managed_binding(db, workspace):
    if (
        workspace.shared_cluster_id is None
        or workspace.provisioning_operation_id is not None
    ):
        return None
    cluster = await db.get(Cluster, workspace.shared_cluster_id)
    if cluster is None or not cluster.platform_eligible:
        return None
    if (cluster.actual_state_json or {}).get("external_registration", {}).get("management_namespace") is not True:
        return None
    from superplane_bootstrap.membership import SharedMembership

    receipt = await db.get(
        ClusterRegistrationRequest, (workspace.org_id, workspace.operation_id)
    )
    member = await db.scalar(
        select(ClusterMembership).where(
            ClusterMembership.org_id == workspace.org_id,
            ClusterMembership.workspace_id == workspace.id,
            ClusterMembership.operation_id == workspace.operation_id,
        )
    )
    try:
        binding = json.loads(workspace.operation_request_json or "{}")
        expected = SharedMembership.create(
            org_id=str(workspace.org_id),
            workspace_id=str(workspace.id),
            cluster_id=str(cluster.id),
            cluster_arn=cluster.eks_cluster_arn,
            endpoint=cluster.endpoint,
            request_id=str(workspace.operation_id),
        )
        if (
            not cluster.sharing_enabled
            or cluster.workspace_id is not None
            or cluster.status != "registered"
            or workspace.org_id != cluster.org_id
            or workspace.cluster_id != cluster.id
            or workspace.isolation_mode != "namespace"
            or workspace.namespace_name != expected.namespace
            or member is None
            or member.cluster_id != cluster.id
            or member.namespace != expected.namespace
            or member.generation != expected.generation
            or member.credential_reference_id != "membership:" + expected.generation
            or receipt is None
            or receipt.workspace_id != workspace.id
            or receipt.project_id != binding["project_id"]
            or (
                receipt.binding_digest != "0" * 64
                and receipt.binding_digest != _digest(binding)
            )
            or not isinstance(binding["product_id"], str)
        ):
            raise ValueError()
        return binding
    except (ValueError, KeyError, TypeError):
        raise refusal(
            403,
            "management_binding_unavailable",
            "Original Product workspace binding unavailable",
        ) from None


async def permissions(request, db, workspace, caller):
    binding = await managed_binding(db, workspace)
    if binding is None:
        return None
    admitted = getattr(request.state, "issue_admission", None)
    if admitted is not None:
        # The protected producer rechecks the Product, root human and registered
        # membership on every request; it never trusts an issue body's workspace.
        if admitted.get("workspace_id") != str(workspace.id) or admitted.get(
            "org_id"
        ) != str(workspace.org_id):
            raise refusal(
                403, "product_scope_changed", "Original issue Product scope differs"
            )
        values = MEMBER_PERMISSIONS
    else:
        token = request.headers.get("authorization")
        await product_context(token, binding["product_id"], binding["project_id"])
        try:
            async with httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=settings.adp_vault_timeout_seconds,
            ) as client:
                result = await client.get(
                    trusted_origin(settings.adp_gateway_public_url)
                    + "/auth/credentials/aws/product/"
                    + quote(binding["product_id"], safe="")
                    + "/connections",
                    headers={"Authorization": token},
                )
            if result.status_code != 200 or len(result.content) > 65536:
                raise refusal(
                    403 if result.status_code in {401, 403, 404} else 503,
                    "product_access_unavailable",
                    "Current Product access unavailable",
                )
            rows = result.json()
            if not isinstance(rows, list):
                raise ValueError()
            selected = next(
                (
                    item
                    for item in rows
                    if isinstance(item, dict)
                    and item.get("id") == binding.get("credential_reference_id")
                ),
                None,
            )
            if selected is None:
                raise refusal(
                    403,
                    "product_connection_unavailable",
                    "Current Product connection unavailable",
                )
            values = (
                expand_permissions({Permission.ADMINISTER})
                if selected.get("can_manage") is True
                else MEMBER_PERMISSIONS
            )
        except (httpx.HTTPError, ValueError, TypeError):
            raise refusal(
                503, "product_access_unavailable", "Current Product access unavailable"
            ) from None
    return WorkspaceGrant(
        str(workspace.id), str(workspace.org_id), caller.principal.subject, values
    )
