"""Atomic canonical publication of a previously validated external target."""

import hashlib
import json
import uuid

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.product_aws_session import refusal
from app.models.cloud_account import CloudAccount
from app.models.cluster import Cluster
from app.models.cluster_registration_request import ClusterRegistrationRequest
from app.models.credential import MAX_ADP_REFERENCE_COUNT
from app.models.event import Event
from app.models.organization import Organization
from app.models.organization_grant import (
    ORGANIZATION_ADMINISTER,
    OrganizationGrantRecord,
)
from app.models.workspace import Workspace
from app.models.workspace_grant import WorkspaceGrantRecord
from app.models.workspace_grant_change import WorkspaceGrantChange


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _conflict():
    return refusal(
        409,
        "registration_conflict",
        "Existing target binding conflicts with this request",
    )


def _account_references(account):
    try:
        references = json.loads(account.adp_credential_ids_json or "[]")
    except ValueError:
        raise _conflict() from None
    if not isinstance(references, list) or any(
        not isinstance(reference, str) for reference in references
    ):
        raise _conflict()
    return references


async def pinned_registration_request(db: AsyncSession, org_id: uuid.UUID, body):
    """Pin an omitted Base project to the first operation's authorized choice.

    The caller must pass the registration authority check first. The writer still
    rechecks the digest under its organization and cluster locks at commit.
    """
    try:
        receipt = await db.get(ClusterRegistrationRequest, (org_id, body.operation_id))
    except SQLAlchemyError:
        raise refusal(
            503, "registration_unavailable", "Request receipt is unavailable"
        ) from None
    if receipt is None:
        return body
    if body.project_id is not None and body.project_id != receipt.project_id:
        raise _conflict()
    pinned = body.model_copy(update={"project_id": receipt.project_id})
    request_data = pinned.model_dump(mode="json", exclude={"operation_id"})
    if _digest(request_data) != receipt.request_digest:
        raise _conflict()
    return pinned


async def commit_existing_cluster(
    db: AsyncSession,
    org_id: uuid.UUID,
    caller,
    body,
    project_id: str,
    connection: dict,
    target: dict,
):
    try:
        return await _commit_existing_cluster(
            db, org_id, caller, body, project_id, connection, target
        )
    except IntegrityError:
        raise _conflict() from None
    except SQLAlchemyError:
        raise refusal(
            503, "registration_unavailable", "Canonical registration is unavailable"
        ) from None


