"""Refresh expired dynamic metadata through the existing authenticated facade."""

import asyncio
import logging
import os
from uuid import uuid4

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

FACADE_DISCOVERY_URL = "http://tools-facade.adp-gateway.svc/agent/tools"


async def refresh_knowledge_metadata(catalogue, loader, *, runtime=None):
    """Independent metadata refresh after the caller has authenticated.

    AgentCore's aggregate pagination can stop at an unrelated failed target.
    Knowledge has its own signed Door metadata producer, so refresh that exact
    installed binding and let the protected reader validate it again. Native
    test admission must not call this helper.
    """
    if os.environ.get("ADP_TOOLS_KNOWLEDGE_MEDIATOR_ENABLED") != "true" or not any(
        item.get("name") == "knowledge" and item.get("dynamic") and item.get("discovery_status") != "ready"
        for item in catalogue.get("connectors", [])
    ):
        return catalogue
    from src.agentauth.routes import get_agent_runtime
    from src.internal.tools_knowledge import current_binding, discover_catalogue

    try:
        async with asyncio.timeout(15):
            # Require an installed READY target, not metadata bootstrap authority.
            binding = await run_in_threadpool(current_binding)
            runtime = runtime or get_agent_runtime()
            await discover_catalogue(runtime, binding, str(uuid4()))
    except (HTTPException, httpx.HTTPError, ValueError, KeyError, TypeError, OSError, BotoCoreError, ClientError, TimeoutError) as error:
        logging.getLogger(__name__).warning("Knowledge metadata refresh unavailable", extra={"error_type": type(error).__name__})
        return catalogue
    return await run_in_threadpool(loader)


async def refreshed_tool_catalogue(request: Request, loader):
    """Keep protected provenance as the source of schemas after one metadata read.

    Callers authenticate and authorize the user before entering here. The facade
    independently checks that user's authority and refreshes the private target's
    listing. Neither its response body nor the caller can supply trusted schemas.
    A failed refresh leaves unrelated static tools available.
    """
    catalogue = await run_in_threadpool(loader)
    if not any(connector.get("dynamic") and connector.get("discovery_status") != "ready" for connector in catalogue.get("connectors", [])):
        return catalogue
    authorization = request.headers.getlist("authorization")
    if len(authorization) != 1 or not authorization[0].startswith("Bearer "):
        return catalogue
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=15) as client:
            response = await client.get(FACADE_DISCOVERY_URL, headers={"Authorization": authorization[0]})
        response.raise_for_status()
    except httpx.HTTPError:
        # An independent target may have published before aggregate discovery failed.
        return await run_in_threadpool(loader)
    # Recheck current target/source bindings and the short-lived producer record.
    # Do not substitute a user policy snapshot or schemas returned by the facade.
    return await run_in_threadpool(loader)
