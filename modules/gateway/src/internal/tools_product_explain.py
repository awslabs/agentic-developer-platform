"""Mediate Product explain through the same versioned answer assembler as HTTP."""

import json
from contextlib import aclosing

from fastapi import HTTPException
from pydantic import ValidationError

from src.knowledge.product_explain import ExplainRequest, assemble_answer
from src.shared.database_agent_context import get_agent_context_db
from src.shared.identity.product_authority import stored_product_actor

DESCRIPTOR = {
    "name": "explain",
    "description": "Answer a question using cited, current Product evidence; requires live Product membership.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "product_id": {"type": "string"},
            "question": {"type": "string"},
            "source_filters": {"type": "array", "items": {"type": "string"}},
            "max_items": {"type": "integer"},
            "max_tokens": {"type": "integer"},
            "freshness_policy": {"type": "string", "enum": ["current", "include_stale"]},
            "view": {
                "type": "string",
                "enum": ["answer", "architecture"],
                "description": "Use architecture to display an interactive Product architecture view.",
            },
        },
        "required": ["product_id", "question"],
    },
}


async def execute(arguments, principal, gateway_db, request):
    if not isinstance(arguments.get("product_id"), str) or set(arguments) - set(DESCRIPTOR["inputSchema"]["properties"]):
        raise HTTPException(422, "invalid explain arguments")
    try:
        body = ExplainRequest.model_validate({key: value for key, value in arguments.items() if key != "product_id"})
    except ValidationError:
        raise HTTPException(422, "invalid explain arguments") from None
    actor = await stored_product_actor(gateway_db, user_id=principal["user_id"], tenant_id=principal["tenant_id"])
    async with aclosing(get_agent_context_db()) as sessions:
        context_db = await anext(sessions)
        answer = await assemble_answer(body, context_db, gateway_db, actor, arguments["product_id"], request)
        return {"content": [{"type": "text", "text": json.dumps(answer)}]}
