"""Bounded, read-only source facts for authorized Insights export."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from asyncio import timeout
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import and_, delete, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.l5_product_routes import service_actor
from src.internal.service_authorization import require_service_operation
from src.orchestration.models import (
    OrchestrationAction,
    OrchestrationDecision,
    OrchestrationExecution,
    OrchestrationFlow,
    OrchestrationNode,
    OrchestrationPullRequestBinding,
)
from src.orchestration.run_reports import OrchestrationRunReport
from src.products.models import ProductProjectBinding
from src.products.routes import scoped_product
from src.shared.config import get_settings
from src.shared.database import get_db
from src.shared.models.budget import UsageExportSnapshot, UsageExportSnapshotLine

SOURCE_VERSION = "lineage-source-v1"
router = APIRouter(prefix="/service/v1/insights", tags=["service-insights"], dependencies=[Depends(verify_internal_or_irsa)])


def _instant(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _page(query, model, kind, after, watermark, identifier, limit):
    query = query.where(model.created_at <= watermark)
    if after is not None:
        previous_time = datetime.fromisoformat(after[0].replace("Z", "+00:00"))
        query = query.where(
            or_(
                model.created_at > previous_time,
                and_(model.created_at == previous_time, kind > after[1]),
                and_(model.created_at == previous_time, kind == after[1], identifier > after[2]),
            )
        )
    return query.order_by(model.created_at, identifier).limit(limit + 1)


async def source_items(db, *, tenant_id, project_id, after=None, watermark=None, limit=500):
    """Page retained engine facts; the caller must authorize the exact source scope.

    A null Project is a separate tenant-reconciliation stream, never an
    implicit grant to read all Projects. No credentials or report spools leave
    the engine; run report snapshots and sanitized receipts are source-owned.
    """
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("invalid source page limit")
    watermark = watermark or datetime.now(UTC)
    if after is not None and (not isinstance(after, list | tuple) or len(after) != 3):
        raise ValueError("invalid source position")
    scope = [OrchestrationFlow.org_id == tenant_id]
    scope.append(OrchestrationFlow.project_id.is_(None) if project_id is None else OrchestrationFlow.project_id == project_id)
    items = []

    def add(kind, row, flow, node_id=None, **payload):
        items.append(
            {
                "record_type": kind,
                "record_id": row.run_id if kind == "run_report" else row.id,
                "event_time": _instant(row.created_at).isoformat().replace("+00:00", "Z"),
                "tenant_id": flow.org_id,
                "project_id": flow.project_id,
                "product_id": flow.product_id,
                "flow_id": flow.id,
                "node_id": node_id,
                "payload": payload,
            }
        )

    flows = _page(select(OrchestrationFlow), OrchestrationFlow, "flow", after, watermark, OrchestrationFlow.id, limit)
    for flow in (await db.scalars(flows.where(*scope))).all():
        add("flow", flow, flow, title=flow.title, slug=flow.slug, state=flow.state, intent_ref=flow.intent_ref)

    nodes = select(OrchestrationNode, OrchestrationFlow).join(
        OrchestrationFlow, and_(OrchestrationNode.flow_id == OrchestrationFlow.id, OrchestrationNode.org_id == OrchestrationFlow.org_id)
    )
    nodes = _page(nodes.where(*scope), OrchestrationNode, "node", after, watermark, OrchestrationNode.id, limit)
    for node, flow in (await db.execute(nodes)).all():
        add(
            "node",
            node,
            flow,
            node.id,
            title=node.title,
            node_kind=node.kind,
            issue_ref=node.issue_ref,
            repository_identity=node.repository_identity,
            provider_repository_id=node.provider_repository_id,
            repository_connection=node.repository_connection,
            lineage=node.lineage,
            epic_ref=node.epic_ref,
            wave_ref=node.wave_ref,
            node_ref=node.node_ref,
        )

    sources = (
        ("decision", OrchestrationDecision),
        ("execution", OrchestrationExecution),
        ("run_report", OrchestrationRunReport),
    )
    for kind, model in sources:
        identifier = model.run_id if kind == "run_report" else model.id
        query = select(model, OrchestrationFlow).join(
            OrchestrationFlow, and_(model.flow_id == OrchestrationFlow.id, model.org_id == OrchestrationFlow.org_id)
        )
        query = _page(query.where(*scope), model, kind, after, watermark, identifier, limit)
        for row, flow in (await db.execute(query)).all():
            if kind == "decision":
                add(
                    kind,
                    row,
                    flow,
                    row.node_id,
                    decision_kind=row.kind,
                    actor_kind=row.actor_kind,
                    actor_role=row.actor_role,
                    from_state=row.from_state,
                    to_state=row.to_state,
                    rejection_reason=row.rejection_reason,
                    reason=row.reason,
                )
            elif kind == "execution":
                add(
                    kind,
                    row,
                    flow,
                    row.node_id,
                    cycle=row.cycle,
                    attempts=row.attempts,
                    status=row.status,
                    phase=row.phase,
                    revision=row.revision,
                    accepted_plan_version=row.accepted_plan_version,
                    handoff_receipt_ref=row.handoff_receipt_ref,
                )
            else:
                add(
                    kind,
                    row,
                    flow,
                    row.node_id,
                    attempt=row.attempt,
                    persona=row.persona,
                    task_board_snapshot=row.task_board_snapshot,
                    candidate_pr=row.candidate_pr,
                    binding_receipt=row.binding_receipt,
                    worker_receipt=row.worker_receipt,
                    terminal_receipt=row.terminal_receipt,
                    review_receipt=row.review_receipt,
                    operations_report_receipt=row.operations_report_receipt,
                )

    bindings = (
        select(OrchestrationPullRequestBinding, OrchestrationNode, OrchestrationFlow)
        .join(
            OrchestrationNode,
            and_(OrchestrationPullRequestBinding.node_id == OrchestrationNode.id, OrchestrationPullRequestBinding.org_id == OrchestrationNode.org_id),
        )
        .join(OrchestrationFlow, and_(OrchestrationNode.flow_id == OrchestrationFlow.id, OrchestrationNode.org_id == OrchestrationFlow.org_id))
    )
    bindings = _page(
        bindings.where(*scope), OrchestrationPullRequestBinding, "pr_binding", after, watermark, OrchestrationPullRequestBinding.id, limit
    )
    for binding, node, flow in (await db.execute(bindings)).all():
        add(
            "pr_binding",
            binding,
            flow,
            node.id,
            run_id=binding.run_id,
            attempt=binding.attempt,
            role=binding.role,
            state=binding.state,
            revision=binding.revision,
            repo=binding.repo,
            pr_number=binding.pr_number,
            head_sha=binding.head_sha,
            provider_pr_node_id=binding.provider_pr_node_id,
            provider_repository_id=binding.provider_repository_id,
            provider=binding.provider,
        )

    actions = (
        select(OrchestrationAction, OrchestrationExecution, OrchestrationFlow)
        .join(
            OrchestrationExecution,
            and_(OrchestrationAction.execution_id == OrchestrationExecution.id, OrchestrationAction.org_id == OrchestrationExecution.org_id),
        )
        .join(
            OrchestrationFlow, and_(OrchestrationExecution.flow_id == OrchestrationFlow.id, OrchestrationExecution.org_id == OrchestrationFlow.org_id)
        )
    )
    actions = _page(
        actions.where(*scope, OrchestrationAction.org_id == tenant_id), OrchestrationAction, "action", after, watermark, OrchestrationAction.id, limit
    )
    for action, execution, flow in (await db.execute(actions)).all():
        add(
            "action",
            action,
            flow,
            execution.node_id,
            execution_id=execution.id,
            attempt=action.attempt,
            action_kind=action.kind,
            status=action.status,
            artifact_ref=action.artifact_ref,
            receipt_ref=action.receipt_ref,
            detail=action.detail,
            observed_at=_instant(action.observed_at).isoformat() if action.observed_at else None,
        )
    return sorted(
        items,
        key=lambda item: (datetime.fromisoformat(item["event_time"].replace("Z", "+00:00")), item["record_type"], item["record_id"]),
    )[:limit]


def _sign_cursor(payload, secret):
    encoded = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    return encoded + "." + hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()


def _read_cursor(cursor, secret, scope):
    try:
        if len(cursor) > 2048:
            raise ValueError("oversized cursor")
        encoded, signature = cursor.split(".", 1)
        expected = hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("invalid signature")
        payload = json.loads(base64.urlsafe_b64decode(encoded + "=="))
        if payload["version"] != SOURCE_VERSION or payload["scope"] != list(scope):
            raise ValueError("incompatible scope")
        if (
            not isinstance(payload["snapshot_id"], str)
            or len(payload["snapshot_id"]) != 36
            or not isinstance(payload["after"], list)
            or len(payload["after"]) != 2
            or type(payload["after"][0]) is not int
            or not isinstance(payload["after"][1], str)
            or type(payload["watermark"]) is not int
            or payload["watermark"] < 0
            or payload["after"][0] > payload["watermark"]
            or datetime.fromisoformat(payload["expires"]) <= datetime.now(UTC)
        ):
            raise ValueError("expired or invalid cursor")
        return payload
    except (ValueError, TypeError, KeyError, OverflowError, binascii.Error):
        raise HTTPException(409, "expired or incompatible cursor") from None


async def _freeze_snapshot(db, scope):
    engine = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind
    now = datetime.now(UTC)
    watermark = int(now.timestamp() * 1_000_000)
    snapshot_id = str(uuid4())
    expires_at = now + timedelta(minutes=15)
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
                items = await source_items(snapshot_db, tenant_id=scope[0], project_id=scope[1], after=after, watermark=now, limit=500)
                if items:
                    lines = []
                    for item in items:
                        instant = datetime.fromisoformat(item["event_time"].replace("Z", "+00:00"))
                        lines.append(
                            {
                                "snapshot_id": snapshot_id,
                                "source_sequence": int(instant.timestamp() * 1_000_000),
                                "source_event_id": item["record_type"] + ":" + item["record_id"],
                                "item": item,
                            }
                        )
                    await snapshot_db.execute(insert(UsageExportSnapshotLine), lines)
                    last = items[-1]
                    after = (last["event_time"], last["record_type"], last["record_id"])
                if len(items) < 500:
                    break
    return snapshot_id, watermark, expires_at


async def export_page(db, *, tenant_id, project_id, source_stream, policy_revision, limit, cursor, secret):
    if type(limit) is not int or not 1 <= limit <= 500:
        raise HTTPException(422, "invalid source page limit")
    if not secret:
        raise HTTPException(503, "source unavailable")
    scope = (tenant_id, project_id, source_stream, policy_revision, limit)
    if cursor is None:
        try:
            async with timeout(25):
                snapshot_id, watermark, expires_at = await _freeze_snapshot(db, scope)
        except TimeoutError:
            raise HTTPException(503, "source unavailable") from None
        after = None
    else:
        payload = _read_cursor(cursor, secret, scope)
        snapshot_id, watermark = payload["snapshot_id"], payload["watermark"]
        after = tuple(payload["after"])
        expires_at = datetime.fromisoformat(payload["expires"])
    snapshot = await db.get(UsageExportSnapshot, snapshot_id)
    if snapshot is None or snapshot.scope != list(scope) or snapshot.high_watermark != watermark:
        raise HTTPException(409, "expired or incompatible cursor")
    query = select(UsageExportSnapshotLine).where(UsageExportSnapshotLine.snapshot_id == snapshot_id)
    if after is not None:
        query = query.where(
            or_(
                UsageExportSnapshotLine.source_sequence > after[0],
                and_(UsageExportSnapshotLine.source_sequence == after[0], UsageExportSnapshotLine.source_event_id > after[1]),
            )
        )
    rows = (await db.scalars(query.order_by(UsageExportSnapshotLine.source_sequence, UsageExportSnapshotLine.source_event_id).limit(limit + 1))).all()
    items = [row.item for row in rows[:limit]]
    complete = len(rows) <= limit
    position = (rows[limit - 1].source_sequence, rows[limit - 1].source_event_id) if not complete else None
    return {
        "schema_version": SOURCE_VERSION,
        "tenant_id": tenant_id,
        "project_id": project_id,
        "source_stream": source_stream,
        "policy_revision": policy_revision,
        "items": items,
        "next_cursor": None
        if complete
        else _sign_cursor(
            {
                "version": SOURCE_VERSION,
                "scope": scope,
                "snapshot_id": snapshot_id,
                "watermark": watermark,
                "after": position,
                "expires": expires_at.isoformat(),
            },
            secret,
        ),
        "high_watermark": datetime.fromtimestamp(watermark / 1_000_000, UTC).isoformat().replace("+00:00", "Z"),
        "complete": complete,
    }


def _denied():
    raise HTTPException(403, "access denied")


async def _project_scope(db, actor, delegation_id, product_id, project_id):
    try:
        grant, _, _ = await scoped_product(db, actor, product_id, project_id, delegation_id)
    except HTTPException as error:
        if error.status_code == 404:
            _denied()
        raise
    if "adp.delivery" not in grant.sources:
        _denied()
    binding = (
        await db.execute(
            select(ProductProjectBinding.id, ProductProjectBinding.relationship_revision).where(
                ProductProjectBinding.tenant_id == grant.tenant_id,
                ProductProjectBinding.product_id == product_id,
                ProductProjectBinding.project_id == project_id,
                ProductProjectBinding.valid_to.is_(None),
            )
        )
    ).one_or_none()
    if binding is None:
        _denied()
    return (grant.id, grant.tenant_id, grant.revision, grant.binding_generation, tuple(grant.operations), tuple(grant.sources), *binding)


@router.get("/export")
async def lineage_export(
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
    require_service_operation(request, "internal:insights:lineage-export")
    if insights_policy and (delegation_id or source_stream != "project"):
        _denied()

    async def current_scope():
        if insights_policy:
            from src.products.insights_native_policy import native_policy_scope

            return await native_policy_scope(db, actor, insights_policy, product_id, project_id, "adp.delivery")
        return await _project_scope(db, actor, delegation_id, product_id, project_id)

    if source_stream == "project" and product_id and project_id:
        grant_scope = await current_scope()
        tenant_id = grant_scope[1]
        policy_revision = f"delegation:{grant_scope[0]}:{grant_scope[2]}:{grant_scope[3]}:relationship:{grant_scope[6]}:{grant_scope[7]}"
        if insights_policy:
            policy_revision = "insights-policy:" + hashlib.sha256(json.dumps(grant_scope).encode()).hexdigest()
    elif source_stream == "tenant-reconciliation" and not product_id and not project_id:
        if "internal:insights:lineage-reconcile" not in actor.credential_scopes or not actor.org_id or actor.org_id.startswith("__"):
            _denied()
        tenant_id = actor.org_id
        policy_revision = "tenant-reconciliation-v1"
    else:
        raise HTTPException(422, "invalid lineage export scope")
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
        await db.rollback()
        current = await current_scope()
        if current != grant_scope:
            _denied()
    elif "internal:insights:lineage-reconcile" not in actor.credential_scopes:
        _denied()
    return page
