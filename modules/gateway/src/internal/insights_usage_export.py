"""Bounded, source-owned usage pages for authorized Insights consumers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from asyncio import timeout
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import and_, case, delete, func, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.l5_product_routes import service_actor
from src.internal.service_authorization import require_service_operation
from src.shared.config import get_settings
from src.shared.database import get_db
from src.shared.identity.product_scope import service_product_scope
from src.shared.models.budget import BudgetPricingCorrection, BudgetSettlementReceipt, UsageExportSnapshot, UsageExportSnapshotLine
from src.shared.models.metering import MeteringAttempt
from src.shared.models.usage import UsageLog

router = APIRouter(prefix="/insights", tags=["internal-insights"], dependencies=[Depends(verify_internal_or_irsa)])
SCHEMA_VERSION = "usage-evidence-v1"
SOURCE_REVISION = "gateway-usage-v3"
MAX_CURSOR_LENGTH = 2048


def _denied():
    raise HTTPException(403, "access denied")


def _position(instant: datetime, event_id: str) -> tuple[int, str]:
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    return int(instant.timestamp() * 1_000_000), event_id


def _cursor_filter(timestamp, identifier, prefix: str, after: tuple[int, str] | None):
    if after is None:
        return None
    instant = datetime.fromtimestamp(after[0] / 1_000_000, UTC)
    previous = after[1]
    if previous.startswith(prefix):
        return or_(timestamp > instant, and_(timestamp == instant, identifier > previous[len(prefix) :]))
    return timestamp >= instant if prefix > previous else timestamp > instant


def _amount(value):
    if value is None:
        return "unknown", None
    try:
        amount = Decimal(str(value))
    except (ValueError, InvalidOperation):
        return "unknown", None
    if not amount.is_finite():
        return "unknown", None
    return "known", str(amount)


def _line(tenant_id, project_id, event_id, timestamp, *, line_id, adjustment_of=None, request_id=None, run_id=None, attempt_id=None, basis, amount):
    state, value = _amount(amount)
    return {
        "tenant_id": tenant_id,
        "project_id": project_id,
        "source_event_id": event_id,
        "source_sequence": _position(timestamp, event_id)[0],
        "line_id": line_id,
        "adjustment_of": adjustment_of,
        "request_id": request_id,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "basis": basis,
        "currency": "USD",
        "amount_state": state,
        "amount": value,
    }


def _sign_cursor(payload, secret: str):
    encoded = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    return f"{encoded}.{hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()}"


def _read_cursor(cursor: str, secret: str, scope: tuple):
    try:
        if len(cursor) > MAX_CURSOR_LENGTH:
            raise ValueError("oversized cursor")
        encoded, signature = cursor.split(".", 1)
        expected = hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("invalid signature")
        payload = json.loads(base64.urlsafe_b64decode(encoded + "=="))
        if payload["scope"] != list(scope) or payload["version"] != SCHEMA_VERSION or payload["source_revision"] != SOURCE_REVISION:
            raise ValueError("incompatible scope")
        watermark, after, expires, snapshot_id = payload["watermark"], payload["after"], payload["expires"], payload["snapshot_id"]
        if not isinstance(snapshot_id, str) or len(snapshot_id) != 36:
            raise ValueError("invalid snapshot")
        if type(watermark) is not int or watermark < 0 or not isinstance(after, list) or len(after) != 2:
            raise ValueError("invalid bounds")
        if type(after[0]) is not int or not 0 <= after[0] <= watermark or not isinstance(after[1], str):
            raise ValueError("invalid position")
        if datetime.fromisoformat(expires) <= datetime.now(UTC):
            raise ValueError("expired")
        return watermark, tuple(after), expires, snapshot_id
    except (ValueError, TypeError, KeyError, OverflowError, binascii.Error):
        raise HTTPException(409, "expired or incompatible cursor") from None


async def _source_lines(db, tenant_id, project_id, watermark, after, limit):
    cutoff = datetime.fromtimestamp(watermark / 1_000_000, UTC)
    project_filter = UsageLog.project_id == project_id if project_id is not None else UsageLog.project_id.is_(None)
    usage_query = select(UsageLog).where(UsageLog.org_id == tenant_id, project_filter, UsageLog.timestamp <= cutoff)
    usage_cursor = _cursor_filter(UsageLog.timestamp, UsageLog.id, "usage:", after)
    if usage_cursor is not None:
        usage_query = usage_query.where(usage_cursor)
    usage_rows = (await db.scalars(usage_query.order_by(UsageLog.timestamp, UsageLog.id).limit(limit + 1))).all()

    attribution = MeteringAttempt.attribution_snapshot["project_attribution"]["project_id"].as_string()
    attempt_scope = attribution == project_id if project_id is not None else attribution.is_(None)
    attempts_query = select(MeteringAttempt).where(MeteringAttempt.tenant_id == tenant_id, attempt_scope, MeteringAttempt.created_at <= cutoff)
    attempts_cursor = _cursor_filter(MeteringAttempt.created_at, MeteringAttempt.request_id, "attempt:", after)
    if attempts_cursor is not None:
        attempts_query = attempts_query.where(attempts_cursor)
    attempts = (await db.scalars(attempts_query.order_by(MeteringAttempt.created_at, MeteringAttempt.request_id).limit(limit + 1))).all()

    trusted_usage = (
        select(
            UsageLog.org_id,
            UsageLog.request_id,
            func.min(UsageLog.project_id).label("project_id"),
            func.min(UsageLog.agent_run_id).label("run_id"),
            func.min(UsageLog.user_id).label("user_id"),
        )
        .where(UsageLog.org_id == tenant_id)
        .group_by(UsageLog.org_id, UsageLog.request_id)
        .having(func.count() == 1)
        .subquery()
    )

    def accounting_query(*entities):
        return (
            select(*entities)
            .select_from(BudgetSettlementReceipt)
            .outerjoin(
                MeteringAttempt,
                and_(MeteringAttempt.tenant_id == BudgetSettlementReceipt.org_id, MeteringAttempt.request_id == BudgetSettlementReceipt.request_id),
            )
            .outerjoin(
                trusted_usage,
                and_(trusted_usage.c.org_id == BudgetSettlementReceipt.org_id, trusted_usage.c.request_id == BudgetSettlementReceipt.request_id),
            )
        )

    def accounting_scope(project):
        return or_(
            and_(MeteringAttempt.request_id.is_not(None), attribution.is_not_distinct_from(project)),
            and_(
                MeteringAttempt.request_id.is_(None),
                trusted_usage.c.request_id.is_not(None),
                trusted_usage.c.user_id == BudgetSettlementReceipt.user_id,
                trusted_usage.c.project_id.is_not_distinct_from(project),
            ),
        )

    run_id = case(
        (MeteringAttempt.request_id.is_not(None), MeteringAttempt.attribution_snapshot["project_attribution"]["run_id"].as_string()),
        else_=trusted_usage.c.run_id,
    )
    correction_credit = (
        accounting_query(func.coalesce(func.sum(BudgetPricingCorrection.credit_usd), Decimal(0)))
        .join(
            BudgetPricingCorrection,
            and_(
                BudgetPricingCorrection.org_id == BudgetSettlementReceipt.org_id,
                BudgetPricingCorrection.request_id == BudgetSettlementReceipt.request_id,
            ),
        )
        .where(
            BudgetPricingCorrection.org_id == UsageLog.org_id,
            BudgetPricingCorrection.request_id == UsageLog.request_id,
            accounting_scope(UsageLog.project_id),
        )
        .correlate(UsageLog)
        .scalar_subquery()
    )
    original_by_id = {}
    if usage_rows:
        original_costs = await db.execute(
            select(UsageLog.id, UsageLog.cost_usd + correction_credit).where(UsageLog.id.in_([row.id for row in usage_rows]))
        )
        original_by_id = dict(original_costs.all())
    rows = [
        _line(
            tenant_id,
            project_id,
            f"usage:{row.id}",
            row.timestamp,
            line_id=f"usage:{row.id}",
            request_id=row.request_id,
            run_id=row.agent_run_id,
            attempt_id=row.request_id,
            basis="metered",
            amount=original_by_id[row.id],
        )
        for row in usage_rows
    ]
    rows.extend(
        _line(
            tenant_id,
            project_id,
            f"attempt:{row.request_id}",
            row.created_at,
            line_id=f"attempt:{row.request_id}",
            request_id=row.request_id,
            run_id=(row.attribution_snapshot.get("project_attribution") or {}).get("run_id"),
            attempt_id=row.request_id,
            basis="estimated",
            amount=row.quote_snapshot.get("total_usd"),
        )
        for row in attempts
    )

    pending_query = select(MeteringAttempt).where(
        MeteringAttempt.tenant_id == tenant_id,
        attempt_scope,
        MeteringAttempt.created_at <= cutoff,
        ~select(UsageLog.id)
        .where(
            UsageLog.org_id == MeteringAttempt.tenant_id,
            UsageLog.request_id == MeteringAttempt.request_id,
            project_filter,
            UsageLog.timestamp <= cutoff,
        )
        .exists(),
    )
    pending_cursor = _cursor_filter(MeteringAttempt.created_at, MeteringAttempt.request_id, "unmetered:", after)
    if pending_cursor is not None:
        pending_query = pending_query.where(pending_cursor)
    pending = (await db.scalars(pending_query.order_by(MeteringAttempt.created_at, MeteringAttempt.request_id).limit(limit + 1))).all()
    rows.extend(
        _line(
            tenant_id,
            project_id,
            f"unmetered:{row.request_id}",
            row.created_at,
            line_id=f"unmetered:{row.request_id}",
            request_id=row.request_id,
            run_id=(row.attribution_snapshot.get("project_attribution") or {}).get("run_id"),
            attempt_id=row.request_id,
            basis="metered",
            amount=None,
        )
        for row in pending
    )

    settlement_query = accounting_query(BudgetSettlementReceipt, run_id).where(
        BudgetSettlementReceipt.org_id == tenant_id, accounting_scope(project_id), BudgetSettlementReceipt.created_at <= cutoff
    )
    settled_cursor = _cursor_filter(BudgetSettlementReceipt.created_at, BudgetSettlementReceipt.request_id, "settled:", after)
    if settled_cursor is not None:
        settlement_query = settlement_query.where(settled_cursor)
    settled = (
        await db.execute(settlement_query.order_by(BudgetSettlementReceipt.created_at, BudgetSettlementReceipt.request_id).limit(limit + 1))
    ).all()
    rows.extend(
        _line(
            tenant_id,
            project_id,
            f"settled:{receipt.request_id}",
            receipt.created_at,
            line_id=f"settled:{receipt.request_id}",
            request_id=receipt.request_id,
            run_id=settlement_run_id,
            attempt_id=receipt.request_id,
            basis="settled",
            amount=receipt.cost_usd,
        )
        for receipt, settlement_run_id in settled
    )
    correction_query = (
        accounting_query(BudgetPricingCorrection, run_id)
        .join(
            BudgetPricingCorrection,
            and_(
                BudgetPricingCorrection.org_id == BudgetSettlementReceipt.org_id,
                BudgetPricingCorrection.request_id == BudgetSettlementReceipt.request_id,
            ),
        )
        .where(BudgetPricingCorrection.org_id == tenant_id, accounting_scope(project_id), BudgetPricingCorrection.created_at <= cutoff)
    )
    for basis, prefix in (
        ("metered", "correction-metered:"),
        ("settled", "correction-settled:"),
    ):
        if basis == "metered":
            query = correction_query.join(
                UsageLog, and_(UsageLog.org_id == BudgetPricingCorrection.org_id, UsageLog.request_id == BudgetPricingCorrection.request_id)
            ).where(project_filter)
            query = query.add_columns(UsageLog.id)
        else:
            query = correction_query.add_columns(BudgetSettlementReceipt.request_id)
        correction_key = BudgetPricingCorrection.correction_id + ":" + BudgetPricingCorrection.request_id
        correction_cursor = _cursor_filter(BudgetPricingCorrection.created_at, correction_key, prefix, after)
        if correction_cursor is not None:
            query = query.where(correction_cursor)
        corrections = (await db.execute(query.order_by(BudgetPricingCorrection.created_at, correction_key).limit(limit + 1))).all()
        rows.extend(
            _line(
                tenant_id,
                project_id,
                f"{prefix}{correction.correction_id}:{correction.request_id}",
                correction.created_at,
                line_id=f"{prefix}{correction.correction_id}:{correction.request_id}",
                adjustment_of=f"usage:{original_id}" if basis == "metered" else f"settled:{original_id}",
                request_id=correction.request_id,
                run_id=correction_run_id,
                attempt_id=correction.request_id,
                basis=basis,
                amount=-correction.credit_usd,
            )
            for correction, correction_run_id, original_id in corrections
        )
    rows.sort(key=lambda item: (item["source_sequence"], item["source_event_id"]))
    return rows[:limit], len(rows) <= limit


async def _freeze_snapshot(db, scope):
    engine = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind
    snapshot_id = str(uuid4())
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=15)
    watermark = _position(now, "")[0]
    async with engine.connect() as connection:
        async with connection.begin():
            expired = select(UsageExportSnapshot.id).where(UsageExportSnapshot.expires_at <= now)
            await connection.execute(delete(UsageExportSnapshotLine).where(UsageExportSnapshotLine.snapshot_id.in_(expired)))
            await connection.execute(delete(UsageExportSnapshot).where(UsageExportSnapshot.expires_at <= now))
        if connection.dialect.name == "postgresql":
            connection = await connection.execution_options(isolation_level="REPEATABLE READ")
        async with async_sessionmaker(connection, expire_on_commit=False)() as snapshot_db, snapshot_db.begin():
            snapshot_db.add(UsageExportSnapshot(id=snapshot_id, scope=list(scope), high_watermark=watermark, expires_at=expires_at))
            await snapshot_db.flush()
            after = None
            while True:
                items, complete = await _source_lines(snapshot_db, scope[0], scope[1], watermark, after, 500)
                if items:
                    await snapshot_db.execute(
                        insert(UsageExportSnapshotLine),
                        [
                            {
                                "snapshot_id": snapshot_id,
                                "source_sequence": item["source_sequence"],
                                "source_event_id": item["source_event_id"],
                                "item": item,
                            }
                            for item in items
                        ],
                    )
                    after = (items[-1]["source_sequence"], items[-1]["source_event_id"])
                if complete:
                    break
    return watermark, expires_at.isoformat(), snapshot_id


async def export_page(db, *, tenant_id, project_id, source_stream, policy_revision, limit, cursor, secret):
    if not secret:
        raise HTTPException(503, "source unavailable")
    scope = (tenant_id, project_id, source_stream, policy_revision, limit)
    if cursor is None:
        try:
            async with timeout(25):
                watermark, expires, snapshot_id = await _freeze_snapshot(db, scope)
        except TimeoutError:
            raise HTTPException(503, "source unavailable") from None
        after = None
    else:
        watermark, after, expires, snapshot_id = _read_cursor(cursor, secret, scope)
    snapshot = await db.get(UsageExportSnapshot, snapshot_id)
    if snapshot is None or snapshot.scope != list(scope) or snapshot.high_watermark != watermark:
        raise HTTPException(409, "expired or incompatible cursor")
    query = select(UsageExportSnapshotLine.item).where(UsageExportSnapshotLine.snapshot_id == snapshot_id)
    if after is not None:
        query = query.where(
            or_(
                UsageExportSnapshotLine.source_sequence > after[0],
                and_(UsageExportSnapshotLine.source_sequence == after[0], UsageExportSnapshotLine.source_event_id > after[1]),
            )
        )
    rows = (await db.scalars(query.order_by(UsageExportSnapshotLine.source_sequence, UsageExportSnapshotLine.source_event_id).limit(limit + 1))).all()
    items, complete = rows[:limit], len(rows) <= limit
    position = (items[-1]["source_sequence"], items[-1]["source_event_id"]) if items else after
    if not complete and position is None:
        raise HTTPException(503, "source unavailable")
    return {
        "schema_version": SCHEMA_VERSION,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "source_stream": source_stream,
        "source_revision": SOURCE_REVISION,
        "policy_revision": policy_revision,
        "items": items,
        "next_cursor": None
        if complete
        else _sign_cursor(
            {
                "version": SCHEMA_VERSION,
                "source_revision": SOURCE_REVISION,
                "scope": scope,
                "watermark": watermark,
                "after": position,
                "expires": expires,
                "snapshot_id": snapshot_id,
            },
            secret,
        ),
        "high_watermark": watermark,
        "complete": complete,
    }


@router.get("/usage-export")
async def usage_export(
    request: Request,
    product_id: str | None = None,
    project_id: str | None = None,
    source_stream: str = "project",
    limit: int = Query(50, ge=1, le=500),
    cursor: str | None = None,
    delegation_id: str | None = Header(default=None, alias="X-L5-Delegation-ID"),
    insights_policy: str | None = Header(default=None, alias="X-ADP-Insights-Policy"),
    db: AsyncSession = Depends(get_db),
):
    actor = service_actor(request)
    require_service_operation(request, "internal:insights:usage-export")
    if insights_policy and (delegation_id or source_stream != "project"):
        _denied()

    async def current_scope():
        if insights_policy:
            from src.products.insights_native_policy import native_policy_scope

            return await native_policy_scope(db, actor, insights_policy, product_id, project_id, "adp.usage")
        grant = await service_product_scope(db, actor, delegation_id, product_id, project_id, "product:read")
        if grant is None:
            _denied()
        return (grant.id, grant.tenant_id, grant.revision, grant.binding_generation, tuple(grant.operations), tuple(grant.sources))

    if source_stream == "project" and product_id and project_id:
        grant_scope = await current_scope()
        tenant_id = grant_scope[1]
        policy_revision = f"delegation:{grant_scope[0]}:{grant_scope[2]}"
        if insights_policy:
            policy_revision = "insights-policy:" + hashlib.sha256(json.dumps(grant_scope).encode()).hexdigest()
    elif source_stream == "tenant-reconciliation" and not product_id and not project_id:
        if "internal:insights:usage-reconcile" not in actor.credential_scopes or not actor.org_id or actor.org_id.startswith("__"):
            _denied()
        tenant_id = actor.org_id
        policy_revision = "tenant-reconciliation-v1"
    else:
        raise HTTPException(422, "invalid usage export scope")
    await db.rollback()
    page = await export_page(
        db,
        tenant_id=tenant_id,
        project_id=project_id,
        source_stream=source_stream,
        policy_revision=policy_revision,
        limit=limit,
        cursor=cursor,
        secret=get_settings().token_secret_key,
    )
    if source_stream == "project":
        if await current_scope() != grant_scope:
            _denied()
    elif "internal:insights:usage-reconcile" not in actor.credential_scopes:
        _denied()
    return page
