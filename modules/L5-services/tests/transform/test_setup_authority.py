"""The installed setup helper fences evidence adoption before any provider client."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from l5_services.models import Configuration, ConfigurationVersion
from l5_services.models.base import Base
from l5_services.runtime_support import setup_provider_session
from l5_services.workers.execution import AuthorityRevoked
from test_qualified_binding import selected


@pytest.mark.parametrize("mismatch", [None, "scope", "connection", "lease", "expiry"])
async def test_transform_setup_uses_nested_connection_and_current_broker_evidence(mismatch):
    verified, identity, reference = selected()
    connection = {**reference, "record_type": "connection", "record_id": reference["source_connection_id"]}
    authority = {"delegation_id": "grant-a", "delegation_revision": 1}
    verified.update(configuration_id="config-a", configuration_revision=1,
                    connection_ref=connection, authorization=authority, **identity)
    intent = SimpleNamespace(service_id="transform", tenant_id="tenant-a", configuration_id="config-a",
                             operation_id="operation-a", scope=verified["scope"], authorization=authority,
                             request={"configuration_revision": 1, "action": "link"})
    claim = SimpleNamespace(operation_id="operation-a", work_id="work-a", owner="lease-owner", fence=7)
    response = {"operation_id": "operation-a", "attempt_id": "work-a", "delegation_revision": 1,
                "setup_verified": deepcopy(verified), "provider_identity": identity,
                "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat()}
    if mismatch == "scope":
        response["setup_verified"]["scope"] = {"tenant_id": "foreign"}
    elif mismatch == "connection":
        response["setup_verified"]["connection_ref"] = {**connection, "record_id": "foreign"}
    elif mismatch == "lease":
        response["attempt_id"] = "foreign"
    elif mismatch == "expiry":
        response["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as database:
        await database.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        session.add(Configuration(tenant_id="tenant-a", configuration_id="config-a", product_id="product-a",
            project_id="project-a", service_id="transform", relationship_revision="1", owner_id="owner-a", current_revision=1, handoff_state="linked"))
        session.add(ConfigurationVersion(tenant_id="tenant-a", configuration_id="config-a", revision=1,
            settings={"transform": {"connection_ref": connection}}, inherited_fields=[], gaps=[], state="needs_input", hash="a" * 64))
        await session.commit()

    def respond(request):
        import json
        body = json.loads(request.content)
        assert body["connection_ref"] == {**connection, "record_type": "credential"}
        assert body["lease_owner"] == claim.owner and body["lease_fence"] == claim.fence
        return httpx.Response(200, json=response)

    provider = Mock(side_effect=AssertionError("no ambient provider client for evidence-only adoption"))
    try:
        async with httpx.AsyncClient(base_url="https://gateway.invalid", transport=httpx.MockTransport(respond)) as transport:
            if mismatch:
                with pytest.raises(AuthorityRevoked):
                    await setup_provider_session(intent, claim, transport, sessions, provider, service_id="transform", client_name=None)
            else:
                assert await setup_provider_session(intent, claim, transport, sessions, provider,
                    service_id="transform", client_name=None) == (verified, identity, None)
            provider.assert_not_called()
    finally:
        await engine.dispose()
