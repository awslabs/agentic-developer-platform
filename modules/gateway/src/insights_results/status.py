"""Read Product feed state from current policy, bindings and collection receipts."""

import json
import os
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.products.insights_policy import LEGACY_MODES, SOURCE_MODES, SUPPORTED_FEEDS, NativeFeedSelection
from src.products.models import ProductInsightsPolicy, ProductOperation, ProductSourceBinding
from src.products.routes import scoped_product
from src.products.source_routes import binding_view, collection_connection_access
from src.shared.database import get_db
from src.shared.schemas.auth import TokenContext

router = APIRouter(tags=["insights"])


def timestamp(value):
    return value.isoformat() if value is not None else None


def feed_status(selection, binding, job, *, enabled, authorized, interval_seconds, now):
    provider = selection["feed"]
    mode = selection.get("mode") or LEGACY_MODES.get(provider) or "unknown"
    request = job.request if job is not None and isinstance(job.request, dict) else {}
    receipt = job.receipt if job is not None and isinstance(job.receipt, dict) else {}
    published = request.get("published_version") if isinstance(request.get("published_version"), str) else None
    publication_required = bool(
        request.get("pipeline_publication_required") or request.get("story_publication_required") or request.get("jira_publication_required")
    )
    complete = receipt.get("continuation_cursor") is None
    attempted = request.get("attempt_started_at") or timestamp(job.created_at) if job is not None else None
    collected = job is not None and job.state == "succeeded"
    collected_at = timestamp(job.completed_at) if collected else None
    window_end = None
    if collected:
        created_at = job.created_at.replace(tzinfo=job.created_at.tzinfo or UTC)
        try:
            cursor = json.loads(request.get("continuation_cursor") or "{}")
            window_end = datetime.fromisoformat(cursor.get("until", created_at.isoformat()))
            if window_end.tzinfo is None or window_end > created_at:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(409, detail={"code": "invalid_collection_window"}) from None
    watermark = timestamp(window_end)

    if not enabled:
        state, action, error = "disabled", "Enable Insights collection in the Product policy.", None
    elif provider == "adp" and mode in ("adp.delivery", "adp.usage"):
        state, action, error = (
            "enabled",
            "Native collection is enabled. Inspect admitted activity in Deliveries or Events; freshness is not reported here.",
            None,
        )
    elif mode not in SOURCE_MODES.get(provider, ()):
        state, action, error = "unsupported", "Select a supported source and feed mode.", "unsupported_feed"
    elif binding is None:
        state, action, error = "not_configured", "Connect the source to this Product project.", "missing_connection"
    elif not authorized:
        state, action, error = "authorization_required", "Reconnect the source and verify Product access.", "source_authorization_required"
    elif job is not None and job.state in ("failed", "cancelled"):
        state, action, error = "unavailable", "Inspect the failed collection job and retry it.", "collection_failed"
    elif job is not None and not complete:
        state, action, error = "backfilling", "Continue collection from its saved cursor.", None
    elif collected and publication_required and not published:
        state, action, error = "publication_pending", "Check publication of the collected batch.", None
    elif collected and now - window_end > timedelta(seconds=2 * interval_seconds):
        state, action, error = "delayed", "Check the collector schedule and retry the feed.", None
    elif collected:
        state, action, error = "current", "No action needed.", None
    elif job is not None and job.state in ("running", "pending"):
        state, action, error = "backfilling", "Wait for collection to finish.", None
    else:
        state, action, error = "delayed", "Start collection for this feed.", None

    return {
        "feed": provider,
        "mode": mode,
        "binding_id": binding.id if binding is not None and authorized else None,
        "source_connection_id": (binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id)
        if binding is not None and authorized
        else mode
        if provider == "adp"
        else None,
        "connection_state": binding_view(binding, True)["status"]
        if binding is not None and authorized
        else "unknown"
        if not enabled
        else "native"
        if provider == "adp"
        else "not_configured",
        "state": state,
        "last_attempt_at": attempted if authorized else None,
        "collected_at": collected_at if authorized else None,
        "collected_watermark": watermark if authorized else None,
        "admitted_at": None,
        "admitted_watermark": watermark if published and authorized else None,
        "published_at": None,
        "published_watermark": watermark if published and authorized else None,
        "published_version": published if authorized else None,
        "history_coverage": (
            "partial"
            if authorized and not complete and collected
            else "complete"
            if authorized and published and mode == "repository.story_history.v1"
            else "unknown"
        ),
        "next_retry_at": timestamp(job.retry_at) if job is not None and authorized else None,
        "error": error,
        "owner_action": action,
    }


