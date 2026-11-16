"""L5 publication requires management or producer authority, not read membership."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from adp_platform_common.understanding import L5UnderstandingAdmission
from fastapi import HTTPException, Response


@pytest.mark.asyncio
async def test_l5_route_uses_fresh_native_authority_and_management_scope(monkeypatch):
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("BG_TOKEN_SECRET_KEY", "synthetic-test-key-only")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    from src import l5_consumer_authority
    from src.knowledge import understanding_routes as routes

    access = SimpleNamespace(product=SimpleNamespace(owner_user_id="owner"), member_id="owner")
    authorized = AsyncMock(return_value=access)
    current = AsyncMock(return_value=("native-run", "native-publication"))
    admit = AsyncMock(return_value={"publication_id": "publication-one", "state": "admitted"})
    monkeypatch.setattr(routes, "require_product_access", authorized)
    monkeypatch.setattr(l5_consumer_authority, "current", current)
    monkeypatch.setattr(routes.understanding_l5, "admit", admit)
    db = SimpleNamespace(commit=AsyncMock())
    gateway = object()
    actor = SimpleNamespace(org_id="tenant-one", account_type="human", is_admin=False)
    body = L5UnderstandingAdmission.model_construct(contribution_id="contribution-one", delegation_id=None, records=[])
    response = Response()
    assert await routes.post_l5_understanding("product-one", body, response, db, gateway, actor) == {
        "publication_id": "publication-one",
        "state": "admitted",
    }
    authorized.assert_awaited_once_with(gateway, actor, "product-one", write=True, lock=True)
    current.assert_awaited_once_with(
        gateway, actor, tenant_id="tenant-one", contribution_id="contribution-one", destination="product-context", action="read", delegation_id=None
    )
    admit.assert_awaited_once_with(db, "native-run", "native-publication", body, "tenant-one", "product-one")
    db.commit.assert_awaited_once()
    assert response.headers["Cache-Control"] == "no-store"
    assert "/agent-context/products/{product_id}/understanding/l5" in [route.path for route in routes.l5_router.routes]

    access.member_id = "member"
    current.reset_mock()
    with pytest.raises(HTTPException) as denied:
        await routes.post_l5_understanding("product-one", body, Response(), db, gateway, actor)
    assert denied.value.status_code == 403
    current.assert_not_awaited()

    actor.is_admin = True
    await routes.post_l5_understanding("product-one", body, Response(), db, gateway, actor)
    current.assert_awaited_once()

    actor.account_type = "service"
    actor.is_admin = False
    current.reset_mock()
    body.delegation_id = "native-delegation"
    await routes.post_l5_understanding("product-one", body, Response(), db, gateway, actor)
    current.assert_awaited_once_with(
        gateway,
        actor,
        tenant_id="tenant-one",
        contribution_id="contribution-one",
        destination="product-context",
        action="admit",
        delegation_id="native-delegation",
    )
    body.delegation_id = None
    with pytest.raises(HTTPException) as missing_delegation:
        await routes.post_l5_understanding("product-one", body, Response(), db, gateway, actor)
    assert missing_delegation.value.status_code == 403


@pytest.mark.asyncio
async def test_l5_read_rechecks_native_authority_after_door_result(monkeypatch):
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("BG_TOKEN_SECRET_KEY", "synthetic-test-key-only")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    from adp_platform_common.l5_contributions.contract import storage_key

    from src import l5_consumer_authority
    from src.agentauth import door_identity, knowledge_service
    from src.internal import l5_consumer_routes
    from src.knowledge import understanding_routes as routes
    from src.shared.identity import workspaces

    actor = SimpleNamespace(user_id="member-id", org_id="tenant-one", account_type="human")
    run = SimpleNamespace(product_id="product-one", tenant_id="tenant-one", binding_generation=2, configuration_revision=3)
    publication = SimpleNamespace(
        payload={
            "scope": {"tenant_id": "tenant-one", "product_id": "product-one"},
            "result_ref": {"record_id": "result-one", "record_revision": "1"},
        },
        destination="product-context",
        schema_version="1.0",
        contribution_hash="a" * 64,
    )
    current = AsyncMock(return_value=(run, publication))
    monkeypatch.setattr(l5_consumer_authority, "current", current)
    monkeypatch.setattr(routes, "require_product_access", AsyncMock(return_value=SimpleNamespace(member_id="owner")))
    monkeypatch.setattr(workspaces, "login_subject_for_user", AsyncMock(return_value="11111111-1111-1111-1111-111111111111"))
    signed = MagicMock(return_value="signed")
    monkeypatch.setattr(door_identity, "sign_door_identity", signed)
    forward = AsyncMock(return_value=Response('{"record_id":"item-one"}', media_type="application/json"))
    monkeypatch.setattr(knowledge_service, "forward_door", forward)
    monkeypatch.setattr(knowledge_service, "door_config", lambda: "https://door.example")
    native = AsyncMock(return_value={"contribution_hash": "a" * 64})
    monkeypatch.setattr(l5_consumer_routes, "human_consumer_request", native)
    gateway = SimpleNamespace(get=AsyncMock(return_value=object()))
    response = await routes.get_l5_understanding("product-one", "contribution-one", "item-one", gateway, actor)
    assert response.body == b'{"record_id":"item-one"}'
    assert current.await_count == 2
    native.assert_awaited_once_with(actor, publication)
    key = storage_key(publication.payload["scope"], publication.payload["result_ref"], "product-context", "1.0")
    assert signed.call_args.kwargs["l5_source"] == {
        "record_key": key,
        "binding_generation": 2,
        "configuration_revision": 3,
        "contribution_hash": "a" * 64,
    }
    assert forward.call_args.args[1].endswith(f"/understanding/products/product-one/l5/{key}/records/aXRlbS1vbmU")
    current.reset_mock()
    current.side_effect = [(run, publication), HTTPException(404, "revoked")]
    with pytest.raises(HTTPException) as revoked:
        await routes.get_l5_understanding("product-one", "contribution-one", "item-one", gateway, actor)
    assert revoked.value.status_code == 404
    current.reset_mock(side_effect=True)

    async def changed_generation(*args, **kwargs):
        if current.await_count == 2:
            run.binding_generation = 4
        return run, publication

    current.side_effect = changed_generation
    with pytest.raises(HTTPException) as stale:
        await routes.get_l5_understanding("product-one", "contribution-one", "item-one", gateway, actor)
    assert stale.value.status_code == 404
    current.reset_mock(side_effect=True)
    run.binding_generation = 2
    native.side_effect = HTTPException(404, "native tombstone")
    with pytest.raises(HTTPException) as tombstoned:
        await routes.get_l5_understanding("product-one", "contribution-one", "item-one", gateway, actor)
    assert tombstoned.value.status_code == 404
