"""Product owner corrections and current-member history reads."""

import base64
import json
import uuid
from urllib.parse import quote

from adp_platform_common.understanding import L5UnderstandingAdmission
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.knowledge import understanding_corrections as corrections
from src.knowledge import understanding_l5
from src.knowledge.product_access import require_product_access
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/agent-context/products/{product_id}/items/{item_id:path}/corrections", tags=["product-understanding"])
l5_router = APIRouter(prefix="/agent-context/products/{product_id}/understanding", tags=["product-understanding"])


class CorrectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=1)
    value: dict = Field(min_length=1)


@l5_router.get("/l5/{contribution_id}/service-read")
async def get_l5_service_read(
    product_id: str,
    contribution_id: str,
    response: Response,
    gateway: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    from src.internal.l5_consumer_routes import human_consumer_request
    from src.knowledge.understanding_l5_reads import read_comparison

    if actor.account_type != "human":
        raise HTTPException(404, "L5 contribution not found")
    await require_product_access(gateway, actor, product_id, lock=True)
    result = await read_comparison(gateway, actor, product_id, contribution_id, publication_reader=human_consumer_request)
    response.headers["Cache-Control"] = "no-store"
    return result


@l5_router.post("/l5/{contribution_id}/tasks/{task_id}/use")
async def use_l5_for_later_task(
    product_id: str,
    contribution_id: str,
    task_id: str,
    request: Request,
    response: Response,
    gateway: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    from src.internal.l5_consumer_routes import human_consumer_request
    from src.knowledge.understanding_l5_reads import use_for_later_task
    from src.l5_consumer_authority import denied

    if actor.account_type != "human":
        raise denied()
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 2:
            raise denied()
    if bytes(body) not in {b"", b"{}"}:
        raise denied()
    await require_product_access(gateway, actor, product_id, lock=True)
    result = await use_for_later_task(
        gateway, actor, product_id, contribution_id, task_id, publication_reader=human_consumer_request, usage_writer=human_consumer_request
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@l5_router.post("/l5")
async def post_l5_understanding(
    product_id: str,
    body: L5UnderstandingAdmission,
    response: Response,
    db: AsyncSession = Depends(get_agent_context_db),
    gateway: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    from src.l5_consumer_authority import current

    if actor.account_type == "human":
        access = await require_product_access(gateway, actor, product_id, write=True, lock=True)
        if access.product.owner_user_id != access.member_id and actor.is_admin is not True:
            raise HTTPException(403, "Only the Product owner or a platform administrator can publish L5 understanding")
    elif actor.account_type != "service" or not body.delegation_id:
        raise HTTPException(403, "An L5 producer delegation is required")
    run, publication = await current(
        gateway,
        actor,
        tenant_id=actor.org_id,
        contribution_id=body.contribution_id,
        destination="product-context",
        action="read" if actor.account_type == "human" else "admit",
        delegation_id=body.delegation_id,
    )
    result = await understanding_l5.admit(db, run, publication, body, actor.org_id, product_id)
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@l5_router.get("/l5/{contribution_id}/records/{record_id:path}")
async def get_l5_understanding(
    product_id: str,
    contribution_id: str,
    record_id: str,
    gateway: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    from adp_platform_common.l5_contributions.contract import storage_key

    from src.agentauth.door_identity import sign_door_identity
    from src.agentauth.knowledge_service import door_config, forward_door
    from src.l5_consumer_authority import current
    from src.shared.identity.workspaces import login_subject_for_user
    from src.shared.models.organization import User

    if actor.account_type != "human" or not record_id or len(record_id) > 256:
        raise HTTPException(404, "Understanding record not found")
    access = await require_product_access(gateway, actor, product_id, lock=True)
    run, publication = await current(
        gateway, actor, tenant_id=actor.org_id, contribution_id=contribution_id, destination="product-context", action="read"
    )
    if run.product_id != product_id or run.tenant_id != actor.org_id:
        raise HTTPException(404, "Understanding record not found")
    key = storage_key(publication.payload["scope"], publication.payload["result_ref"], publication.destination, publication.schema_version)
    user = await gateway.get(User, access.member_id)
    if user is None:
        raise HTTPException(404, "Understanding record not found")
    try:
        subject = str(uuid.UUID(await login_subject_for_user(gateway, user, lock=True)))
    except (ValueError, TypeError):
        raise HTTPException(404, "Understanding record not found") from None
    encoded = base64.urlsafe_b64encode(record_id.encode()).rstrip(b"=").decode()
    path = "/understanding/products/" + quote(product_id, safe="") + "/l5/" + key + "/records/" + encoded
    read_scope = {
        "record_key": key,
        "binding_generation": run.binding_generation,
        "configuration_revision": run.configuration_revision,
        "contribution_hash": publication.contribution_hash,
    }
    assertion = sign_door_identity(
        principal=actor.user_id,
        tenant_id=actor.org_id,
        identity={"x-product-id": product_id, "x-owner-sub": subject},
        method="GET",
        path=path,
        body=b"",
        l5_source=read_scope,
    )
    response = await forward_door("GET", door_config() + path, {"x-adp-door-identity": assertion}, b"")
    active_run, active_publication = await current(
        gateway, actor, tenant_id=actor.org_id, contribution_id=contribution_id, destination="product-context", action="read"
    )
    if (
        active_run.product_id != product_id
        or active_run.binding_generation != read_scope["binding_generation"]
        or active_run.configuration_revision != read_scope["configuration_revision"]
        or active_publication.contribution_hash != read_scope["contribution_hash"]
        or storage_key(
            active_publication.payload["scope"],
            active_publication.payload["result_ref"],
            active_publication.destination,
            active_publication.schema_version,
        )
        != key
    ):
        raise HTTPException(404, "Understanding record not found")
    from src.internal.l5_consumer_routes import human_consumer_request

    await human_consumer_request(actor, active_publication)
    return response


@router.get("")
async def get_corrections(
    product_id: str,
    item_id: str,
    response: Response,
    db: AsyncSession = Depends(get_agent_context_db),
    gateway: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    await require_product_access(gateway, actor, product_id, lock=True)
    result = await corrections.read(db, actor.org_id, product_id, item_id)
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post("")
async def post_correction(
    product_id: str,
    item_id: str,
    body: CorrectionRequest,
    response: Response,
    db: AsyncSession = Depends(get_agent_context_db),
    gateway: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    access = await require_product_access(gateway, actor, product_id, write=True, lock=True)
    if getattr(actor, "account_type", "human") != "human" or not (access.product.owner_user_id == access.member_id or actor.is_admin is True):
        raise HTTPException(403, "Only the Product owner or a platform administrator can correct an item")
    try:
        length = len(json.dumps(body.value, allow_nan=False).encode())
    except (TypeError, ValueError):
        raise HTTPException(422, "Correction is not valid JSON") from None
    if length > 65536:
        raise HTTPException(422, "Correction exceeds the configured limit")
    result = await corrections.append(
        db, actor.org_id, product_id, item_id, expected_revision=body.expected_revision, value=body.value, actor_id=access.member_id
    )
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result
