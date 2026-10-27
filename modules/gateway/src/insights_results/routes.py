"""Authenticated gateway route for the Insights-owned business-context view."""

import json
import os
import re

import boto3
from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from contracts.insights import results
from src.auth.dependencies import get_current_user
from src.products.models import Product, ProductProjectBinding, Project
from src.shared.config import get_settings
from src.shared.database import get_db
from src.shared.identity.product_scope import product_member, product_visibility_scope
from src.shared.schemas.auth import TokenContext

router = APIRouter(tags=["insights"])
SNAPSHOT_LIMIT = 2 * 1024 * 1024
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,255}\Z")


def read_snapshot(tenant_id: str, project_id: str) -> dict | None:
    bucket = os.environ.get("BG_INSIGHTS_RESULTS_BUCKET", "")
    if not bucket:
        return None
    if not IDENTIFIER.fullmatch(tenant_id) or not IDENTIFIER.fullmatch(project_id):
        raise results.ReadError(409, "projection_incomplete")
    key = f"results/v1/{tenant_id}/{project_id}/published.json"
    try:
        response = boto3.client("s3").get_object(Bucket=bucket, Key=key)
        body = response["Body"].read(SNAPSHOT_LIMIT + 1)
        if len(body) > SNAPSHOT_LIMIT:
            raise results.ReadError(409, "projection_incomplete")
        snapshot = json.loads(body)
        if not isinstance(snapshot, dict):
            raise ValueError("invalid published snapshot")
        return snapshot
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise results.ReadError(409, "projection_incomplete") from None
    except (ValueError, UnicodeError):
        raise results.ReadError(409, "projection_incomplete") from None


@router.get("/engineering-insights/v1/projects/{project_id}/results", operation_id="readBusinessContextResults")
async def read_business_context_results(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    member = await product_member(
        db,
        user_id=actor.user_id,
        org_id=actor.org_id,
        username=actor.cognito_username,
        account_type=actor.account_type,
        is_platform_admin=actor.is_admin,
    )
    allowed = set()
    if member is not None:
        rows = await db.scalars(
            select(Project.id)
            .outerjoin(
                ProductProjectBinding,
                and_(
                    Project.tenant_id == ProductProjectBinding.tenant_id,
                    Project.id == ProductProjectBinding.project_id,
                    ProductProjectBinding.valid_to.is_(None),
                ),
            )
            .outerjoin(Product, and_(Product.tenant_id == ProductProjectBinding.tenant_id, Product.id == ProductProjectBinding.product_id))
            .where(
                Project.tenant_id == actor.org_id,
                Project.archived_at.is_(None),
                or_(
                    and_(ProductProjectBinding.id.is_(None), Project.owner_user_id == member.id),
                    and_(Product.archived_at.is_(None), product_visibility_scope(member, actor.org_id, is_platform_admin=actor.is_admin)),
                ),
            )
            .limit(1001)
        )
        allowed = set(rows.all())
    if len(allowed) > 1000:
        allowed.clear()
    reader = results.ResultsReader(
        read_snapshot,
        lambda tenant, project, viewer: tenant == actor.org_id and viewer == actor.user_id and project in allowed,
        get_settings().token_secret_key,
    )
    adapter = results.ResultsApp(reader, lambda environ: (actor.org_id, actor.user_id))
    status = []
    headers = []

    def start_response(value, extra):
        status.append(value)
        headers.extend(extra)

    body = await run_in_threadpool(
        lambda: b"".join(
            adapter({"PATH_INFO": request.url.path, "QUERY_STRING": request.url.query, "REQUEST_METHOD": request.method}, start_response)
        )
    )
    return Response(content=body, status_code=int(status[0].split(" ", 1)[0]), headers=dict(headers))
