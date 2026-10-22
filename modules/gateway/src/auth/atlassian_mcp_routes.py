"""User-visible deployment readiness for the separate Atlassian MCP connection."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from src.auth.connections_routes import _human_caller
from src.auth.middleware import get_current_user_context
from src.shared.database import get_db
from src.shared.identity.oauth_setup import get_oauth_setup
from src.shared.identity.oauth_setup_store import read_tenant_policy_observation

router = APIRouter(prefix="/auth/connections/atlassian-mcp", tags=["connections"])


@router.get("/status")
async def atlassian_mcp_status(
    caller=Depends(get_current_user_context),
    db: AsyncSession = Depends(get_db),
    setup=Depends(get_oauth_setup),
):
    await _human_caller(caller, db)
    try:
        policy_result = await read_tenant_policy_observation(db, setup_key="atlassian-mcp", tenant_id=caller.org_id, now=datetime.now(UTC))
        return await run_in_threadpool(setup.atlassian_mcp_status, policy_result=policy_result)
    except Exception:
        return {"status": "unavailable", "owner": "platform_admin", "action": "Ask a platform administrator to check deployment setup."}
