"""Database-backed leases for Smart Endpoint operations."""

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, update

from src.shared.models.smart_endpoint import SmartEndpointOperation


async def claim(session_factory, operation_id, worker_id, *, lease_seconds=60):
    async with session_factory() as db:
        generation = await db.scalar(
            update(SmartEndpointOperation)
            .where(
                SmartEndpointOperation.id == operation_id,
                SmartEndpointOperation.status.in_(("pending", "unknown")),
                SmartEndpointOperation.retries < 3,
                or_(SmartEndpointOperation.lease_expires_at.is_(None),
                    SmartEndpointOperation.lease_expires_at <= datetime.now(UTC)),
            )
            .values(lease_owner=worker_id,
                    lease_expires_at=datetime.now(UTC) + timedelta(seconds=lease_seconds),
                    retries=SmartEndpointOperation.retries + 1)
            .returning(SmartEndpointOperation.retries)
        )
        await db.commit()
        return generation


async def renew(session_factory, operation_id, worker_id, generation, *, lease_seconds=60):
    async with session_factory() as db:
        renewed = await db.scalar(
            update(SmartEndpointOperation)
            .where(SmartEndpointOperation.id == operation_id,
                   SmartEndpointOperation.lease_owner == worker_id,
                   SmartEndpointOperation.retries == generation,
                   SmartEndpointOperation.lease_expires_at > datetime.now(UTC),
                   SmartEndpointOperation.status.in_(("pending", "unknown")))
            .values(lease_expires_at=datetime.now(UTC) + timedelta(seconds=lease_seconds))
            .returning(SmartEndpointOperation.id)
        )
        await db.commit()
        return renewed is not None


@asynccontextmanager
async def maintained_lease(session_factory, operation_id, worker_id, generation, *, lease_seconds=60):
    async def heartbeat():
        while True:
            await asyncio.sleep(lease_seconds / 3)
            if not await renew(session_factory, operation_id, worker_id, generation, lease_seconds=lease_seconds):
                raise RuntimeError("Smart Endpoint lease lost")

    task = asyncio.create_task(heartbeat())

    async def run(action):
        action_task = asyncio.create_task(action)
        try:
            completed, _ = await asyncio.wait((task, action_task), return_when=asyncio.FIRST_COMPLETED)
            if task in completed:
                await task
            return await action_task
        finally:
            action_task.cancel()
            with suppress(asyncio.CancelledError):
                await action_task

    try:
        yield run
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task


def finish(operation, error=None):
    if error is not None:
        operation.status = "unknown"
        operation.error_class = type(error).__name__[:64]
    else:
        operation.error_class = None
    operation.lease_owner = None
    operation.lease_expires_at = None
