"""Post-commit dispatch of SQL-owned work using an opaque queue envelope."""

from asyncio import wait_for
from datetime import UTC, datetime, timedelta
from math import ceil
from uuid import uuid4

from sqlalchemy import and_, or_, select, update

from l5_services.models.work import Work


async def dispatch_work(sessions, tenant_id, work_id, publish, *, now=None, redelivery_seconds=900):
    """Return whether a message was accepted; any transport failure leaves work owed."""
    now = now or datetime.now(UTC)
    claim = str(uuid4())
    eligible = and_(
        Work.tenant_id == tenant_id, Work.work_id == work_id, Work.completed_at.is_(None),
        Work.due_at <= now + timedelta(seconds=900),
        or_(Work.dispatch_until.is_(None), Work.dispatch_until <= now),
        or_(Work.last_enqueued_at.is_(None), Work.redeliver_after <= now),
    )
    async with sessions() as session:
        work = await session.get(Work, (tenant_id, work_id), with_for_update=True)
        if work is None:
            return False
        applied = await session.execute(
            update(Work).where(eligible).values(
                dispatch_owner=claim, dispatch_until=now + timedelta(seconds=30),
                attempts=Work.attempts + 1,
            ), execution_options={"synchronize_session": False},
        )
        if applied.rowcount != 1:
            await session.rollback()
            return False
        due_at, generation = work.due_at, work.generation
        await session.commit()

    if due_at.tzinfo is None:
        due_at = due_at.replace(tzinfo=UTC)
    delay = min(900, max(0, ceil((due_at - now).total_seconds())))
    delivered = False
    try:
        envelope = {"schema_version": "1.0", "work_id": work_id, "generation": generation}
        await wait_for(publish(envelope, delay), timeout=5)
        delivered = True
    except Exception:
        pass

    async with sessions() as session:
        values = {"dispatch_owner": None, "dispatch_until": None}
        if delivered:
            values.update(
                last_enqueued_at=now, redeliver_after=max(now, due_at) + timedelta(seconds=redelivery_seconds),
                last_error=None,
            )
        else:
            values["last_error"] = "publication_failed"
        await session.execute(update(Work).where(
            Work.tenant_id == tenant_id, Work.work_id == work_id, Work.dispatch_owner == claim,
        ).values(**values), execution_options={"synchronize_session": False})
        await session.commit()
    return delivered


async def repair_owed_work(sessions, publish, *, now=None, limit=50):
    """Relay entry point: discover owed work without a page visit or new submission."""
    now = now or datetime.now(UTC)
    async with sessions() as session:
        rows = (await session.execute(
            select(Work.tenant_id, Work.work_id).where(
                Work.completed_at.is_(None), Work.due_at <= now + timedelta(seconds=900),
                or_(Work.dispatch_until.is_(None), Work.dispatch_until <= now),
                or_(Work.last_enqueued_at.is_(None), Work.redeliver_after <= now),
            ).order_by(Work.due_at, Work.work_id).limit(limit)
        )).all()
    sent = 0
    for tenant_id, work_id in rows:
        if await dispatch_work(sessions, tenant_id, work_id, publish, now=now):
            sent += 1
    return sent
