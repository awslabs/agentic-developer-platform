"""Human, read-only access to the same pinned diff impact as the agent Door."""

import json
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from src.agentauth.door_identity import sign_door_identity
from src.agentauth.envelope import EnvelopeError
from src.agentauth.knowledge_service import door_config, forward_door
from src.agentauth.product_knowledge import authorize_product_impact
from src.auth.dependencies import get_current_user
from src.knowledge.search import _search_identity
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/agent-context/products/{product_id}", tags=["product-context"])


class ImpactRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source_binding_id: str
    base_revision: str = Field(min_length=1, max_length=128)
    head_revision: str = Field(min_length=1, max_length=128)
    diff: str = Field(min_length=1)
    max_depth: int = Field(default=3, ge=0, le=8)
    max_nodes: int = Field(default=200, ge=1, le=200)

    @model_validator(mode="after")
    def validate_diff(self):
        try:
            if str(UUID(self.source_binding_id)) != self.source_binding_id:
                raise ValueError
        except ValueError:
            raise ValueError("source_binding_id must be a canonical UUID") from None
        if len(self.diff.encode("utf-8")) > 32768:
            raise ValueError("Diff exceeds 32 KiB")
        return self


@router.post("/impact")
async def impact_product(
    product_id: str,
    body: ImpactRequest,
    response: Response,
    context_db: AsyncSession = Depends(get_agent_context_db),
    gateway_db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    try:
        if str(UUID(product_id)) != product_id:
            raise ValueError
    except ValueError:
        raise HTTPException(404, "Product not found") from None
    if actor.account_type != "human":
        raise HTTPException(404, "Product not found")
    identity, _, _ = await _search_identity(gateway_db, actor, product_id)
    await authorize_product_impact(context_db, gateway_db, tenant_id=actor.org_id, product_id=product_id, source_binding_id=body.source_binding_id)
    payload = json.dumps({"name": "impact", "arguments": {"product_id": product_id, **body.model_dump()}}).encode("utf-8")
    try:
        assertion = sign_door_identity(principal=actor.user_id, tenant_id=actor.org_id, identity=identity, method="POST", path="/call", body=payload)
        upstream = await forward_door(
            "POST", door_config() + "/call", {"x-adp-door-identity": assertion, "content-type": "application/json"}, payload
        )
    except EnvelopeError:
        raise HTTPException(503, "Knowledge identity unavailable") from None
    except httpx.HTTPError:
        raise HTTPException(503, "Knowledge service unavailable") from None
    await _search_identity(gateway_db, actor, product_id)
    await authorize_product_impact(context_db, gateway_db, tenant_id=actor.org_id, product_id=product_id, source_binding_id=body.source_binding_id)
    try:
        result = json.loads(upstream.body)
    except (ValueError, TypeError):
        raise HTTPException(502, "Knowledge response invalid") from None
    if not isinstance(result, dict):
        raise HTTPException(502, "Knowledge response invalid")
    if "error" in result:
        code = result.get("code")
        raise HTTPException(
            422 if code == "invalid_product_impact" else 404 if code in {"product_access_denied", "product_structure_not_found"} else 503,
            "Impact unavailable" if code != "invalid_product_impact" else result["error"],
        )
    if (
        result.get("source_binding_id") != body.source_binding_id
        or result.get("base_revision") != body.base_revision
        or result.get("head_revision") != body.head_revision
        or not isinstance(result.get("candidate_tests"), list)
        or not isinstance(result.get("affected"), list)
        or not isinstance(result.get("coverage"), dict)
    ):
        raise HTTPException(502, "Knowledge response invalid")
    response.headers["Cache-Control"] = "no-store"
    return result
