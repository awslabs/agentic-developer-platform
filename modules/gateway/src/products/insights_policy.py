"""Product-owned opt-in for continuous Insights collection."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.products.models import ProductInsightsPolicy, ProductSourceBinding
from src.products.routes import scoped_product
from src.products.source_routes import binding_view, collection_connection_access
from src.shared.database import get_db
from src.shared.models.base import utcnow
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/v1/products/{product_id}/projects/{project_id}/insights-policy", tags=["products"])
SUPPORTED_FEEDS = {"github": "repository", "gitlab": "repository", "jira": "tracker"}
SOURCE_MODES = {
    "github": ("repository.story_history.v1", "pipeline.runs.v1", "repository.deployments.v1"),
    "gitlab": ("repository.story_history.v1", "pipeline.runs.v1", "repository.deployments.v1"),
    "jira": ("backlog.issue_snapshot.v1",),
}
LEGACY_MODES = {"github": "pipeline.runs.v1", "gitlab": "pipeline.runs.v1", "jira": "backlog.issue_snapshot.v1"}


class FeedSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    feed: Literal["github", "gitlab", "jira"]
    binding_id: str = Field(min_length=1, max_length=36)
    binding_generation: int = Field(ge=1)
    mode: Literal["repository.story_history.v1", "pipeline.runs.v1", "repository.deployments.v1", "backlog.issue_snapshot.v1"] | None = None

    @model_validator(mode="after")
    def supported_mode(self):
        if self.mode is not None and self.mode not in SOURCE_MODES[self.feed]:
            raise ValueError("Feed mode is not supported by this source")
        return self


class NativeFeedSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    feed: Literal["adp"]
    mode: Literal["adp.delivery", "adp.usage"]


def selected_feed(provider: str, binding_id: str, generation: int, mode: str | None = None) -> dict:
    selection = {"feed": provider, "binding_id": binding_id, "binding_generation": generation}
    if mode is not None:
        selection["mode"] = mode
    return selection


def policy_allows_feed(feeds: list[dict], selection: dict) -> bool:
    if selection in feeds:
        return True
    return selection.get("mode") == LEGACY_MODES.get(selection.get("feed")) and (
        {key: value for key, value in selection.items() if key != "mode"} in feeds
    )


class PolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)
    enabled: bool
    feeds: list[FeedSelection | NativeFeedSelection] = Field(max_length=20)
    interval_seconds: int = Field(ge=300, le=900)

    @model_validator(mode="after")
    def unique_sources(self):
        if len({("adp", feed.mode) if feed.feed == "adp" else (feed.binding_id, feed.mode or LEGACY_MODES[feed.feed]) for feed in self.feeds}) != len(
            self.feeds
        ):
            raise ValueError("Each source and feed mode may be selected only once")
        return self


async def policy_view(
    db: AsyncSession, actor: TokenContext, tenant_id: str, product_id: str, project_id: str, policy: ProductInsightsPolicy | None
) -> dict:
    feeds = policy.feeds if policy else []
    sources = (
        await db.scalars(
            select(ProductSourceBinding)
            .where(
                ProductSourceBinding.tenant_id == tenant_id,
                ProductSourceBinding.project_id == project_id,
                ProductSourceBinding.provider.in_(("github", "gitlab", "jira")),
                ProductSourceBinding.unlinked_at.is_(None),
            )
            .order_by(ProductSourceBinding.id)
            .limit(100)
        )
    ).all()
    source_statuses = {source.id: binding_view(source, True)["status"] for source in sources if source.kind == SUPPORTED_FEEDS[source.provider]}
    gaps = []
    for feed in feeds:
        if feed.get("feed") == "adp":
            continue
        source = await db.get(ProductSourceBinding, (tenant_id, feed["binding_id"]), populate_existing=True)
        if source is None or source.project_id != project_id or source.unlinked_at is not None:
            reason = "source_unlinked"
        elif (
            source.provider != feed["feed"] or source.kind != SUPPORTED_FEEDS.get(source.provider) or source.generation != feed["binding_generation"]
        ):
            reason = "source_changed"
        elif binding_view(source, True)["status"] != "healthy":
            reason = "source_not_ready"
        elif await collection_connection_access(db, actor, source, product_id) is None:
            reason = "credential_or_scope_unavailable"
        else:
            continue
        gaps.append({"binding_id": feed["binding_id"], "reason": reason})
        if source is not None and reason == "credential_or_scope_unavailable":
            source_statuses[source.id] = "needs access"
    return {
        "product_id": product_id,
        "project_id": project_id,
        "enabled": policy.enabled if policy else False,
        "revision": policy.revision if policy else 0,
        "feeds": feeds,
        "interval_seconds": policy.interval_seconds if policy else 600,
        "setup_gaps": gaps,
        "sources": [
            {"binding_id": source.id, "feed": source.provider, "binding_generation": source.generation, "status": source_statuses[source.id]}
            for source in sources
            if source.id in source_statuses
        ],
    }


@router.get("")
async def get_insights_policy(
    product_id: str,
    project_id: str,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    member, product, _ = await scoped_product(db, actor, product_id, project_id)
    if actor.account_type != "human" or product.owner_user_id != member.id:
        raise HTTPException(404, detail={"code": "not_found"})
    policy = await db.get(ProductInsightsPolicy, (product.tenant_id, product_id, project_id))
    return await policy_view(db, actor, product.tenant_id, product_id, project_id, policy)


@router.put("")
async def put_insights_policy(
    product_id: str,
    project_id: str,
    body: PolicyUpdate,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    member, product, _ = await scoped_product(db, actor, product_id, project_id)
    if actor.account_type != "human" or product.owner_user_id != member.id:
        raise HTTPException(403, detail={"code": "permission_denied"})
    for selection in body.feeds:
        if selection.feed == "adp":
            continue
        source = await db.get(ProductSourceBinding, (product.tenant_id, selection.binding_id))
        if source is None or source.project_id != project_id or source.unlinked_at is not None:
            raise HTTPException(422, detail={"code": "invalid_source_selection"})
        if source.provider != selection.feed or source.kind != SUPPORTED_FEEDS[selection.feed]:
            raise HTTPException(422, detail={"code": "unsupported_feed"})
        if source.generation != selection.binding_generation:
            raise HTTPException(409, detail={"code": "source_changed"})
    key = (product.tenant_id, product_id, project_id)
    feeds = [selection.model_dump(exclude_none=True) for selection in body.feeds]
    if body.expected_revision == 0:
        policy = ProductInsightsPolicy(
            tenant_id=product.tenant_id,
            product_id=product_id,
            project_id=project_id,
            enabled=body.enabled,
            revision=1,
            feeds=feeds,
            interval_seconds=body.interval_seconds,
        )
        db.add(policy)
    else:
        result = await db.execute(
            update(ProductInsightsPolicy)
            .where(
                ProductInsightsPolicy.tenant_id == key[0],
                ProductInsightsPolicy.product_id == key[1],
                ProductInsightsPolicy.project_id == key[2],
                ProductInsightsPolicy.revision == body.expected_revision,
            )
            .values(
                enabled=body.enabled, feeds=feeds, interval_seconds=body.interval_seconds, revision=body.expected_revision + 1, updated_at=utcnow()
            )
        )
        if result.rowcount != 1:
            await db.rollback()
            raise HTTPException(409, detail={"code": "stale_insights_policy"})
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, detail={"code": "stale_insights_policy"}) from None
    policy = await db.get(ProductInsightsPolicy, key, populate_existing=True)
    return await policy_view(db, actor, product.tenant_id, product_id, project_id, policy)
