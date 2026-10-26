"""Post-commit dispatch of SQL-owned work using an opaque queue envelope."""

import logging
from asyncio import wait_for
from datetime import UTC, datetime, timedelta
from math import ceil
from uuid import uuid4

from sqlalchemy import and_, func, or_, select, update

from l5_services.models.work import Work


MAX_DISPATCH_ATTEMPTS = 10
LOGGER = logging.getLogger(__name__)


def _eligible(now):
    return and_(
        Work.completed_at.is_(None), Work.blocked_at.is_(None),
        Work.due_at <= now + timedelta(seconds=900),
        or_(Work.lease_until.is_(None), Work.lease_until <= now),
        or_(Work.dispatch_until.is_(None), Work.dispatch_until <= now),
        or_(Work.last_enqueued_at.is_(None), Work.redeliver_after <= now),
    )


async def dispatch_work(sessions, tenant_id, work_id, publish, *, now=None, redelivery_seconds=900):
    """Return whether a message was accepted; transport failures leave work owed."""
    now = now or datetime.now(UTC)
    claim = str(uuid4())
    async with sessions() as session:
        work = await session.get(Work, (tenant_id, work_id), with_for_update=True)
        if work is None:
            return False
        if work.attempts >= MAX_DISPATCH_ATTEMPTS:
            await session.execute(update(Work).where(
                Work.tenant_id == tenant_id, Work.work_id == work_id,
                _eligible(now),
            ).values(blocked_at=now, last_error="dispatch_attempt_limit"),
                execution_options={"synchronize_session": False})
            await session.commit()
            return False
        applied = await session.execute(
            update(Work).where(
                Work.tenant_id == tenant_id, Work.work_id == work_id, _eligible(now),
                Work.attempts < MAX_DISPATCH_ATTEMPTS,
            ).values(dispatch_owner=claim, dispatch_until=now + timedelta(seconds=30),
                     attempts=Work.attempts + 1),
            execution_options={"synchronize_session": False},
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
    """Select fairly across tenants; one failed row cannot stop other sends."""
    now = now or datetime.now(UTC)
    if not 1 <= limit <= 50:
        raise ValueError("repair limit must be between 1 and 50")
    async with sessions() as session:
        await session.execute(update(Work).where(
            _eligible(now), Work.attempts >= MAX_DISPATCH_ATTEMPTS,
        ).values(blocked_at=now, last_error="dispatch_attempt_limit"),
            execution_options={"synchronize_session": False})
        await session.commit()
        ranked = select(
            Work.tenant_id.label("tenant_id"), Work.work_id.label("work_id"),
            Work.due_at.label("due_at"),
            func.row_number().over(partition_by=Work.tenant_id,
                                   order_by=(Work.due_at, Work.work_id)).label("rank"),
        ).where(_eligible(now)).subquery()
        rows = (await session.execute(select(ranked.c.tenant_id, ranked.c.work_id).order_by(
            ranked.c.rank, ranked.c.due_at, ranked.c.work_id,
        ).limit(limit))).all()
    sent = 0
    for tenant_id, work_id in rows:
        try:
            if await dispatch_work(sessions, tenant_id, work_id, publish, now=now):
                sent += 1
        except Exception:
            LOGGER.exception("Failed to repair work publication")
    return sent
