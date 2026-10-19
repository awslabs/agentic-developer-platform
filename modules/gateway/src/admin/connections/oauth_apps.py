"""Platform-admin registration of reusable provider apps for personal consent."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from src.admin.audit import write_admin_audit
from src.admin.audit_operation import mark_admin_effects
from src.admin.connections.routes import _app_lifecycle_lock, _SecretSafeRoute
from src.auth.dependencies import get_current_user
from src.shared.database import get_db
from src.shared.identity.oauth_setup import get_oauth_setup

router = APIRouter(prefix="/admin/connections/oauth", tags=["connections"], route_class=_SecretSafeRoute)


class RegisterOAuthApp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=1, max_length=1024, pattern=r"^[\x21-\x7e]+$")
    client_secret: SecretStr = Field(min_length=1, max_length=4096)


class CreateSlackApp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    configuration_token: SecretStr = Field(min_length=1, max_length=4096)


def require_app_admin(caller=Depends(get_current_user)):
    if not caller.is_admin or caller.account_type != "human":
        raise HTTPException(403, detail="Platform administrator privileges required")
    return caller


@router.post("/slack/app/automate", dependencies=[Depends(_app_lifecycle_lock)])
async def automate_slack_app(
    body: CreateSlackApp,
    caller=Depends(require_app_admin),
    db: AsyncSession = Depends(get_db),
    setup=Depends(get_oauth_setup),
):
    try:
        result = await run_in_threadpool(setup.automate_slack, body.configuration_token.get_secret_value(), before_effects=mark_admin_effects)
        await write_admin_audit(
            db, actor=caller, action="connection_automate_slack_app", target_type="oauth_app", target_id="slack", org_id="platform"
        )
        return result
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            503, detail={"error": "oauth_setup_unavailable", "message": "Slack setup did not finish. Refresh its status before resuming."}
        ) from None


@router.get("/{provider}/app")
async def app_status(provider: str, caller=Depends(require_app_admin), setup=Depends(get_oauth_setup)):
    try:
        return await run_in_threadpool(setup.status, provider, admin=True)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            503, detail={"error": "oauth_setup_unavailable", "message": "App setup could not be checked. Refresh before making changes."}
        ) from None


@router.post("/{provider}/app", dependencies=[Depends(_app_lifecycle_lock)])
async def register_oauth_app(
    provider: str,
    body: RegisterOAuthApp,
    caller=Depends(require_app_admin),
    db: AsyncSession = Depends(get_db),
    setup=Depends(get_oauth_setup),
):
    try:
        result = await run_in_threadpool(
            setup.register, provider, body.client_id, body.client_secret.get_secret_value(), before_effects=mark_admin_effects
        )
        await write_admin_audit(
            db, actor=caller, action="connection_register_oauth_app", target_type="oauth_app", target_id=provider, org_id="platform"
        )
        return result
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            503, detail={"error": "oauth_setup_unavailable", "message": "App setup could not finish. Refresh to check its status before retrying."}
        ) from None
