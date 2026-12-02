"""Empty MCP metadata for retained targets whose connector is disabled.

Removing a route while its DYNAMIC target remains registered stops AgentCore's
entire paginated listing. This private endpoint keeps that listing traversable.
It publishes no schemas or provenance and cannot dispatch a tool or access data.
"""

import asyncio
import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from src.internal.tools_knowledge import require_private_transport

PATH = "/internal/v1/tools/disabled/mcp"
router = APIRouter(tags=["tools-disabled"])


@router.post(PATH)
async def disabled_mcp(request: Request):
    require_private_transport(request)
    if request.url.query:
        raise HTTPException(400, "invalid metadata request")
    try:
        async with asyncio.timeout(5):
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > 16384:
                    raise HTTPException(413, "metadata request too large")
                raw.extend(chunk)
        packet = json.loads(raw)
        if (
            type(packet) is not dict
            or packet.get("jsonrpc") != "2.0"
            or not set(packet) <= {"jsonrpc", "id", "method", "params"}
            or type(packet.get("method")) is not str
        ):
            raise ValueError("invalid packet")
        method, params = packet["method"], packet.get("params", {})
        if method == "notifications/initialized" and "id" not in packet and params == {}:
            return Response(status_code=202, headers={"Cache-Control": "no-store"})
        if type(packet.get("id")) not in (str, int) or not 0 < len(str(packet["id"])) <= 256:
            raise ValueError("invalid id")
        if method == "initialize" and type(params) is dict and params.get("protocolVersion") in {"2024-11-05", "2025-03-26", "2025-06-18"}:
            result = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "adp-disabled-connector", "version": "1.0"},
            }
        elif method == "tools/list" and params == {}:
            result = {"tools": []}
        elif method == "ping" and params == {}:
            result = {}
        else:
            raise HTTPException(403, "connector disabled")
    except (ValueError, TypeError, UnicodeError, TimeoutError):
        raise HTTPException(400, "invalid metadata request") from None
    return JSONResponse({"jsonrpc": "2.0", "id": packet["id"], "result": result}, headers={"Cache-Control": "no-store"})