@router.get("/engineering-insights/v2/projects/{project_id}/sources/status", operation_id="readProductInsightsSourceStatus")
async def read_source_status(
    project_id: str,
    product_id: str,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    if actor.account_type != "human":
        raise HTTPException(404, detail={"code": "not_found"})
    await scoped_product(db, actor, product_id, project_id)
    response.headers["Cache-Control"] = "no-store"
    if os.environ.get("INSIGHTS_STORY_TRACE_ENABLED") != "true":
        return {"schema_version": "insights-sources-status/1.0", "product_id": product_id, "project_id": project_id, "enabled": False, "sources": []}

    policy = await db.get(ProductInsightsPolicy, (actor.org_id, product_id, project_id), populate_existing=True)
    selections = policy.feeds if policy is not None else []
    if not isinstance(selections, list) or len(selections) > 20:
        raise HTTPException(503, detail={"code": "status_unavailable"})
    rows = []
    now = datetime.now(UTC)
    if policy is None or not policy.enabled:
        return {
            "schema_version": "insights-sources-status/1.0",
            "product_id": product_id,
            "project_id": project_id,
            "enabled": False,
            "sources": [
                feed_status(selection, None, None, enabled=False, authorized=False, interval_seconds=600, now=now) for selection in selections
            ],
        }
    for selection in selections:
        if isinstance(selection, dict) and selection.get("feed") == "adp":
            try:
                NativeFeedSelection.model_validate(selection)
            except ValidationError:
                raise HTTPException(503, detail={"code": "status_unavailable"}) from None
            # Native exports have no repository binding or collector job. Policy
            # enablement is known; do not invent an admission/freshness receipt.
            rows.append(feed_status(selection, None, None, enabled=True, authorized=True,
                                    interval_seconds=policy.interval_seconds, now=now))
            continue
        if (
            not isinstance(selection, dict)
            or not isinstance(selection.get("feed"), str)
            or len(selection["feed"]) > 64
            or not isinstance(selection.get("binding_id"), str)
        ):
            raise HTTPException(503, detail={"code": "status_unavailable"})
        binding = await db.get(ProductSourceBinding, (actor.org_id, selection["binding_id"]), populate_existing=True)
        if binding is not None and (
            binding.project_id != project_id
            or binding.unlinked_at is not None
            or binding.provider != selection["feed"]
            or binding.generation != selection.get("binding_generation")
            or binding.kind != SUPPORTED_FEEDS.get(selection["feed"])
        ):
            binding = None
        authorized = (
            binding is not None
            and binding_view(binding, True)["status"] == "healthy"
            and selection["feed"] in SOURCE_MODES
            and (await collection_connection_access(db, actor, binding, product_id) is not None)
        )
        job = None
        if authorized:
            job = await db.scalar(
                select(ProductOperation)
                .where(
                    ProductOperation.tenant_id == actor.org_id,
                    ProductOperation.product_id == product_id,
                    ProductOperation.project_id == project_id,
                    ProductOperation.operation == "collectConnectorSources",
                    ProductOperation.request["insights_admission"]["binding_id"].as_string() == binding.id,
                    ProductOperation.request["insights_admission"]["binding_generation"].as_integer() == binding.generation,
                    ProductOperation.request["insights_admission"]["mode"].as_string() == selection.get("mode", LEGACY_MODES[selection["feed"]]),
                )
                .order_by(ProductOperation.created_at.desc())
                .limit(1)
            )
        rows.append(
            feed_status(
                selection,
                binding,
                job,
                enabled=bool(policy and policy.enabled),
                authorized=authorized,
                interval_seconds=policy.interval_seconds if policy else 600,
                now=now,
            )
        )
    return {
        "schema_version": "insights-sources-status/1.0",
        "product_id": product_id,
        "project_id": project_id,
        "enabled": bool(policy and policy.enabled),
        "sources": rows,
    }
