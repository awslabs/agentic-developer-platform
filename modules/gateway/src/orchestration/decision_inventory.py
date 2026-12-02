"""Bounded, redacted human-decision history for a selected flow and time window."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import OrchestrationDecision

MAX_WINDOW_DECISIONS = 500


async def human_decision_inventory(db: AsyncSession, *, org_id: str, flow_id: str, started_at: datetime, ended_at: datetime) -> dict:
    if started_at.tzinfo is None or ended_at.tzinfo is None or ended_at <= started_at or ended_at - started_at > timedelta(days=7):
        raise ValueError("decision inventory requires a bounded, timezone-aware window")
    started_at = started_at.astimezone(UTC)
    ended_at = ended_at.astimezone(UTC)
    rows = (
        (
            await db.execute(
                select(OrchestrationDecision)
                .where(
                    OrchestrationDecision.org_id == org_id,
                    OrchestrationDecision.flow_id == flow_id,
                    OrchestrationDecision.actor_kind == "human",
                    OrchestrationDecision.created_at >= started_at,
                    OrchestrationDecision.created_at < ended_at,
                )
                .order_by(OrchestrationDecision.created_at, OrchestrationDecision.id)
                .limit(MAX_WINDOW_DECISIONS + 1)
            )
        )
        .scalars()
        .all()
    )
    return {
        "scope": "human-decision-ledger-v1",
        "flow_id": flow_id,
        "started_at": started_at.astimezone(UTC).isoformat(),
        "ended_at": ended_at.astimezone(UTC).isoformat(),
        "complete": len(rows) <= MAX_WINDOW_DECISIONS and ended_at <= datetime.now(UTC),
        "decisions": [
            {
                "id": row.id,
                "node_id": row.node_id,
                "kind": row.kind,
                "created_at": row.created_at.replace(tzinfo=UTC).isoformat()
                if row.created_at.tzinfo is None
                else row.created_at.astimezone(UTC).isoformat(),
            }
            for row in rows[:MAX_WINDOW_DECISIONS]
        ],
    }
