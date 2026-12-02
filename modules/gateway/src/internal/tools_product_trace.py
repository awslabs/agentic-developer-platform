"""Mediate trace through the same authorized Product read as HTTP."""

import json
from contextlib import aclosing

from fastapi import HTTPException
from pydantic import ValidationError

from src.knowledge.product_trace import TraceRequest, trace_product
from src.shared.database_agent_context import get_agent_context_db
from src.shared.identity.product_authority import stored_product_actor

DESCRIPTOR = {
    "name": "trace",
    "description": "Trace source-backed Product relationships by qualified record ID; unknown transitions remain gaps.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "product_id": {"type": "string"},
            "target": {"type": "string"},
            "destination": {"type": "string"},
            "source_filters": {"type": "array", "items": {"type": "string"}},
            "max_depth": {"type": "integer"},
            "max_nodes": {"type": "integer"},
        },
        "required": ["product_id", "target"],
    },
}


async def execute(arguments, principal, gateway_db):
    if not isinstance(arguments.get("product_id"), str) or set(arguments) - set(DESCRIPTOR["inputSchema"]["properties"]):
        raise HTTPException(422, "invalid trace arguments")
    try:
        body = TraceRequest.model_validate({key: value for key, value in arguments.items() if key != "product_id"})
    except ValidationError:
        raise HTTPException(422, "invalid trace arguments") from None
    actor = await stored_product_actor(gateway_db, user_id=principal["user_id"], tenant_id=principal["tenant_id"])
    async with aclosing(get_agent_context_db()) as sessions:
        context_db = await anext(sessions)
        answer = await trace_product(body, context_db, gateway_db, actor, arguments["product_id"])
        return {"content": [{"type": "text", "text": json.dumps(answer)}]}
