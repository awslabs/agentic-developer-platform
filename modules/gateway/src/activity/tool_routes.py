"""User-owned and permission-checked organization tool activity."""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from src.activity.tool_calls import ToolActivityPage, ToolActivityService, ToolOutcome
from src.admin.access_control import AccessControl
from src.admin.config import Permission
from src.auth.dependencies import get_current_user
from src.shared.database import get_db
from src.shared.identity import resolve_canonical_user_id
from src.shared.schemas.auth import TokenContext

router = APIRouter()


def tool_activity_service():
    return ToolActivityService()


def tool_activity_filters(
    since: date | None = None,
    until: date | None = None,
    tool: Annotated[str | None, Query(pattern=r"^[a-z][a-z0-9_]{0,63}\.[a-z][a-z0-9_]{0,63}$")] = None,
    run_id: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    outcome: ToolOutcome | None = None,
    page_size: Annotated[int, Query(ge=1, le=100)] = 30,
    last_key: Annotated[str | None, Query(max_length=4096)] = None,
):
    until = until or datetime.now(UTC).date()
    since = since or until - timedelta(days=6)
    if since > until:
        raise HTTPException(400, "Start date must not be after end date")
    return dict(since=since, until=until, tool=tool, run_id=run_id, outcome=outcome, page_size=page_size, last_key=last_key)


async def read_tool_activity(service, *, tenant_id, user_id, filters):
    if not tenant_id:
        raise HTTPException(403, "An authorized organization is required")
    try:
        return await run_in_threadpool(service.query_tool_calls, tenant_id=tenant_id, user_id=user_id, **filters)
    except ValueError:
        raise HTTPException(400, "Activity cursor or date range is invalid") from None
    except (ClientError, BotoCoreError):
        raise HTTPException(503, "Tool activity is temporarily unavailable") from None


@router.get("/me/tool-calls", response_model=ToolActivityPage)
async def my_tool_calls(
    response: Response,
    current_user: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    service: Annotated[ToolActivityService, Depends(tool_activity_service)],
    filters: Annotated[dict, Depends(tool_activity_filters)],
):
    response.headers["Cache-Control"] = "no-store"
    owner = await resolve_canonical_user_id(db, current_user.user_id, org_id=current_user.org_id)
    if not owner:
        raise HTTPException(403, "An authenticated user is required")
    return await read_tool_activity(service, tenant_id=current_user.org_id, user_id=owner, filters=filters)


@router.get("/admin/tool-calls", response_model=ToolActivityPage)
async def organization_tool_calls(
    response: Response,
    current_user: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    service: Annotated[ToolActivityService, Depends(tool_activity_service)],
    filters: Annotated[dict, Depends(tool_activity_filters)],
):
    response.headers["Cache-Control"] = "no-store"
    # This view always follows the selected organization, including for platform
    # admins. A query-string tenant/user cannot widen the authenticated scope.
    await AccessControl(db).check_permission(current_user, Permission.ACTIVITY_READ_ALL, target_org_id=current_user.org_id)
    return await read_tool_activity(service, tenant_id=current_user.org_id, user_id=None, filters=filters)
