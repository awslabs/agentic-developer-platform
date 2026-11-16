"""Product tool arguments select scope; current server membership grants it."""

import json
import re
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import text

from src.shared.identity.product_authority import stored_product_actor
from src.shared.schemas.auth import TokenContext


def requested_product(operation: str, arguments: dict) -> str | None:
    if "product_id" not in arguments:
        if operation in {"explain", "trace"} or operation == "impact" and ("diff" in arguments or "source_binding_id" in arguments):
            raise HTTPException(422, "Product operation requires product_id")
        return None
    product_id = arguments["product_id"]
    if not isinstance(product_id, str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", product_id):
        raise HTTPException(422, "invalid product_id")
    # Legacy code/graph stores have only repository-name identity. They cannot
    # express independent Product registrations, so never fall through to them.
    if operation in {"configuration_show", "configuration_configure"}:
        return product_id
    if operation in {"explain", "trace"}:
        return product_id
    if operation == "understand":
        if arguments.get("view") == "map":
            if (
                set(arguments) - {"product_id", "view", "max_nodes"}
                or type(arguments.get("max_nodes", 200)) is not int
                or not 1 <= arguments.get("max_nodes", 200) <= 200
            ):
                raise HTTPException(422, "Invalid Product map request")
            return product_id
        asset_id = arguments.get("asset_id")
        target = arguments.get("target")
        if (
            not isinstance(asset_id, str)
            or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", asset_id)
            or not isinstance(target, str)
            or not 0 < len(target) <= 512
            or arguments.get("project")
        ):
            raise HTTPException(422, "Product understand requires an asset and target, without a legacy project")
        return product_id
    if operation == "impact":
        binding_id = arguments.get("source_binding_id")
        diff = arguments.get("diff")
        if (
            not isinstance(binding_id, str)
            or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", binding_id)
            or arguments.get("target")
            or arguments.get("project")
            or not isinstance(diff, str)
            or not diff
            or len(diff.encode("utf-8")) > 32768
            or any(not isinstance(arguments.get(key), str) or not 0 < len(arguments[key]) <= 128 for key in ("base_revision", "head_revision"))
        ):
            raise HTTPException(422, "Product impact requires a binding and bounded pinned diff")
        return product_id
    if operation != "search" or arguments.get("scope", "code") not in {"code", "docs"} or arguments.get("project"):
        raise HTTPException(422, "Product knowledge supports search without a legacy project scope")
    return product_id


def product_from_body(body: bytes, path: str) -> str | None:
    try:
        packet = json.loads(body)
    except (ValueError, UnicodeError):
        return None  # Door retains responsibility for malformed non-Product calls.
    if not isinstance(packet, dict):
        return None
    if path == "/mcp/":
        if packet.get("method") != "tools/call":
            return None
        packet = packet.get("params", {})
    if not isinstance(packet, dict) or not isinstance(packet.get("arguments"), dict):
        return None
    return requested_product(packet.get("name", ""), packet["arguments"])


def product_structure_asset_from_body(body: bytes, path: str) -> str | None:
    try:
        packet = json.loads(body)
        if path == "/mcp/":
            packet = packet.get("params", {}) if packet.get("method") == "tools/call" else {}
        if (
            isinstance(packet, dict)
            and packet.get("name") == "understand"
            and isinstance(packet.get("arguments"), dict)
            and packet["arguments"].get("product_id")
        ):
            return packet["arguments"].get("asset_id")
    except (ValueError, TypeError, UnicodeError, AttributeError):
        pass
    return None


def product_impact_binding_from_body(body: bytes, path: str) -> str | None:
    try:
        packet = json.loads(body)
        if path == "/mcp/":
            packet = packet.get("params", {}) if packet.get("method") == "tools/call" else {}
        if isinstance(packet, dict) and packet.get("name") == "impact" and isinstance(packet.get("arguments"), dict):
            return packet["arguments"].get("source_binding_id")
    except (ValueError, TypeError, UnicodeError, AttributeError):
        pass
    return None


async def authorize_product(db, *, user_id: str, tenant_id: str, product_id: str):
    from src.knowledge.product_access import require_product_access

    # Identity values come only from the live run/facade principal, never tool
    # arguments or request headers. Try current Product team membership first.
    actor = TokenContext(
        user_id=user_id,
        org_id=tenant_id,
        team_id="",
        department_id="",
        account_type="human",
        expires_at=datetime.now(UTC) + timedelta(seconds=30),
    )
    try:
        return await require_product_access(db, actor, product_id, lock=True)
    except HTTPException as denied:
        if denied.status_code != 404:
            raise

        # Both Knowledge bridges already verify and lock live human workspace
        # membership; the shared helper adds only fresh platform authority.
        verified = await stored_product_actor(db, user_id=user_id, tenant_id=tenant_id)
        if not verified.is_admin:
            raise denied
        return await require_product_access(db, verified, product_id, lock=True)


async def authorize_product_structure(
    context_db, gateway_db, *, tenant_id: str, product_id: str, asset_id: str, source_binding_id: str | None = None
):
    """Recheck the source binding and revision behind a Product-only structural read."""
    from src.knowledge.product_sources import current_grant

    row = (
        (
            await context_db.execute(
                text("""SELECT product_source, metadata
        FROM knowledge_assets WHERE id=CAST(:asset AS uuid) AND tenant_id=:tenant
        AND product_id=:product AND status IN ('complete','partial') AND product_source IS NOT NULL"""),
                {"asset": asset_id, "tenant": tenant_id, "product": product_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(404, "Product structure not found")
    grant = row["product_source"]
    if source_binding_id is not None and grant.get("binding_id") != source_binding_id:
        raise HTTPException(404, "Product structure not found")
    plan = (row["metadata"] or {}).get("context_plan") or {}
    source = await current_grant(gateway_db, tenant_id, product_id, grant)
    if plan.get("binding_generation") != source.binding.generation or plan.get("source_revision") != (source.binding.observed or {}).get(
        "source_revision"
    ):
        raise HTTPException(404, "Product structure not found")


async def authorize_product_impact(context_db, gateway_db, *, tenant_id: str, product_id: str, source_binding_id: str):
    rows = (
        (
            await context_db.execute(
                text("""SELECT id::text AS asset_id FROM knowledge_assets
                WHERE tenant_id=:tenant AND product_id=:product
                AND product_source->>'binding_id'=:binding
                AND product_source IS NOT NULL AND status IN ('complete','partial')
                ORDER BY id LIMIT 2"""),
                {"tenant": tenant_id, "product": product_id, "binding": source_binding_id},
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != 1:
        raise HTTPException(404, "Product structure not found")
    await authorize_product_structure(
        context_db, gateway_db, tenant_id=tenant_id, product_id=product_id, asset_id=rows[0]["asset_id"], source_binding_id=source_binding_id
    )
