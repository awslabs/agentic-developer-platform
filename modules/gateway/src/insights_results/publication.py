"""HTTPS ingress for the separate Insights worker's sealed-batch publisher."""

import os
import re

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from src.products.collection_jobs import verify_publication_authority
from src.shared.database import get_db

router = APIRouter(tags=["insights"])
WORKER = "http://insights-worker.adp-insights.svc.cluster.local:8080"
MAX_BATCH_BYTES = 100 * 1024 * 1024 + 8192


@router.post("/internal/v1/stories/publish")
@router.post("/internal/v1/pipelines/publish")
@router.post("/internal/v1/deployments/publish")
@router.post("/internal/v1/jira-snapshots/publish")
async def publish(
    request: Request,
    tenant_id: str,
    job_id: str,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    if os.environ.get("INSIGHTS_ADMISSION_ENABLED") != "true":
        raise HTTPException(403, detail="admission_disabled")
    if not authorization or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", authorization):
        raise HTTPException(401, detail="publication_unauthorized")
    # Check the native job before accepting bytes. The worker checks this same
    # authority again when it admits the batch and before publishing the result.
    scope = await verify_publication_authority(tenant_id, job_id, db, authorization)
    story = request.url.path.endswith("/stories/publish")
    deployment = request.url.path.endswith("/deployments/publish")
    jira = request.url.path.endswith("/jira-snapshots/publish")
    if (
        bool(scope.get("story_history")) != story
        or (scope.get("feed_mode") == "repository.deployments.v1") != deployment
        or bool(scope.get("jira_snapshot")) != jira
    ):
        raise HTTPException(403, detail="publication_unauthorized")
    await db.rollback()
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BATCH_BYTES:
            raise HTTPException(413, detail="sealed_export_too_large")
    path = (
        "/internal/v1/stories/publish"
        if story
        else "/internal/v1/deployments/publish"
        if deployment
        else "/internal/v1/jira-snapshots/publish"
        if jira
        else "/internal/v1/pipelines/publish"
    )
    try:
        # Allow retained-record admission to finish before the collector retries.
        # Stay below its five-minute HTTP wait; authority expiry is unchanged.
        async with httpx.AsyncClient(timeout=httpx.Timeout(240, connect=5), follow_redirects=False) as client:
            async with client.stream(
                "POST",
                WORKER + path,
                params={"tenant_id": tenant_id, "job_id": job_id},
                headers={"Authorization": authorization, "Content-Type": "application/json"},
                content=bytes(body),
            ) as answer:
                payload = bytearray()
                async for chunk in answer.aiter_bytes():
                    payload.extend(chunk)
                    if len(payload) > 65536:
                        raise HTTPException(502, detail="publication_unavailable")
                if answer.status_code not in (200, 401, 403, 409, 422, 429, 503):
                    raise HTTPException(502, detail="publication_unavailable")
                return Response(bytes(payload), status_code=answer.status_code, media_type="application/json", headers={"Cache-Control": "no-store"})
    except httpx.HTTPError:
        raise HTTPException(503, detail="publication_unavailable") from None
