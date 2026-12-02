"""Resolve a registered Dev Box host's owner before paid model admission."""

import re

from fastapi import HTTPException
from starlette.requests import Request

from src.shared.schemas.auth import TokenContext

_NATIVE_MODEL_PATH = re.compile(r"/model/[^/]+/(?:invoke|invoke-with-response-stream)")


async def bind_host_model_identity(request: Request, context: TokenContext) -> None:
    # Routing has not run yet, so the route dependency cannot consult its usual
    # host-route allowlist. Admit the native Messages and Responses routes only.
    if request.method != "POST" or not (_NATIVE_MODEL_PATH.fullmatch(request.url.path) or request.url.path == "/openai/v1/responses"):
        raise HTTPException(403, "Host run is not authorized for this model route")

    # Reuse the same trusted edge/STS instance and role proof as the route, then
    # its live generation, enrolled-host and canonical human checks. Imports are
    # deferred because the proxy router also imports the Crew route registry.
    from src.proxy.bedrock_principal import resolve_routing_principal
    from src.proxy.routes import set_agent_run_id_from_header
    from src.shared.database import get_session_factory

    run_id = await set_agent_run_id_from_header(request)
    async with get_session_factory()() as db:
        await resolve_routing_principal(db, context, agent_run_id=run_id)
    if context._protected_run_binding is None or context._dev_box_host_run_id != run_id:
        raise HTTPException(403, "Host run is not authorized")
