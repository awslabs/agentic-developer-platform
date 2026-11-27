"""Export only the existing short-lived namespace credential to its provisioner."""

from datetime import UTC, datetime
from types import SimpleNamespace

import yaml
from sqlalchemy import select

from app.adapters.product_aws_session import refusal
from app.config import settings
from app.models.cloud_account import CloudAccount
from app.models.cluster_membership import ClusterMembership
from app.models.cluster_registration_request import ClusterRegistrationRequest
from app.models.membership_credential import MembershipCredential
from app.models.organization import Organization
from app.schemas.workspace import KubeconfigResponse


async def kubeconfig(db, workspace):
    from harness_jobs.identity import OperationRefused
    from superplane_contracts.registered_profiles import binding_for_registered_target
    from superplane_executor.workspace import Workspace as KubernetesWorkspace
    from app.services.management_registration import installed

    cluster, authority = await installed(
        db, workspace.org_id, workspace.shared_cluster_id
    )
    member = await db.scalar(
        select(ClusterMembership).where(
            ClusterMembership.workspace_id == workspace.id,
            ClusterMembership.org_id == workspace.org_id,
            ClusterMembership.state == "active",
        )
    )
    receipt = await db.get(
        ClusterRegistrationRequest, (workspace.org_id, workspace.operation_id)
    )
    account = await db.get(CloudAccount, workspace.aws_account_id)
    organization = await db.get(Organization, workspace.org_id)
    try:
        binding_for_registered_target(
            workspace, cluster, account, organization, member, receipt
        )
    except ValueError:
        raise refusal(
            409,
            "namespace_registration_changed",
            "Registered namespace is not ready for access",
        ) from None
    credential = await db.scalar(
        select(MembershipCredential).where(
            MembershipCredential.membership_id == member.id,
            MembershipCredential.scope == "mutator",
            MembershipCredential.namespace_uid == member.namespace_uid,
            MembershipCredential.state == "active",
            MembershipCredential.expires_at > datetime.now(UTC),
            MembershipCredential.observed_at.is_not(None),
        )
    )
    if credential is None:
        raise refusal(
            503,
            "namespace_credential_unavailable",
            "Namespace credential renewal is pending",
        )
    expiry = credential.expires_at
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    metadata = {
        "org_id": str(workspace.org_id),
        "workspace_id": str(workspace.id),
        "cluster_id": str(cluster.id),
        "cluster_arn": cluster.eks_cluster_arn,
        "generation": member.generation,
        "namespace": member.namespace,
        "namespace_uid": member.namespace_uid,
        "service_account_uid": credential.service_account_uid,
        "revision": credential.revision,
        "expires_at": expiry.isoformat(),
        "scope": "mutator",
    }
    target = {
        "cluster_id": str(cluster.id),
        "cluster_arn": cluster.eks_cluster_arn,
        "namespace": member.namespace,
        "endpoint": cluster.endpoint,
        "membership_credential": metadata,
        "platform_eligible": True,
    }
    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                workspace_id=str(workspace.id), org_id=str(workspace.org_id)
            )
        )
    )
    try:
        client = KubernetesWorkspace(
            getattr(settings, "superplane_workspace_credentials_dir", ""),
            cluster.endpoint,
        )
        token, _ = client.credentials(operation, target)
    except (ValueError, OperationRefused):
        raise refusal(
            503,
            "namespace_credential_unavailable",
            "Current namespace credential projection is pending",
        ) from None
    # Rebuild from verified target metadata and the scoped token. Never export a
    # filesystem path, exec plugin, issuer identity or another member's context.
    name = cluster.eks_cluster_arn
    value = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": name,
        "clusters": [
            {
                "name": name,
                "cluster": {
                    "server": cluster.endpoint,
                    "certificate-authority-data": authority.document["target"][
                        "certificate_authority_data"
                    ],
                },
            }
        ],
        "contexts": [
            {
                "name": name,
                "context": {
                    "cluster": name,
                    "user": "workspace",
                    "namespace": member.namespace,
                },
            }
        ],
        "users": [{"name": "workspace", "user": {"token": token}}],
        "extensions": [{"name": "superplane.aws-e/membership", "extension": metadata}],
    }
    return KubeconfigResponse(kubeconfig=yaml.safe_dump(value), expires_at=expiry)
