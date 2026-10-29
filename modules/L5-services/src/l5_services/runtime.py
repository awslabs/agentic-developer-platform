"""Installed Security worker dependencies; queue messages never supply authority."""

import os

from l5_services.adapters.security.binding import SecurityBindingAdapter
from l5_services.adapters.security.code_review import CodeReviewAdapter
from l5_services.runtime_support import run_provider_session, setup_provider_session, verify_source_receipts
from l5_services.runtime_support import (
    ArchiveStore as _ArchiveStore,
    ScopedSources as _ScopedSources,
    SignedGateway as _SignedGateway,
    archive_store as _archive_store,
    gateway_transport as _gateway_transport,
    gateway_url as _gateway_url,
    provider_session as _provider_session,
    queue_publisher as _queue_publisher,
    required as _required,
    sessions as _sessions,
)
from l5_services.workers.execution import AuthorityRevoked, ExecutionService


def factory():
    """Fail closed without the mounted Gateway and explicit worker resources."""
    if os.environ.get("L5_SERVICE_ID") not in (None, "security"):
        raise AuthorityRevoked("installed Security worker does not own this service")
    transport = _gateway_transport()
    sessions = _sessions()
    archive = _archive_store()
    publish = _queue_publisher()
    if (not all(callable(getattr(transport, name, None)) for name in ("post", "request", "stream"))
            or not callable(sessions)
            or not all(callable(getattr(archive, name, None)) for name in ("put_archive", "get_archive"))
            or not callable(publish)):
        raise RuntimeError("installed Security worker dependencies unavailable")

    async def authorize_setup(intent, claim):
        verified, identity, client = await setup_provider_session(
            intent, claim, transport, sessions, _provider_session, service_id="security", client_name="securityagent")
        return verified, SecurityBindingAdapter(client, identity)

    async def authorize(run, claim, operation):
        if run.service_id != "security" or run.input.get("capability") != "code_review":
            raise AuthorityRevoked("installed Security worker does not own this capability")
        if operation == "materialize":
            await verify_source_receipts(run, claim, _ScopedSources(transport), "security")
            return None
        return await run_provider_session(run, claim, transport, _ScopedSources(transport),
                                          _provider_session, service_id="security", allowed_clients={"securityagent", "s3"})

    return ExecutionService(sessions, _ScopedSources(transport), CodeReviewAdapter(archive),
                            publish, authorize, archive_store=archive, binding_authorize=authorize_setup, service_id="security")
