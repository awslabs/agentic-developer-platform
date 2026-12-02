"""Immutable owner-scoped artifact uploads for L5 producers of ordinary Tasks."""

from hashlib import sha256
from uuid import UUID

from starlette.concurrency import run_in_threadpool

from src.l5_continuation_context import aware


def artifact_id(job, kind, content):
    raw = sha256((job.tenant_id + ":" + job.id + ":" + kind + ":" + sha256(content).hexdigest()).encode()).digest()[:16]
    return "art_" + str(UUID(bytes=raw, version=4))


async def upload(job, kind, content, content_type, *, artifacts=None):
    from src.tasks.artifacts import check_content, check_upload_metadata, storage_key
    from src.tasks.events import format_timestamp
    from src.tasks.read_store import ArtifactRecord
    from src.tasks.routes import get_store

    body = {"schema_version": "1.0", "content_type": content_type, "content_sha256": sha256(content).hexdigest(), "content_length": len(content)}
    check_upload_metadata(body)
    check_content(body, content)
    owner = "human:" + job.actor_id
    key = artifact_id(job, kind, content)
    record = ArtifactRecord(
        artifact_id=key,
        version=1,
        tenant_id=job.tenant_id,
        owner_principal_id=owner,
        content_type=content_type,
        content_sha256=body["content_sha256"],
        content_length=len(content),
        created_at=format_timestamp(aware(job.created_at)),
        expires_at=format_timestamp(aware(job.expires_at)),
        task_id=None,
        storage_key=storage_key(tenant_id=job.tenant_id, principal_id=owner, artifact_id=key, version=1),
    )
    stored = await run_in_threadpool((artifacts or get_store()).put_artifact, record=record, content=content)
    return stored.artifact_id
