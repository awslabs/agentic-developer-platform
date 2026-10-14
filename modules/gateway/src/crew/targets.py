"""Owner-scoped Crew target contract; registration does not launch compute."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select, update

from src.crew.inventory import CrewExecutorInventory, CrewLeaseFencedError
from src.shared.models.crew_executor import CrewExecutor

TargetKind = Literal["eks-pod", "ec2-instance"]


class CrewTargetPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed_targets: frozenset[TargetKind] = frozenset({"eks-pod"})

    @classmethod
    def from_tenant_settings(cls, settings: dict) -> CrewTargetPolicy:
        return cls.model_validate(settings.get("crew", {}))


class CrewLease(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    target_kind: TargetKind = "eks-pod"
    target_ref: str = Field(min_length=1)
    generation: int = Field(strict=True, ge=1)
    expires_at: int = Field(strict=True, ge=1)
    endpoint: str = Field(pattern=r"^https?://", min_length=8)

    @field_validator("generation", "expires_at", mode="before")
    @classmethod
    def stored_integer(cls, value):
        if isinstance(value, bool) or not isinstance(value, int | Decimal) or int(value) != value:
            raise ValueError("lease requires integral numeric values")
        return int(value)


class CrewRunBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    generation: int = Field(strict=True, ge=1)
    target_kind: TargetKind = "eks-pod"


@dataclass(frozen=True)
class CrewOwner:
    tenant_id: str
    user_id: str


class CrewTargetMissingError(CrewLeaseFencedError):
    """The signed-in owner has no active Crew lease."""


@dataclass(frozen=True)
class ResolvedCrewTarget:
    endpoint: str
    lease: CrewLease
    health: str


class CrewTargetResolver(Protocol):
    async def resolve(self, owner: CrewOwner, *, now: int) -> ResolvedCrewTarget: ...

    async def ensure(self, owner: CrewOwner) -> CrewExecutor: ...

    async def end(self, owner: CrewOwner, *, generation: int) -> bool: ...


class EksPodTarget:
    def __init__(self, inventory: CrewExecutorInventory, lease_table, *, policy: CrewTargetPolicy | None = None):
        self.inventory = inventory
        self.lease_table = lease_table
        self.policy = policy or CrewTargetPolicy()

    async def ensure(self, owner: CrewOwner) -> CrewExecutor:
        if "eks-pod" not in self.policy.allowed_targets:
            raise CrewLeaseFencedError("target_not_allowed")
        return await self.inventory.ensure(tenant_id=owner.tenant_id, user_id=owner.user_id)

    async def _current_lease(self, owner: CrewOwner, *, now: int) -> CrewLease:
        if "eks-pod" not in self.policy.allowed_targets:
            raise CrewLeaseFencedError("target_not_allowed")
        if not owner.tenant_id or not owner.user_id:
            raise CrewLeaseFencedError("lease_fenced")
        item = await asyncio.to_thread(
            self.lease_table.get_item,
            Key={"PK": f"crew#{owner.tenant_id}#{owner.user_id}", "SK": "executor"},
            ConsistentRead=True,
        )
        row = item.get("Item")
        if not row:
            raise CrewTargetMissingError("crew_target_missing")
        if row.get("tenantId") != owner.tenant_id or row.get("ownerUserId") != owner.user_id or row.get("crewLeaseState", "ready") != "ready":
            raise CrewLeaseFencedError("lease_fenced")
        try:
            lease = CrewLease.model_validate(row.get("crewLease"))
        except ValidationError:
            raise CrewLeaseFencedError("lease_fenced") from None
        if lease.tenant_id != owner.tenant_id or lease.user_id != owner.user_id or lease.target_kind != "eks-pod" or lease.expires_at <= now:
            raise CrewLeaseFencedError("lease_fenced")
        return lease

    async def record_ready(self, owner: CrewOwner, *, generation: int, pod_uid: str, now: int) -> None:
        lease = await self._current_lease(owner, now=now)
        if not pod_uid or lease.generation != generation or lease.target_ref != pod_uid:
            raise CrewLeaseFencedError("lease_fenced")
        async with self.inventory.session_factory.begin() as session:
            result = await session.execute(
                update(CrewExecutor)
                .where(
                    CrewExecutor.tenant_id == owner.tenant_id,
                    CrewExecutor.user_id == owner.user_id,
                    CrewExecutor.generation == generation,
                    CrewExecutor.target_kind == "eks-pod",
                    CrewExecutor.state.in_(["provisioning", "stopped"]),
                )
                .values(
                    state="ready",
                    target_ref=pod_uid,
                    lease_generation=lease.generation,
                    lease_expires_at=lease.expires_at,
                    last_started_at=datetime.fromtimestamp(now, UTC),
                )
            )
            if result.rowcount != 1:
                raise CrewLeaseFencedError("lease_fenced")

    async def resolve(self, owner: CrewOwner, *, now: int) -> ResolvedCrewTarget:
        lease = await self._current_lease(owner, now=now)
        async with self.inventory.session_factory() as session:
            executor = await session.scalar(
                select(CrewExecutor).where(
                    CrewExecutor.tenant_id == owner.tenant_id,
                    CrewExecutor.user_id == owner.user_id,
                    CrewExecutor.state == "ready",
                )
            )
        if (
            executor is None
            or executor.target_kind != lease.target_kind
            or executor.target_ref != lease.target_ref
            or executor.generation != lease.generation
            or executor.lease_generation != lease.generation
            or executor.lease_expires_at is None
            or executor.lease_expires_at <= now
        ):
            raise CrewLeaseFencedError("lease_fenced")
        return ResolvedCrewTarget(endpoint=lease.endpoint, lease=lease, health="ready")

    async def end(self, owner: CrewOwner, *, generation: int) -> bool:
        async with self.inventory.session_factory.begin() as session:
            result = await session.execute(
                update(CrewExecutor)
                .where(
                    CrewExecutor.tenant_id == owner.tenant_id,
                    CrewExecutor.user_id == owner.user_id,
                    CrewExecutor.generation == generation,
                    CrewExecutor.state.in_(["provisioning", "ready", "stopped"]),
                )
                .values(state="ending", lease_generation=None, lease_expires_at=None)
            )
            return result.rowcount == 1
