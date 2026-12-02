"""Gateway-hosted supervision with engine stall wake-ups and replica exclusion."""

import asyncio
import logging
import os
from datetime import UTC, datetime

from sqlalchemy import func, select

from .models import OrchestrationExecution, OrchestrationFlow, OrchestrationNode
from .supervisor_models import FlowSupervisor

logger = logging.getLogger(__name__)
LOCK_KEY = 7063489735203191


async def wake_stalled_supervisors(db):
    from .supervisor import event_key

    supervisors = list(
        await db.scalars(
            select(FlowSupervisor)
            .join(OrchestrationFlow)
            .where(
                FlowSupervisor.enabled.is_(True),
                FlowSupervisor.active_check_id.is_(None),
                OrchestrationFlow.archived_at.is_(None),
                OrchestrationFlow.execution_paused.is_(False),
            )
            .limit(100)
        )
    )
    for supervisor in supervisors:
        states = list(
            await db.execute(
                select(OrchestrationNode.id, OrchestrationNode.state, OrchestrationNode.attempts).where(
                    OrchestrationNode.org_id == supervisor.org_id,
                    OrchestrationNode.flow_id == supervisor.flow_id,
                    OrchestrationNode.state != "superseded",
                )
            )
        )
        blocks = dict(
            (
                await db.execute(
                    select(OrchestrationExecution.node_id, OrchestrationExecution.block_code)
                    .join(
                        OrchestrationNode,
                        OrchestrationNode.id == OrchestrationExecution.node_id,
                    )
                    .where(
                        OrchestrationExecution.cycle == OrchestrationNode.attempts,
                        OrchestrationExecution.org_id == supervisor.org_id,
                        OrchestrationExecution.flow_id == supervisor.flow_id,
                        OrchestrationExecution.status == "blocked",
                    )
                )
            ).all()
        )
        incident = event_key({"nodes": [dict(node_id=r.id, state=r.state, attempt=r.attempts, block_code=blocks.get(r.id)) for r in states]})
        if incident and incident != supervisor.last_trigger:
            supervisor.next_check_at = datetime.now(UTC)


async def maintain_supervisors(factory):
    from .supervisor import run_supervisor_pass

    while True:
        try:
            if os.environ.get("FEATURE_ORCHESTRATION_ENGINE_ENABLED", "false").lower() == "true":
                # A separate transaction retains the replica lock across the
                # per-flow outbox commits. It never locks delivery graph rows.
                async with factory() as lock:
                    if lock.get_bind().dialect.name != "postgresql" or await lock.scalar(select(func.pg_try_advisory_xact_lock(LOCK_KEY))):
                        await run_supervisor_pass(factory)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Supervisor scheduler unavailable; delivery continues")
        await asyncio.sleep(30)
