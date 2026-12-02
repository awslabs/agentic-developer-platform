"""Read received Product events and refresh history under current source access."""

import json
import os
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.insights_results.routes import native_delivery_access, release_authority
from src.products.models import ProductSourceBinding
from src.products.routes import scoped_product
from src.products.source_routes import binding_view, connection_access
from src.shared.database import get_db
from src.shared.schemas.auth import TokenContext

router = APIRouter(tags=["insights"])


@router.post("/engineering-insights/v2/projects/{project_id}/datasets/refresh", operation_id="refreshProductInsightsDataset")
async def refresh_dataset(project_id: str, request: Request, db: AsyncSession = Depends(get_db), actor: TokenContext = Depends(get_current_user)):
    """Refresh admitted history using the caller's current source authority."""
    if os.environ.get("INSIGHTS_STORY_TRACE_ENABLED") != "true":
        raise HTTPException(503, detail="feature_disabled")
    if actor.account_type != "human":
        raise HTTPException(403, detail="access_denied")
    params = request.query_params
    if set(params) != {"product_id"} or len(params.getlist("product_id")) != 1 or not params["product_id"]:
        raise HTTPException(422, detail="invalid_query")
    product_id = params["product_id"]
    await scoped_product(db, actor, product_id, project_id)
    origin = urlsplit(os.environ.get("INSIGHTS_STORY_TRACE_READ_URL", ""))
    if origin.scheme != "http" or origin.hostname != "insights-worker.adp-insights.svc.cluster.local" or origin.username or origin.password:
        raise HTTPException(503, detail="feature_disabled")
    try:
        # Building is bounded separately from the final grant checks and pointer
        # publication. Allow those checks to finish within the edge's 60s limit.
        async with httpx.AsyncClient(timeout=httpx.Timeout(55, connect=5), follow_redirects=False) as client:
            answer = await client.post(
                f"{origin.scheme}://{origin.netloc}/internal/v2/datasets/refresh",
                json={"tenant_id": actor.org_id, "product_id": product_id, "project_id": project_id},
                headers={"Authorization": request.headers.get("Authorization", "")},
            )
        if answer.status_code != 200:
            raise HTTPException(answer.status_code if answer.status_code in (401, 403, 409, 422, 429) else 503, detail="refresh_unavailable")
        if len(answer.content) > 8192:
            raise HTTPException(503, detail="invalid_response")
        result = answer.json()
        if result == {"state": "empty"}:
            payload = {"state": "empty", "dataset_version": None, "generation": None}
        elif (
            result.get("schema_version") == "dataset-pointer/2.0"
            and isinstance(result.get("dataset_version"), str)
            and re.fullmatch(r"[0-9a-f]{64}", result["dataset_version"])
            and type(result.get("generation")) is int
            and result["generation"] > 0
        ):
            payload = {"state": "current", "dataset_version": result["dataset_version"], "generation": result["generation"]}
        else:
            raise HTTPException(503, detail="invalid_response")
        return Response(
            json.dumps({"product_id": product_id, "project_id": project_id, **payload}),
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        raise HTTPException(503, detail="refresh_unavailable") from None


async def event_access(db, actor, product_id, project_id, rows):
    await scoped_product(db, actor, product_id, project_id)
    bindings = (
        await db.scalars(
            select(ProductSourceBinding)
            .where(
                ProductSourceBinding.tenant_id == actor.org_id,
                ProductSourceBinding.project_id == project_id,
                ProductSourceBinding.unlinked_at.is_(None),
            )
            .limit(101)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(bindings) > 100:
        return False
    access = {}
    for row in rows:
        if (row.get("tenant_id"), row.get("product_id"), row.get("project_id")) != (actor.org_id, product_id, project_id):
            return False
        for source in set(row["dependencies"]) | {row["source_connection_id"]}:
            scope = row.get("source_scope") if source == row["source_connection_id"] else None
            key = (source, scope)
            if key not in access:
                if source in ("adp.profile", "adp.catalog"):
                    access[key] = True
                elif source in ("adp.delivery", "adp.usage"):
                    access[key] = await native_delivery_access(db, actor, product_id, project_id, source)
                else:
                    access[key] = False
                    for binding in bindings:
                        if (
                            (binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id) == source
                            and (scope is None or binding.native_id == scope)
                            and binding_view(binding, True)["status"] in ("healthy", "degraded", "unverified")
                            and await connection_access(db, actor, binding, refresh=True) is not None
                        ):
                            access[key] = True
                            break
            if not access[key]:
                return False
    return True


@router.get("/engineering-insights/v2/projects/{project_id}/events", operation_id="readProductInsightsEvents")
async def read_events(project_id: str, request: Request, db: AsyncSession = Depends(get_db), actor: TokenContext = Depends(get_current_user)):
    def denied(code, status):
        return Response(
            json.dumps({"error": {"code": code, "message": "Insights events unavailable"}}),
            status_code=status,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    if os.environ.get("INSIGHTS_STORY_TRACE_ENABLED") != "true":
        return denied("feature_disabled", 503)
    params = request.query_params
    try:
        if (
            actor.account_type != "human"
            or not {"product_id", "start", "end"} <= set(params)
            or not set(params) <= {"product_id", "start", "end", "limit", "cursor", "source", "event_type"}
            or any(len(params.getlist(key)) != 1 for key in params)
            or not 1 <= int(params.get("limit", "50")) <= 100
            or len(params.get("cursor", "")) > 1024
        ):
            return denied("invalid_query", 422)
        start, end = (datetime.fromisoformat(params[key].replace("Z", "+00:00")) for key in ("start", "end"))
        if start.tzinfo is None or end.tzinfo is None or not timedelta(0) < end - start <= timedelta(days=30):
            return denied("invalid_query", 422)
        product_id = params["product_id"]
        await scoped_product(db, actor, product_id, project_id)
        origin = urlsplit(os.environ.get("INSIGHTS_STORY_TRACE_READ_URL", ""))
        if origin.scheme != "http" or origin.hostname != "insights-worker.adp-insights.svc.cluster.local" or origin.username or origin.password:
            return denied("feature_disabled", 503)
        target = f"{origin.scheme}://{origin.netloc}/internal/v2/events"
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            answer = await client.get(
                target,
                params={**dict(params), "tenant_id": actor.org_id, "project_id": project_id},
                headers={"Authorization": request.headers.get("Authorization", "")},
            )
        if answer.status_code != 200:
            code = answer.json().get("detail", "service_unavailable")
            return denied(
                code if code in ("event_scan_limit", "stale_cursor", "reader_deadline", "event_snapshot_incomplete") else "access_denied",
                answer.status_code if answer.status_code in (401, 403, 409, 422, 429, 503) else 503,
            )
        if len(answer.content) > 2 * 1024 * 1024:
            return denied("event_scan_limit", 429)
        result = answer.json()
        if (
            result.get("schema_version") != "insights-events/1.0"
            or result.get("product_id") != product_id
            or result.get("project_id") != project_id
            or result.get("window") != {"start": params["start"], "end": params["end"]}
            or not isinstance(result.get("items"), list)
            or len(result["items"]) > int(params.get("limit", "50"))
        ):
            return denied("invalid_response", 503)
        async with release_authority(db):
            facets = [
                {
                    "tenant_id": actor.org_id,
                    "product_id": product_id,
                    "project_id": project_id,
                    "source_connection_id": source,
                    "dependencies": [source],
                }
                for source in result["sources"]
            ]
            if not await event_access(db, actor, product_id, project_id, result["items"] + facets):
                return denied("access_denied", 403)
            return Response(json.dumps(result), media_type="application/json", headers={"Cache-Control": "no-store"})
    except HTTPException:
        return denied("access_denied", 403)
    except (ValueError, TypeError, KeyError):
        return denied("invalid_query", 422)
    except httpx.HTTPError:
        return denied("service_unavailable", 503)
