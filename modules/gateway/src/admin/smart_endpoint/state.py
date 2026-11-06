"""Requested and last-confirmed state of the shared Smart Endpoint."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.shared.models.smart_endpoint import SmartEndpointOperation


@dataclass(frozen=True)
class SmartEndpointState:
    desired: str
    observed: str
    active_operation_id: str | None


async def current_state(db: AsyncSession) -> SmartEndpointState:
    latest = await db.scalar(
        select(SmartEndpointOperation).order_by(SmartEndpointOperation.created_at.desc(), SmartEndpointOperation.id.desc()).limit(1)
    )
    succeeded = await db.scalar(
        select(SmartEndpointOperation)
        .where(SmartEndpointOperation.status == "succeeded")
        .order_by(SmartEndpointOperation.created_at.desc(), SmartEndpointOperation.id.desc())
        .limit(1)
    )
    active = await db.scalar(select(SmartEndpointOperation.id).where(SmartEndpointOperation.status.in_(("pending", "unknown"))).limit(1))
    return SmartEndpointState(
        desired="enabled" if latest and latest.action == "enable" else "disabled",
        observed="enabled" if succeeded and succeeded.action == "enable" else "disabled",
        active_operation_id=active,
    )
