"""Task-owned Product context preparation and guarded package reads."""

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.knowledge import capability_configuration, product_explain
from src.knowledge.product_access import require_product_access
from src.knowledge.product_prepare import _canonical, build_package
from src.knowledge.search import KnowledgeSearchRequest, search_knowledge
from src.products.models import ProductOperation
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from src.shared.schemas.auth import TokenContext
from src.tasks import authz
from src.tasks.errors import TaskApiError
from src.tasks.routes import caller_for, get_store

router = APIRouter(prefix="/agent-context/products/{product_id}", tags=["product-context"])


class PrepareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str = Field(min_length=1, max_length=128)
    source_filters: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(default_factory=list, max_length=50)
    max_tokens: int = Field(default=4000, ge=1, le=16000)


def _task(caller, task_id, product_id):
    try:
        record = authz.authorize_task(caller, get_store(), task_id)
    except TaskApiError as error:
        raise HTTPException(error.status, "Task context unavailable") from None
    if record.product_id != product_id:
        raise HTTPException(404, "Task context unavailable")
    return record


async def _caller(request, gateway_db, actor):
    if actor.account_type != "human":
        raise HTTPException(404, "Task context unavailable")
    try:
        return await caller_for(request, gateway_db)
    except TaskApiError as error:
        raise HTTPException(error.status, "Task context unavailable") from None


def _direct_selection_resolved(source_filters, claims):
    """Only an unambiguous, current direct read can replace source discovery."""
    kinds = {}
    for claim in claims:
        if (
            claim["kind"] not in {"guide", "service"}
            or claim["native_revision"] != claim["analyzed_revision"]
            or claim.get("conflicting_revisions")
            or claim.get("service_status") == "unavailable"
        ):
            return False
        kinds.setdefault(claim["source_id"], set()).add(claim["kind"])
    return bool(source_filters) and set(kinds) == set(source_filters) and all(len(values) == 1 for values in kinds.values())


async def _selection_needs_discovery(context_db, actor, product_id, source_filters):
    # A guide and its repository can share an asset/binding ID. Retain discovery
    # if that selection also names repository or other indexed source evidence.
    return (
        await context_db.scalar(
            text("""SELECT 1 FROM knowledge_assets asset
            WHERE asset.tenant_id=:tenant AND asset.product_id=:product
                AND (asset.id::text=ANY(CAST(:sources AS text[]))
                    OR asset.product_source->>'binding_id'=ANY(CAST(:sources AS text[])))
                AND (asset.asset_type='repo' OR EXISTS (
                    SELECT 1 FROM understanding_publications p
                    WHERE p.asset_id=asset.id AND p.tenant_id=asset.tenant_id
                        AND p.product_id=asset.product_id AND p.state='current'
                        AND p.producer!='documentation'))
            LIMIT 1 FOR SHARE OF asset"""),
            {"tenant": actor.org_id, "product": product_id, "sources": source_filters},
        )
        is not None
    )


