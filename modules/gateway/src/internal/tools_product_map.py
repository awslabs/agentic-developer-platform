"""Expose the HTTP Product map read model to the mediated understand tool."""

import json
from contextlib import aclosing

from src.knowledge.product_map import read_product_map
from src.shared.database_agent_context import get_agent_context_db
from src.shared.identity.product_authority import stored_product_actor


async def execute(arguments, principal, gateway_db):
    actor = await stored_product_actor(gateway_db, user_id=principal["user_id"], tenant_id=principal["tenant_id"])
    async with aclosing(get_agent_context_db()) as sessions:
        context_db = await anext(sessions)
        result = await read_product_map(context_db, gateway_db, actor, arguments["product_id"], max_nodes=arguments.get("max_nodes", 200))
    return {"content": [{"type": "text", "text": json.dumps(result)}]}
