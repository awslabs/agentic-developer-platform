"""Revisioned Product Context choices, independent of indexing progress."""

import json
import os
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from src.knowledge.product_storage import deployment_configured


class SourceChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["binding", "asset"]
    id: str = Field(pattern=r"^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$")


class Capabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")
    search: bool = True
    structure: bool = False
    documentation: bool = False
    impact: bool = False


class Engines(BaseModel):
    model_config = ConfigDict(extra="forbid")
    search: Literal["search-v1"] = "search-v1"
    structure: Literal["scip-v1"] = "scip-v1"
    documentation: Literal["markdown-v1"] = "markdown-v1"


class RefreshPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    interval_minutes: int = Field(default=1440, ge=60, le=10080)


class ResourceLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    compute_seconds: int = Field(default=300, ge=1, le=7200)
    model_tokens: int = Field(default=8192, ge=1, le=8192)
    concurrency: int = Field(default=1, ge=1, le=4)


class ProfileSources(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    excluded_binding_ids: list[Annotated[str, Field(pattern=r"^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$")]] = Field(
        default_factory=list, max_length=250
    )


class Configuration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    profile_sources: ProfileSources = Field(default_factory=ProfileSources)
    sources: list[SourceChoice] = Field(default_factory=list, max_length=250)
    capabilities: Capabilities = Field(default_factory=Capabilities)
    engines: Engines = Field(default_factory=Engines)
    refresh: RefreshPolicy = Field(default_factory=RefreshPolicy)
    limits: ResourceLimits = Field(default_factory=ResourceLimits)


class ConfigurationUpdate(Configuration):
    expected_revision: int = Field(ge=0)


def engine_availability(engines: Engines) -> dict[str, bool]:
    """Require declared engines and publication configuration, not indexing progress."""
    deployed = {name.strip() for name in os.environ.get("PRODUCT_CONTEXT_AVAILABLE_ENGINES", "").split(",")}
    available = {name: version in deployed for name, version in engines.model_dump().items()}
    available["documentation"] = available["documentation"] and deployment_configured()
    return {**available, "impact": available["structure"]}


def describe(configuration: Configuration, revision: int, *, availability: dict[str, bool] | None = None) -> dict:
    requested = configuration.model_dump()
    enabled = requested["capabilities"]
    available = engine_availability(configuration.engines)
    available.update(availability or {})
    effective = dict(enabled)
    reasons = {}
    if enabled["impact"] and not enabled["structure"]:
        effective["structure"] = True
        reasons["structure"] = "required_by_impact"
    for name in effective:
        if effective[name] and not available[name]:
            effective[name] = False
            reasons[name] = "engine_unavailable"
    if enabled["documentation"] and not deployment_configured():
        effective["documentation"] = False
        reasons["documentation"] = "storage_unavailable"
    if enabled["impact"] and not effective["structure"]:
        effective["impact"] = False
        reasons["impact"] = "requires_structure"
    return {
        "revision": revision,
        "requested": requested,
        "effective": {**requested, "capabilities": effective},
        "reasons": reasons,
        "availability": available,
    }


async def require_schema(db):
    if not await db.scalar(text("SELECT to_regclass('product_context_configurations') IS NOT NULL")):
        raise HTTPException(503, detail={"code": "context_configuration_setup_required"})


async def load(db, tenant_id: str, product_id: str, *, lock: bool = False) -> tuple[int, Configuration]:
    await require_schema(db)
    if lock:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
            {"scope": f"context-configuration:{tenant_id}/{product_id}"},
        )
    row = (
        await db.execute(
            text("""SELECT revision, configuration FROM product_context_configurations
            WHERE tenant_id=:tenant AND product_id=:product ORDER BY revision DESC LIMIT 1"""),
            {"tenant": tenant_id, "product": product_id},
        )
    ).first()
    return (int(row.revision), Configuration.model_validate(row.configuration)) if row else (0, Configuration())


async def require_expected_revision(db, tenant_id: str, product_id: str, expected_revision: int):
    revision, current = await load(db, tenant_id, product_id, lock=True)
    if revision != expected_revision:
        raise HTTPException(409, detail={"code": "context_configuration_conflict"})
    return current


async def save(db, tenant_id: str, product_id: str, actor_id: str, update: ConfigurationUpdate) -> tuple[int, Configuration]:
    await require_expected_revision(db, tenant_id, product_id, update.expected_revision)
    configuration = Configuration.model_validate(update.model_dump(exclude={"expected_revision"}))
    await db.execute(
        text("""INSERT INTO product_context_configurations
            (tenant_id, product_id, revision, schema_version, configuration, updated_by)
            VALUES (:tenant, :product, :revision, 1, CAST(:configuration AS jsonb), :actor)"""),
        {
            "tenant": tenant_id,
            "product": product_id,
            "revision": update.expected_revision + 1,
            "configuration": json.dumps(configuration.model_dump()),
            "actor": actor_id,
        },
    )
    await db.commit()
    return update.expected_revision + 1, configuration
