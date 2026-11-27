"""Read collection work authority from the existing Product operation journal.

S03's trusted job admission owns creation/renewal of collectConnectorSource
operations. A delegation or worker assertion alone is never a live work lease.
"""

from datetime import UTC

from fastapi import Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.internal.l5_credential_routes import CredentialSessionRequest, L5WorkPermit, WorkAuthorizer
from src.products.insights_policy import policy_allows_feed
from src.products.models import ConnectorCollectionGrant, ProductInsightsPolicy, ProductOperation, ProductSourceBinding
from src.shared.database import get_db
from src.shared.models.base import utcnow


def _aware(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


class CollectionWorkRequest(CredentialSessionRequest):
    cell_id: str
    grant_id: str
    binding_id: str


def get_connector_work_authorizer(db: AsyncSession = Depends(get_db)) -> WorkAuthorizer:
    async def current_work(delegation, requested):
        operation = await db.scalar(
            select(ProductOperation)
            .where(
                ProductOperation.tenant_id == delegation.tenant_id,
                ProductOperation.id == requested.operation_id,
                ProductOperation.operation.in_(("collectConnectorSource", "exportConnectorSource")),
            )
            .execution_options(populate_existing=True)
        )
        if (
            operation is None
            or operation.state != "running"
            or operation.product_id != delegation.product_id
            or operation.project_id != delegation.project_id
            or operation.binding_id != requested.binding_id
            or operation.binding_generation != delegation.binding_generation
            or operation.lease_owner != requested.attempt_id
            or operation.attempt_count != delegation.lease_fence
            or operation.attempt_count < 1
            or operation.lease_until is None
            or min(_aware(operation.expires_at), _aware(operation.lease_until)) <= utcnow()
            or not isinstance(operation.request, dict)
            or operation.request.get("consumer") != delegation.service_id
            or operation.request.get("cell_id") != requested.cell_id
            or operation.request.get("grant_id") != requested.grant_id
            or operation.request.get("delegation_id") != delegation.id
            or operation.request.get("delegation_revision") != requested.delegation_revision
            or operation.request.get("source_ref") != requested.connection_ref.model_dump()
        ):
            raise HTTPException(409, detail={"code": "stale_collection_work"})
        job_id = operation.request.get("job_id")
        job = await db.get(ProductOperation, (delegation.tenant_id, job_id), populate_existing=True) if job_id is not None else None
        if job_id is not None and (job is None or job.product_id != operation.product_id or job.project_id != operation.project_id):
            raise HTTPException(409, detail={"code": "stale_collection_work"})
        policy_revision = job.request.get("insights_policy_revision") if job is not None else None
        if policy_revision is not None:
            policy = await db.get(ProductInsightsPolicy, (delegation.tenant_id, job.product_id, job.project_id), populate_existing=True)
            binding = await db.get(ProductSourceBinding, (delegation.tenant_id, operation.binding_id), populate_existing=True)
            if (
                policy is None
                or not policy.enabled
                or policy.revision != policy_revision
                or binding is None
                or not any(
                    policy_allows_feed(policy.feeds, source)
                    for source in job.request.get("insights_sources", [])
                    if source.get("binding_id") == binding.id and source.get("binding_generation") == binding.generation
                )
            ):
                raise HTTPException(409, detail={"code": "stale_insights_policy"})
        if operation.operation == "exportConnectorSource":
            original_grant = await db.get(
                ConnectorCollectionGrant, (delegation.tenant_id, operation.request.get("collection_grant_id")), populate_existing=True
            )
            if (
                job is None
                or job.operation != "collectConnectorSources"
                or job.state != "succeeded"
                or job.product_id != operation.product_id
                or job.project_id != operation.project_id
                or job.request.get("consumer") != operation.request.get("consumer")
                or job.request.get("cell_id") != operation.request.get("cell_id")
                or operation.id not in job.request.get("export_children", [])
                or not isinstance(job.receipt, dict)
                or not job.receipt.get("batch_id")
                or not job.receipt.get("content_digest")
                or job.receipt.get("items") is None
                or _aware(job.expires_at) <= utcnow()
                or original_grant is None
                or original_grant.purpose != "collection"
                or original_grant.state != "active"
                or _aware(original_grant.expires_at) <= utcnow()
                or original_grant.binding_id != operation.binding_id
            ):
                raise HTTPException(409, detail={"code": "stale_export_work"})
        binding = await db.get(ProductSourceBinding, (delegation.tenant_id, operation.binding_id), populate_existing=True)
        if binding is None or binding.generation != operation.binding_generation:
            raise HTTPException(409, detail={"code": "stale_collection_work"})
        return L5WorkPermit(
            tenant_id=operation.tenant_id,
            product_id=operation.product_id,
            project_id=operation.project_id,
            source_connection_id=delegation.installation_id or delegation.credential_id or delegation.managed_gitlab_product_id,
            operation_id=operation.id,
            attempt_id=operation.lease_owner,
            lease_fence=operation.attempt_count,
            binding_generation=operation.binding_generation,
            expires_at=min(_aware(operation.expires_at), _aware(operation.lease_until)),
        )

    return current_work
