"""Explicitly fence an owned queued attempt that never created an index run.

Uses the same asset lock as ingestion commands. No queue replay, cost adjustment,
data deletion, or assumption that a prior completed run belongs to this attempt.
"""

import hashlib
import hmac
import json
import os
from datetime import UTC, datetime
from uuid import UUID, uuid5

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.knowledge.ingestion_callback_grant import GRANT_KEY_ENV
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/agent-context", tags=["product-context"])
HISTORY = "indexing_cancellations"


def seal(receipt):
    key = os.environ.get(GRANT_KEY_ENV, "")
    if not key:
        raise HTTPException(503, "Indexing recovery signing is unavailable")
    body = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(key.encode(), b"ingestion-cancellation-v1." + body, hashlib.sha256).hexdigest()


class CancelUnstarted(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID
    expected_attempt_id: UUID
    reason: str = Field(min_length=10, max_length=500)


async def managed_asset(asset_id, db, gateway_db, actor, *, write=False):
    from src.knowledge.routes import _authorize_read, _can_manage, _fetch_asset_by_id

    row = await _fetch_asset_by_id(db, str(asset_id))
    if row is None or not row.product_id:
        raise HTTPException(404, "Product source not found")
    access = await _authorize_read(row, actor, gateway_db, write=write)
    if not _can_manage(row, actor, access):
        raise HTTPException(403, "Only the contributor or Product owner can manage this information")
    # Product access is locked first, in the same order as indexing admission.
    return (
        (
            await db.execute(
                text(
                    """SELECT id,status,ingestion_attempt_id,metadata,updated_at FROM knowledge_assets
            WHERE id=CAST(:asset AS uuid) AND tenant_id=:tenant AND product_id=:product
              AND status!='removed'"""
                    + (" FOR UPDATE" if write else "")
                ),
                {"asset": str(asset_id), "tenant": actor.org_id, "product": row.product_id},
            )
        )
        .mappings()
        .first()
    )


async def recovery_view(row, db):
    if row is None:
        raise HTTPException(404, "Product source not found")
    attempt = row["ingestion_attempt_id"]
    run_id = str(uuid5(UUID(str(attempt)), str(row["id"]))) if attempt else None
    started = bool(run_id and await db.scalar(text("SELECT EXISTS (SELECT 1 FROM index_runs WHERE id=CAST(:run AS uuid))"), {"run": run_id}))
    plan = (row["metadata"] or {}).get("context_plan") or {}
    native = bool(attempt and isinstance(plan, dict) and plan.get("attempt_id") == str(attempt))
    return {
        "asset_id": str(row["id"]),
        "asset_status": row["status"],
        "attempt_id": str(attempt) if attempt else None,
        "run_id": run_id,
        "index_run_exists": started,
        "native_operation": native,
        "can_cancel_unstarted": bool(attempt and row["status"] in {"registered", "queued"} and not started and not native),
    }


@router.get("/assets/{asset_id}/indexing-recovery")
async def inspect_recovery(
    asset_id: UUID,
    response: Response,
    db: AsyncSession = Depends(get_agent_context_db),
    gateway_db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    return await recovery_view(await managed_asset(asset_id, db, gateway_db, actor), db)


@router.post("/assets/{asset_id}/cancel-unstarted")
async def cancel_unstarted(
    asset_id: UUID,
    body: CancelUnstarted,
    response: Response,
    db: AsyncSession = Depends(get_agent_context_db),
    gateway_db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    row = await managed_asset(asset_id, db, gateway_db, actor, write=True)
    if row is None:
        raise HTTPException(404, "Product source not found")
    metadata = dict(row["metadata"] or {})
    history = metadata.get(HISTORY, [])
    if not isinstance(history, list) or any(
        not isinstance(item, dict)
        or set(item) != {"receipt", "signature"}
        or not isinstance(item["receipt"], dict)
        or item["receipt"].get("asset_id") != str(asset_id)
        or not isinstance(item["signature"], str)
        or not hmac.compare_digest(item["signature"], seal(item["receipt"]))
        for item in history
    ):
        raise HTTPException(409, "Indexing recovery history is invalid")
    previous = next((item["receipt"] for item in history if item["receipt"].get("request_id") == str(body.request_id)), None)
    if previous:
        if (previous.get("attempt_id"), previous.get("reason"), previous.get("actor_id")) != (
            str(body.expected_attempt_id),
            body.reason,
            actor.user_id,
        ):
            raise HTTPException(409, "Recovery request was already used with different arguments")
        return previous
    view = await recovery_view(row, db)
    if view["attempt_id"] != str(body.expected_attempt_id):
        raise HTTPException(409, "Indexing attempt changed. Inspect the current attempt before cancelling.")
    if view["native_operation"]:
        raise HTTPException(409, "This attempt belongs to a native indexing operation. Use that operation's recovery gates.")
    if not view["can_cancel_unstarted"]:
        raise HTTPException(409, "This attempt has started or is terminal. Unstarted cancellation is not available.")
    if len(history) >= 50:
        raise HTTPException(409, "Indexing recovery history is full")
    receipt = {
        "request_id": str(body.request_id),
        "asset_id": str(asset_id),
        "attempt_id": view["attempt_id"],
        "run_id": view["run_id"],
        "actor_id": actor.user_id,
        "reason": body.reason,
        "fenced_at": datetime.now(UTC).isoformat(),
        "status": "cancelled_before_index_run",
        "automatic_retry": False,
        "accounting_adjusted": False,
        "worker_cleanup": "not_observed",
    }
    # Asset metadata can originate with a customer import. An unsigned value
    # must never masquerade as a successful server-side cancellation receipt.
    metadata[HISTORY] = [*history, {"receipt": receipt, "signature": seal(receipt)}]
    # authorize_ingestion holds this same row lock through each command. Either
    # create_index_run committed first (refused above), or this fence wins and
    # every later bootstrap/catalog/model/storage command rejects the old grant.
    await db.execute(
        text("""UPDATE knowledge_assets SET status='failed',
        last_error='Queued indexing cancelled by its owner before an index run started',
        ingestion_attempt_id=NULL,callback_grant_sha256=NULL,metadata=CAST(:metadata AS jsonb),updated_at=NOW()
        WHERE id=CAST(:asset AS uuid)"""),
        {"asset": str(asset_id), "metadata": json.dumps(metadata)},
    )
    await db.commit()
    return receipt
