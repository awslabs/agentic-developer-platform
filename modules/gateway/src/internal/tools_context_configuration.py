"""Product configuration tools mediated by the existing private Knowledge bridge."""

import json
from contextlib import aclosing

from fastapi import HTTPException
from pydantic import ValidationError

from src.knowledge import capability_configuration as configuration
from src.knowledge.capability_routes import can_configure, describe_current, validate_sources
from src.knowledge.product_access import require_product_access
from src.knowledge.profile_source_sync import reconcile_product, validate_policy_actor
from src.shared.database_agent_context import get_agent_context_db
from src.shared.identity.product_authority import stored_product_actor

DESCRIPTORS = [
    {
        "name": "configuration_show",
        "description": "Read current Product Context choices and effective capabilities; this does not show indexing progress.",
        "inputSchema": {"type": "object", "properties": {"product_id": {"type": "string"}}, "required": ["product_id"]},
    },
    {
        "name": "configuration_configure",
        "description": "Change Product Context choices with an expected revision; requires an explicit configuration write grant.",
        "inputSchema": {
            "type": "object",
            "properties": {"product_id": {"type": "string"}, "configuration": {"type": "object"}},
            "required": ["product_id", "configuration"],
        },
    },
]


def is_configuration_tool(operation):
    return operation in {"configuration_show", "configuration_configure"}


async def execute(operation, arguments, principal, gateway_db):
    write = operation == "configuration_configure"
    if set(arguments) != ({"product_id", "configuration"} if write else {"product_id"}):
        raise HTTPException(422, "invalid configuration arguments")
    actor = await stored_product_actor(gateway_db, user_id=principal["user_id"], tenant_id=principal["tenant_id"])
    access = await require_product_access(gateway_db, actor, arguments["product_id"], write=write, lock=write)
    if write and not (access.product.owner_user_id == access.member_id or actor.is_admin is True):
        raise HTTPException(403, "Product configuration requires owner or platform administrator authority")
    try:
        update = configuration.ConfigurationUpdate.model_validate(arguments["configuration"]) if write else None
    except ValidationError:
        raise HTTPException(422, "invalid configuration") from None
    async with aclosing(get_agent_context_db()) as sessions:
        async for context_db in sessions:
            if update is None:
                revision, document = await configuration.load(context_db, actor.org_id, arguments["product_id"])
            else:
                previous = await configuration.require_expected_revision(
                    context_db,
                    actor.org_id,
                    arguments["product_id"],
                    update.expected_revision,
                )
                await validate_sources(
                    configuration.Configuration.model_validate(update.model_dump(exclude={"expected_revision"})),
                    context_db,
                    gateway_db,
                    actor.org_id,
                    arguments["product_id"],
                    previous=previous,
                    actor=actor,
                )
                if update.profile_sources.enabled:
                    await validate_policy_actor(gateway_db, actor.org_id, arguments["product_id"], access.member_id)
                revision, document = await configuration.save(context_db, actor.org_id, arguments["product_id"], access.member_id, update)
                if document.profile_sources.enabled or previous.profile_sources.enabled:
                    await reconcile_product(context_db, gateway_db, actor.org_id, arguments["product_id"], access.member_id)
            view = await describe_current(document, revision, context_db, gateway_db, actor.org_id, arguments["product_id"], actor=actor)
            result = {"product_id": arguments["product_id"], **view, "can_configure": can_configure(access, actor)}
            return {"content": [{"type": "text", "text": json.dumps(result)}]}
    raise HTTPException(503, "Product configuration unavailable")
