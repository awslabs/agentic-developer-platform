"""Shared immutable references and transaction locks for native allowances."""

from datetime import UTC, datetime

from sqlalchemy import text

ENTITY_TYPE = "native_service"
CONNECTION_ID = "adp-native-service-budget"
PERIODS = {"daily", "weekly", "monthly"}


def aware(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if value.tzinfo is None:
            raise ValueError("admission time must include a timezone")
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


def revision(budget):
    return aware(budget.updated_at).isoformat()


def policy_reference(budget, project_id):
    return {
        "tenant_id": budget.org_id,
        "project_id": project_id,
        "source_connection_id": CONNECTION_ID,
        "record_type": "policy",
        "record_id": budget.id,
        "record_revision": revision(budget),
    }


async def lock_native_budget(db, tenant_id, entity_id, unavailable):
    """Serialize admission and policy authoring, including absent/replaced rows."""
    if db.bind.dialect.name == "postgresql":
        await db.execute(text("SET LOCAL lock_timeout = '5s'"))
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"native-service-budget:{tenant_id}:{entity_id}"},
        )
    elif db.bind.dialect.name == "sqlite":
        await db.execute(
            text(
                "UPDATE budget_configs SET budget_amount_usd = budget_amount_usd "
                "WHERE org_id = :tenant AND entity_type = 'native_service' AND entity_id = :entity"
            ),
            {"tenant": tenant_id, "entity": entity_id},
        )
    else:
        raise unavailable()