async def _commit_existing_cluster(
    db: AsyncSession,
    org_id: uuid.UUID,
    caller,
    body,
    project_id: str,
    connection: dict,
    target: dict,
):
    """Publish only after the caller, credential, target and execution path pass validation.

    The caller owns the transaction: it must not invoke this function before
    runtime readiness has been checked. No session credentials are accepted here.
    """
    if caller.principal.account_type != "human" or not caller.source_org_id:
        raise refusal(
            403,
            "registration_authority_denied",
            "Human registration authority is required",
        )
    actor = caller.principal.subject
    source_org_id = caller.source_org_id
    request_data = body.model_dump(mode="json", exclude={"operation_id"})
    request_data["project_id"] = project_id
    request_digest = _digest(request_data)
    binding = {
        **request_data,
        "role_arn": connection["scopes"]["role_arn"],
        "cluster_arn": target["cluster_arn"],
        "endpoint": target["endpoint"],
        "namespace_uid": target["namespace_uid"],
        "cluster_created_at": target["cluster_created_at"],
        "schema_version": 1,
    }
    binding_digest = _digest(binding)
    credential_id = str(body.credential_reference_id)

    async with db.begin():
        if db.bind.dialect.name == "postgresql":
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:binding, 0))"),
                {"binding": "superplane-bootstrap:" + source_org_id},
            )
        organization = await db.scalar(
            select(Organization)
            .where(
                Organization.id == org_id,
                Organization.adp_org_id == source_org_id,
            )
            .with_for_update()
        )
        if organization is None:
            raise refusal(
                403,
                "registration_authority_denied",
                "Organization binding is unavailable",
            )
        authority = await db.scalar(
            select(OrganizationGrantRecord)
            .where(
                OrganizationGrantRecord.org_id == org_id,
                OrganizationGrantRecord.principal == actor,
                OrganizationGrantRecord.principal_type == "human",
                OrganizationGrantRecord.revoked_at.is_(None),
            )
            .with_for_update()
        )
        if (
            authority is None
            or ORGANIZATION_ADMINISTER not in authority.permission_values()
        ):
            raise refusal(
                403,
                "registration_authority_denied",
                "Current organization administrator required",
            )

        if db.bind.dialect.name == "postgresql":
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:binding, 0))"),
                {"binding": "superplane-cluster:" + target["cluster_arn"]},
            )
        previous = await db.get(ClusterRegistrationRequest, (org_id, body.operation_id))
        if previous and (
            previous.request_digest != request_digest
            or previous.binding_digest != binding_digest
        ):
            raise _conflict()
        clusters = (
            await db.scalars(
                select(Cluster)
                .where(Cluster.eks_cluster_arn == target["cluster_arn"])
                .with_for_update()
            )
        ).all()
        if len(clusters) > 1:
            raise _conflict()
        cluster = clusters[0] if clusters else None
        created = cluster is None
        if cluster:
            workspace = await db.scalar(
                select(Workspace)
                .where(
                    Workspace.id == cluster.workspace_id,
                    Workspace.org_id == org_id,
                    Workspace.cluster_id == cluster.id,
                )
                .with_for_update()
            )
            account = (
                await db.scalar(
                    select(CloudAccount)
                    .where(
                        CloudAccount.id == workspace.aws_account_id,
                        CloudAccount.org_id == org_id,
                        CloudAccount.provider == "aws",
                        CloudAccount.account_identifier == body.aws_account_id,
                    )
                    .with_for_update()
                )
                if workspace is not None
                else None
            )
            metadata = cluster.actual_state_json
            external = (
                metadata.get("external_registration")
                if isinstance(metadata, dict)
                else None
            )
            if (
                cluster.org_id != org_id
                or workspace is None
                or account is None
                or account.status not in {"Active", "registered"}
                or (
                    account.cross_account_role_arn
                    and account.cross_account_role_arn != binding["role_arn"]
                )
                or cluster.name != body.cluster_name
                or cluster.cloud_provider != "aws"
                or cluster.cluster_type != "eks"
                or cluster.endpoint != target["endpoint"]
                or workspace.name != body.name
                or workspace.namespace_name != body.namespace
                or workspace.isolation_mode != "dedicated"
                or workspace.is_default
                or workspace.operation_request_json
                != json.dumps(binding, sort_keys=True)
                or not isinstance(external, dict)
                or external.get("binding_digest") != binding_digest
                or external.get("namespace_uid") != target["namespace_uid"]
                or external.get("cluster_created_at") != target["cluster_created_at"]
                or cluster.status != "registered"
                or workspace.status != "registered"
            ):
                raise _conflict()
            if credential_id not in _account_references(account):
                raise _conflict()
            grant = await db.scalar(
                select(WorkspaceGrantRecord)
                .where(
                    WorkspaceGrantRecord.workspace_id == workspace.id,
                    WorkspaceGrantRecord.org_id == org_id,
                    WorkspaceGrantRecord.principal == actor,
                    WorkspaceGrantRecord.principal_type == "human",
                    WorkspaceGrantRecord.revoked_at.is_(None),
                )
                .with_for_update()
            )
            if grant is None or "workspace:administer" not in grant.permission_values():
                raise refusal(
                    403,
                    "workspace_access_denied",
                    "Active workspace administrator grant required",
                )
            if previous and previous.workspace_id != workspace.id:
                raise _conflict()
        elif previous:
            raise _conflict()
        else:
            if await db.scalar(
                select(Cluster.id).where(
                    Cluster.org_id == org_id, Cluster.name == body.cluster_name
                )
            ):
                raise _conflict()
            if await db.scalar(
                select(Workspace.id).where(
                    Workspace.org_id == org_id, Workspace.name == body.name
                )
            ):
                raise _conflict()
            account = await db.scalar(
                select(CloudAccount)
                .where(
                    CloudAccount.org_id == org_id,
                    CloudAccount.account_identifier == body.aws_account_id,
                )
                .with_for_update()
            )
            if account is None:
                account = CloudAccount(
                    org_id=org_id,
                    provider="aws",
                    account_identifier=body.aws_account_id,
                    friendly_name=body.aws_account_id,
                    provisioning_mode="customer_onboarded",
                    status="registered",
                    adp_credential_ids_json=json.dumps([credential_id]),
                )
                db.add(account)
                await db.flush()
            elif (
                account.provider != "aws"
                or account.status not in {"Active", "registered"}
                or (
                    account.cross_account_role_arn
                    and account.cross_account_role_arn != binding["role_arn"]
                )
            ):
                raise _conflict()
            else:
                references = _account_references(account)
                if credential_id not in references:
                    if len(references) >= MAX_ADP_REFERENCE_COUNT:
                        raise _conflict()
                    account.adp_credential_ids_json = json.dumps(
                        [*references, credential_id]
                    )
            workspace = Workspace(
                org_id=org_id,
                name=body.name,
                operation_id=body.operation_id,
                operation_request_json=json.dumps(binding, sort_keys=True),
                isolation_mode="dedicated",
                aws_account_id=account.id,
                namespace_name=body.namespace,
                status="registered",
            )
            db.add(workspace)
            await db.flush()
            cluster = Cluster(
                org_id=org_id,
                workspace_id=workspace.id,
                name=body.cluster_name,
                cloud_provider="aws",
                cluster_type="eks",
                eks_cluster_arn=target["cluster_arn"],
                endpoint=target["endpoint"],
                status="registered",
                actual_state_json={
                    "external_registration": {
                        "binding_digest": binding_digest,
                        "namespace_uid": target["namespace_uid"],
                        "cluster_created_at": target["cluster_created_at"],
                    }
                },
            )
            db.add(cluster)
            await db.flush()
            workspace.cluster_id = cluster.id
            grant = WorkspaceGrantRecord(
                workspace_id=workspace.id,
                org_id=org_id,
                principal=actor,
                principal_type="human",
                permissions="workspace:administer",
                revision=1,
            )
            db.add(grant)
            await db.flush()
            event = Event(
                org_id=org_id,
                principal=actor,
                outcome="allowed",
                action="registered",
                resource_type="workspace",
                resource_id=workspace.id,
                event_type="existing_cluster_registration",
                details_json=json.dumps(
                    {
                        "operation_id": str(body.operation_id),
                        "workspace_id": str(workspace.id),
                        "cluster_arn": target["cluster_arn"],
                    },
                    sort_keys=True,
                ),
            )
            db.add(event)
            await db.flush()
            grant_event = Event(
                org_id=org_id,
                principal=actor,
                outcome="allowed",
                action="assigned",
                resource_type="workspace_grant",
                resource_id=grant.id,
                event_type="workspace_access",
                details_json=json.dumps(
                    {
                        "workspace_id": str(workspace.id),
                        "request_id": str(body.operation_id),
                        "target": actor,
                        "after": ["workspace:administer"],
                        "revision": 1,
                    },
                    sort_keys=True,
                ),
            )
            db.add(grant_event)
            await db.flush()
            db.add(
                WorkspaceGrantChange(
                    workspace_id=workspace.id,
                    request_id=body.operation_id,
                    grant_id=grant.id,
                    event_id=grant_event.id,
                    revision=1,
                    fingerprint=_digest(
                        {"actor": actor, "workspace_id": str(workspace.id)}
                    ),
                )
            )

        if previous is None:
            db.add(
                ClusterRegistrationRequest(
                    org_id=org_id,
                    operation_id=body.operation_id,
                    workspace_id=workspace.id,
                    request_digest=request_digest,
                    binding_digest=binding_digest,
                    project_id=project_id,
                    actor=actor,
                )
            )
        await db.flush()
    return {
        "workspace_id": workspace.id,
        "cluster_id": cluster.id,
        "aws_account_id": workspace.aws_account_id,
        "created": created,
    }
