"""Product-authorized DORA reader; credentials and raw records stay private."""

import json
import os
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.insights_results.events import event_access
from src.insights_results.routes import release_authority
from src.shared.database import get_db
from src.shared.schemas.auth import TokenContext

router = APIRouter(tags=["insights"])
FIELDS = {"product_id", "source_connection_id", "source_system", "source_scope", "environment", "start", "end"}
METRICS = {"deployment_frequency", "lead_time_for_changes", "change_failure_rate", "failed_deployment_recovery_time"}


@router.get("/engineering-insights/v2/projects/{project_id}/dora", operation_id="readProductDoraMetrics")
async def read_dora(project_id: str, request: Request, db: AsyncSession = Depends(get_db), actor: TokenContext = Depends(get_current_user)):
    def denied(code, status):
        return Response(
            json.dumps({"error": {"code": code, "message": "DORA metrics unavailable"}}),
            status_code=status,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    params = request.query_params
    try:
        if actor.account_type != "human":
            return denied("access_denied", 403)
        if set(params) != FIELDS or any(len(params.getlist(key)) != 1 for key in params):
            return denied("invalid_query", 422)
        if (
            params["source_system"] not in ("github", "gitlab")
            or not re.fullmatch(r"[1-9][0-9]{0,19}", params["source_scope"])
            or not params["environment"]
            or len(params["environment"]) > 128
        ):
            return denied("invalid_query", 422)
        start, end = [datetime.fromisoformat(params[key].replace("Z", "+00:00")) for key in ("start", "end")]
        if start.tzinfo is None or end.tzinfo is None or not timedelta(0) < end - start <= timedelta(days=30):
            return denied("invalid_query", 422)
        product = params["product_id"]
        selected = {key: params[key] for key in ("source_connection_id", "source_system", "source_scope")}
        scope = {
            "tenant_id": actor.org_id,
            "product_id": product,
            "project_id": project_id,
            "source_connection_id": selected["source_connection_id"],
            "source_scope": selected["source_scope"],
            "dependencies": [selected["source_connection_id"]],
        }
        if not await event_access(db, actor, product, project_id, [scope]):
            return denied("access_denied", 403)
        origin = urlsplit(os.environ.get("INSIGHTS_STORY_TRACE_READ_URL", ""))
        if (
            os.environ.get("INSIGHTS_STORY_TRACE_ENABLED") != "true"
            or origin.scheme != "http"
            or origin.hostname != "insights-worker.adp-insights.svc.cluster.local"
            or origin.port != 8080
            or origin.username
            or origin.password
            or origin.query
            or origin.fragment
        ):
            return denied("feature_disabled", 503)
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            answer = await client.get(
                f"{origin.scheme}://{origin.netloc}/internal/v2/dora",
                params={**dict(params), "tenant_id": actor.org_id, "project_id": project_id},
                headers={"Authorization": request.headers.get("Authorization", "")},
            )
        if answer.status_code != 200:
            code = answer.json().get("detail")
            allowed = {"snapshot_pending", "snapshot_changed", "metric_snapshot_incomplete", "metric_scan_limit", "reader_deadline"}
            return denied(
                code if code in allowed else "service_unavailable",
                answer.status_code if answer.status_code in (401, 403, 409, 422, 429, 503) else 503,
            )
        if len(answer.content) > 2 * 1024 * 1024:
            return denied("metric_scan_limit", 429)
        result = answer.json()
        if (
            result.get("schema_version") != "dora-report/1.0"
            or result.get("product_id") != product
            or result.get("project_id") != project_id
            or result.get("subject_ref") != selected
            or result.get("window") != {"start": params["start"], "end": params["end"]}
            or result.get("environment") != params["environment"]
            or set(result.get("metrics", {})) != METRICS
            or not isinstance(result.get("evidence"), list)
            or any(
                row.get("tenant_id") != actor.org_id
                or row.get("project_id") != project_id
                or row.get("source_connection_id") != selected["source_connection_id"]
                for row in result["evidence"]
            )
        ):
            return denied("invalid_response", 503)
        async with release_authority(db):
            if not await event_access(db, actor, product, project_id, [scope]):
                return denied("access_denied", 403)
            return Response(json.dumps(result), media_type="application/json", headers={"Cache-Control": "no-store"})
    except HTTPException:
        return denied("access_denied", 403)
    except (KeyError, TypeError, ValueError, AttributeError):
        return denied("invalid_query", 422)
    except httpx.HTTPError:
        return denied("service_unavailable", 503)
