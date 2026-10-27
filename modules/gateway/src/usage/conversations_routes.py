"""My conversations (#9026, epic #9023): one entry per logical conversation, newest activity first.

Groups the owner's ``usage_logs`` rows by the conversation identity the proxy records (#9024):
``harness`` + ``conversation_id``. Rows the harness gave no id are kept visible as one
"untracked" bucket per harness per day. Identity spans the caller's own rows and the rows a Dev
Box wrote for them under the guest identity (``owner_user_id``), and both user records a GitHub
login can carry today (the JWT subject and the tenant member row).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import boto3
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy import String, and_, func, literal_column, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.chat_logging.config import get_chat_logging_settings
from src.proxy.client_tool import KNOWN_CLIENT_TOOLS
from src.proxy.conversation_identity import ORIGIN_DEV_BOX, ORIGIN_DIRECT
from src.shared.database import get_db
from src.shared.models.usage import UsageLog
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/v1/me/conversations", tags=["conversations"])
NO_CACHE = {"Cache-Control": "no-store"}
UNTRACKED_PREFIX = "untracked:"
CHAT_LOG_MAX_BYTES = 1024 * 1024
#: Without `since`, the list looks this far back; older conversations are reachable with an explicit `since`.
DEFAULT_WINDOW_DAYS = 30
TURN_TEXT_CHARS = 20_000


def conversation_key():
    """The grouping key: the recorded id, else one bucket per day of untracked turns.

    The prefix is an inline literal, not a bind parameter: Postgres compares a GROUP BY expression with the
    SELECT expression textually, and two bound copies of the same string ($1 vs $4) do not match
    ("must appear in the GROUP BY clause", dev 2026-10-27). Callers also reuse one instance per query.
    """
    return func.coalesce(UsageLog.conversation_id, literal_column(f"'{UNTRACKED_PREFIX}'") + func.cast(func.date(UsageLog.timestamp), String))


async def owner_identities(db: AsyncSession, context: TokenContext) -> set[str]:
    """The user ids whose rows belong to this caller: the JWT subject and the tenant member row."""
    identities = {context.user_id}
    try:
        from src.crew.proxy import resolve_crew_owner

        identities.add((await resolve_crew_owner(db, context)).user_id)
    except HTTPException:
        pass  # not a tenant member row yet: only the subject's own rows
    return identities


def _owned(identities: set[str], context: TokenContext):
    """Rows that belong to the caller.

    Their own rows carry their tenant. Rows a Dev Box wrote for them carry the guest identity's tenant
    (``__platform__`` on dev, 2026-10-27) with the owner's member id in ``owner_user_id`` — that id is a
    tenant-scoped ``users.id``, so matching it needs no org predicate. Rows the proxy never labelled
    (before the capture shipped) have no harness and are not conversations.
    """
    ids = sorted(identities)
    return (
        UsageLog.harness.is_not(None),
        or_(and_(UsageLog.org_id == context.org_id, UsageLog.user_id.in_(ids)), UsageLog.owner_user_id.in_(ids)),
    )


def _valid_harness(value: str | None) -> bool:
    return value is None or value in KNOWN_CLIENT_TOOLS


@router.get("")
async def list_conversations(
    context: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    before: Annotated[datetime | None, Query(description="Return conversations whose last activity is before this instant")] = None,
    harness: Annotated[str | None, Query()] = None,
    origin: Annotated[str | None, Query()] = None,
    since: Annotated[datetime | None, Query(description="Ignore conversations whose last activity is before this instant")] = None,
) -> JSONResponse:
    if not _valid_harness(harness) or origin not in (None, ORIGIN_DEV_BOX, ORIGIN_DIRECT):
        raise HTTPException(400, detail={"error": "invalid_filter"})
    identities = await owner_identities(db, context)
    key_expr = conversation_key()
    key = key_expr.label("key")
    last = func.max(UsageLog.timestamp).label("last_activity_at")
    grouped = (
        select(
            UsageLog.harness.label("harness"),
            key,
            func.min(UsageLog.timestamp).label("started_at"),
            last,
            func.count().label("turns"),
            func.sum(UsageLog.cost_usd).label("cost_usd"),
            func.max(UsageLog.origin).label("origin"),
        )
        .where(*_owned(identities, context))
        .group_by(UsageLog.harness, key_expr)
        .order_by(last.desc())
        .limit(limit)
    )
    if harness:
        grouped = grouped.where(UsageLog.harness == harness)
    if origin:
        grouped = grouped.where(UsageLog.origin == origin)
    window_start = since or datetime.now(UTC) - timedelta(days=DEFAULT_WINDOW_DAYS)
    # A row filter, not a HAVING: it is what lets the partial (user_id, timestamp) index bound the scan.
    grouped = grouped.where(UsageLog.timestamp >= window_start)
    if before is not None:
        grouped = grouped.having(last < before)
    rows = (await db.execute(grouped)).mappings().all()
    if not rows:
        return JSONResponse({"conversations": [], "next_before": None}, headers=NO_CACHE)
    keys = [(row["harness"], row["key"]) for row in rows]
    page_key = conversation_key()
    # Bound both follow-up queries to the page's own time span so the same index serves them.
    in_page = (tuple_(UsageLog.harness, page_key).in_(keys), UsageLog.timestamp >= min(row["started_at"] for row in rows))
    models = (
        await db.execute(
            select(UsageLog.harness, page_key.label("key"), UsageLog.model, func.count().label("n"))
            .where(*_owned(identities, context), *in_page)
            .group_by(UsageLog.harness, page_key, UsageLog.model)
        )
    ).all()
    # One title per conversation — its earliest — chosen in SQL instead of shipping every row.
    ranked = (
        select(
            UsageLog.harness.label("harness"),
            page_key.label("key"),
            UsageLog.conversation_title.label("title"),
            func.row_number().over(partition_by=(UsageLog.harness, page_key), order_by=UsageLog.timestamp.asc()).label("rank"),
        )
        .where(*_owned(identities, context), *in_page, UsageLog.conversation_title.is_not(None))
        .subquery()
    )
    titles = (await db.execute(select(ranked.c.harness, ranked.c.key, ranked.c.title).where(ranked.c.rank == 1))).all()
    models_by: dict[tuple, list[tuple[str, int]]] = {}
    for h, k, model, n in models:
        models_by.setdefault((h, k), []).append((model, n))
    title_by: dict[tuple, str] = {(h, k): title for h, k, title in titles}
    conversations = []
    for row in rows:
        pair = (row["harness"], row["key"])
        untracked = str(row["key"]).startswith(UNTRACKED_PREFIX)
        conversations.append(
            {
                "harness": row["harness"],
                "conversation_id": row["key"],
                "untracked": untracked,
                "origin": row["origin"],
                "title": title_by.get(pair) or ("Untracked turns" if untracked else "Untitled conversation"),
                "started_at": _iso(row["started_at"]),
                "last_activity_at": _iso(row["last_activity_at"]),
                "turns": int(row["turns"]),
                "models": [m for m, _n in sorted(models_by.get(pair, []), key=lambda item: -item[1])],
                "cost_usd": float(row["cost_usd"] or 0),
            }
        )
    next_before = conversations[-1]["last_activity_at"] if len(conversations) == limit else None
    return JSONResponse({"conversations": conversations, "next_before": next_before}, headers=NO_CACHE)


@router.get("/{harness}/{conversation_id}/turns")
async def conversation_turns(
    harness: str,
    conversation_id: str,
    context: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    if harness not in KNOWN_CLIENT_TOOLS or not 1 <= len(conversation_id) <= 128:
        raise HTTPException(404, detail={"error": "conversation_not_found"})
    identities = await owner_identities(db, context)
    rows = (
        await db.execute(
            select(
                UsageLog.request_id,
                UsageLog.timestamp,
                UsageLog.model,
                UsageLog.chat_log_s3_key,
                UsageLog.conversation_title,
                UsageLog.input_tokens,
                UsageLog.output_tokens,
                UsageLog.cost_usd,
            )
            .where(*_owned(identities, context), UsageLog.harness == harness, conversation_key() == conversation_id)
            .order_by(UsageLog.timestamp.desc())
            .limit(200)
        )
    ).all()
    if not rows:
        raise HTTPException(404, detail={"error": "conversation_not_found"})
    latest_logged = next((row for row in rows if row.chat_log_s3_key), None)
    turns: list[dict[str, Any]] = []
    content_available = False
    # Why the content is missing, so the page can say so instead of showing an empty drawer:
    #   not_logged — chat logging kept no object for these requests;
    #   not_retained — the log exists but the scrubber dropped the body (size limit) or the passthrough
    #                  did not map it (dev 2026-10-27: Claude Code logs hit scrub_limit, Codex logs had 0 messages);
    #   unreadable — the object could not be fetched.
    reason = "not_logged"
    if latest_logged is not None:
        log = await run_in_threadpool(read_chat_log, latest_logged.chat_log_s3_key)
        if log is None:
            reason = "unreadable"
        else:
            turns = turns_from_chat_log(log)
            content_available = bool(turns)
            reason = "ok" if content_available else "not_retained"
    if not content_available:
        # A request timeline: one entry per request, oldest first, with what the gateway did keep.
        turns = [
            {
                "role": "request",
                "time": _iso(row.timestamp),
                "text": row.conversation_title if index == 0 and row.conversation_title else "",
                "collapsed": False,
                "model": row.model,
                "input_tokens": row.input_tokens,
                "output_tokens": row.output_tokens,
                "cost_usd": float(row.cost_usd or 0),
            }
            for index, row in enumerate(reversed(rows))
        ]
    return JSONResponse(
        {
            "turns": turns,
            "content_available": content_available,
            "content_reason": reason,
            "request_count": len(rows),
            "latest_request_id": rows[0].request_id,
        },
        headers=NO_CACHE,
    )


def read_chat_log(key: str) -> dict | None:
    """The scrubbed chat log the gateway wrote for one request, or None when unavailable."""
    settings = get_chat_logging_settings()
    if not settings.chat_logging_bucket or not key:
        return None
    try:
        client = boto3.client("s3")
        head = client.head_object(Bucket=settings.chat_logging_bucket, Key=key)
        if int(head.get("ContentLength") or 0) > CHAT_LOG_MAX_BYTES:
            return None
        body = client.get_object(Bucket=settings.chat_logging_bucket, Key=key)["Body"].read(CHAT_LOG_MAX_BYTES + 1)
        parsed = json.loads(body)
        return parsed if isinstance(parsed, dict) else None
    except Exception:  # noqa: BLE001 - a missing or unreadable log degrades to the fallback
        return None


def _block_text(content: Any) -> tuple[str, bool]:
    """(text, collapsed): text blocks joined; tool, image or reasoning blocks noted as collapsed."""
    if isinstance(content, str):
        return content, False
    if not isinstance(content, list):
        return "", False
    texts, collapsed = [], False
    for block in content:
        if isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text") and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif isinstance(block, dict):
            collapsed = True
    return "\n".join(texts), collapsed


def turns_from_chat_log(log: dict) -> list[dict[str, Any]]:
    request = log.get("request") if isinstance(log.get("request"), dict) else {}
    turns: list[dict[str, Any]] = []
    for message in request.get("messages") or []:
        if not isinstance(message, dict):
            continue
        text, collapsed = _block_text(message.get("content"))
        turns.append({"role": str(message.get("role", "user")), "time": None, "text": text[:TURN_TEXT_CHARS], "collapsed": collapsed})
    response = log.get("response") if isinstance(log.get("response"), dict) else None
    if response is not None:
        text, collapsed = _block_text(response.get("content"))
        if text or collapsed:
            turns.append({"role": "assistant", "time": _iso(_parse(log.get("timestamp"))), "text": text[:TURN_TEXT_CHARS], "collapsed": collapsed})
    return turns


def _parse(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return value if isinstance(value, datetime) else None


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()