@router.post("/prepare")
async def prepare_product(
    product_id: str,
    body: PrepareRequest,
    request: Request,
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
    caller = await _caller(request, gateway_db, actor)
    task = _task(caller, body.task_id, product_id)
    if task.tenant_id != actor.org_id:
        raise HTTPException(404, "Task context unavailable")
    access = await require_product_access(gateway_db, actor, product_id, lock=True)
    configuration_revision, configuration = await capability_configuration.load(context_db, actor.org_id, product_id)
    if not configuration.capabilities.search:
        raise HTTPException(503, "Product search is unavailable")
    store = get_store()
    stored = store.repository.read_task(task.task_id)
    if stored is None or stored.get("version") != task.version:
        raise HTTPException(404, "Task context unavailable")
    task_input = stored.get("input_payload") or {}
    instructions = task_input.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        raise HTTPException(404, "Task context unavailable")
    filters = SimpleNamespace(source_filters=body.source_filters)
    missing = ["trace", "impact"]
    claims = []
    if body.source_filters:
        # Guides and retained service publications have protected direct readers;
        # packaging an exact selection does not require a paid discovery call.
        claims, _ = await product_explain._collect_claims(
            filters, context_db, gateway_db, actor, product_id, SimpleNamespace(items=[]), lock=True, optional_missing=missing
        )
    if not _direct_selection_resolved(body.source_filters, claims) or await _selection_needs_discovery(
        context_db, actor, product_id, body.source_filters
    ):
        result = await search_knowledge(
            KnowledgeSearchRequest(query=instructions[:4096], scope="product", product_id=product_id, limit=20),
            context_db,
            gateway_db,
            actor,
            request,
        )
        missing = ["trace", "impact"]
        claims, _ = await product_explain._collect_claims(
            filters, context_db, gateway_db, actor, product_id, result, lock=True, optional_missing=missing
        )
    claims = [claim for claim in claims if claim["native_revision"] == claim["analyzed_revision"] and not claim.get("conflicting_revisions")]
    product_explain._cite(claims)
    evidence_fields = (
        "text",
        "source_id",
        "kind",
        "native_revision",
        "analyzed_revision",
        "evidence",
        "coverage",
        "citation_id",
        "corrections",
        "native_citation",
        "passage_signature",
    )
    claims = [{key: claim[key] for key in evidence_fields if key in claim} for claim in claims]
    package = build_package(
        task_id=task.task_id,
        product_id=product_id,
        claims=claims,
        constraints={"instructions": instructions, "acceptance_criteria": task_input.get("acceptance_criteria", [])},
        configuration_revision=configuration_revision,
        max_tokens=body.max_tokens,
        model_token_limit=configuration.limits.model_tokens,
        missing=missing,
    )
    await product_explain.verify_answer_current(
        SimpleNamespace(sections=[SimpleNamespace(claims=package["content"]["evidence"])]),
        context_db,
        gateway_db,
        actor,
        product_id,
        allow_optional_unavailable=True,
    )
    _task(caller, task.task_id, product_id)
    operation = ProductOperation(
        id=package["package_id"],
        tenant_id=actor.org_id,
        product_id=product_id,
        actor_id=access.member_id,
        operation="prepareTaskContext",
        key_hash=hashlib.sha256(package["package_id"].encode()).hexdigest(),
        request_hash=package["digest"],
        state="succeeded",
        request={"task_id": task.task_id},
        receipt=package,
        expires_at=datetime.fromisoformat(package["expires_at"]),
    )
    gateway_db.add(operation)
    await gateway_db.commit()
    response.headers["Cache-Control"] = "no-store"
    return package


@router.get("/prepared/{package_id}")
async def read_prepared_product(
    product_id: str,
    package_id: UUID,
    request: Request,
    response: Response,
    context_db: AsyncSession = Depends(get_agent_context_db),
    gateway_db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    caller = await _caller(request, gateway_db, actor)
    operation = await gateway_db.scalar(
        select(ProductOperation).where(
            ProductOperation.id == str(package_id),
            ProductOperation.tenant_id == actor.org_id,
            ProductOperation.product_id == product_id,
            ProductOperation.operation == "prepareTaskContext",
        )
    )
    if operation is None:
        raise HTTPException(404, "Task context unavailable")
    package = operation.receipt
    try:
        expiry = operation.expires_at
        expiry = expiry.replace(tzinfo=UTC) if expiry.tzinfo is None else expiry.astimezone(UTC)
        package_expiry = datetime.fromisoformat(package["expires_at"])
        if (
            expiry <= datetime.now(UTC)
            or package_expiry.tzinfo is None
            or package_expiry.astimezone(UTC) != expiry
            or package["package_id"] != str(package_id)
            or package["digest"] != operation.request_hash
            or package["digest"] != hashlib.sha256(_canonical(package["content"])).hexdigest()
        ):
            raise ValueError
        task_id = operation.request["task_id"]
        evidence = package["content"]["evidence"]
        if not isinstance(evidence, list):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(404, "Task context unavailable")
    task = _task(caller, task_id, product_id)
    if task.tenant_id != actor.org_id or package["content"]["task_id"] != task_id or package["content"]["product_id"] != product_id:
        raise HTTPException(404, "Task context unavailable")
    await require_product_access(gateway_db, actor, product_id, lock=True)
    await product_explain.verify_answer_current(
        SimpleNamespace(sections=[SimpleNamespace(claims=evidence)]),
        context_db,
        gateway_db,
        actor,
        product_id,
        allow_optional_unavailable=True,
    )
    _task(caller, task_id, product_id)
    response.headers["Cache-Control"] = "no-store"
    return package
