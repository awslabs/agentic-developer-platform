"""Model usage stays under its run and cannot be created after revocation."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.agentauth.chat_crew_run import CrewRunStore
from src.crew.model_token import mint_model_token
from src.crew.model_usage import CrewModelUsage
from src.crew.targets import CrewLease, CrewOwner, ResolvedCrewTarget
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, User
from tests.agentauth.test_chat_crew_run import registry as registry_fixture

registry = registry_fixture
NOW = 1_800_000_000


@pytest.fixture
def active(registry, monkeypatch):
    store = CrewRunStore(registry, host_role_arn="arn:aws:iam::000000000000:role/guest")
    run_id = store.mint(
        tenant_id="tenant-a",
        user_id="owner-a",
        session_id="box-a",
        lease_generation=3,
        lease_expires_at=NOW + 300,
        target_kind="ec2-instance",
        target_ref="i-current",
        deployment_id="dep-a",
        now=NOW,
    )
    monkeypatch.setattr("src.crew.handoff.current_crew_store", lambda: store)
    monkeypatch.setattr("src.crew.model_token._secret", lambda: b"fictional-test-signing-key")
    owner = CrewOwner("tenant-a", "owner-a")
    endpoint = "https://10.4.0.3:8443"
    target = ResolvedCrewTarget(
        endpoint,
        CrewLease(
            tenant_id="tenant-a",
            user_id="owner-a",
            target_kind="ec2-instance",
            target_ref="box-a",
            generation=3,
            expires_at=NOW + 300,
            endpoint=endpoint,
        ),
        "ready",
        host_run_id=run_id,
        host_instance_ref="i-current",
        host_fingerprint="a" * 64,
    )
    return store, owner, target


async def test_authorized_model_call_records_receipt_under_run_and_survives_revocation(active, db_session):
    store, owner, target = active
    token = await mint_model_token(owner, target, now=NOW)
    calls = []

    async def model():
        calls.append("provider")
        return {"content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 4, "output_tokens": 2}}

    usage = CrewModelUsage(store)
    assert (await usage.invoke(token, target, "test-model", model, now=NOW + 1))["usage"]["output_tokens"] == 2
    assert calls == ["provider"] and store.read_run(target.host_run_id)["status"] == "active"
    db_session.add(Organization(id="tenant-a", name="Tenant A"))
    for name, role in (("owner-a", "member"), ("admin-a", "admin"), ("other-a", "member")):
        db_session.add(User(id=name, org_id="tenant-a", team_id="team", email=f"{name}@example.test"))
        db_session.add(TenantMembership(id=f"membership-{name}", user_id=name, tenant_id="tenant-a", role=role))
    await db_session.commit()

    def identity(name):
        return SimpleNamespace(account_type="human", user_id=name, org_id="tenant-a", expires_at=datetime.now(UTC))

    for name in ("owner-a", "admin-a"):
        receipts = await usage.receipts(target.host_run_id, identity(name), db_session)
        assert len(receipts) == 1 and receipts[0]["usage"] == {"input_tokens": 4, "output_tokens": 2}
        assert receipts[0]["run_id"] == target.host_run_id and receipts[0]["generation"] == 3
    for name in ("other-a",):
        with pytest.raises(HTTPException) as denied:
            await usage.receipts(target.host_run_id, identity(name), db_session)
        assert denied.value.status_code == 403
    store.revoke_for_lease(tenant_id="tenant-a", session_id="box-a", lease_generation=3, expected_run_id=target.host_run_id)
    with pytest.raises(HTTPException) as denied:
        await usage.invoke(token, target, "test-model", model, now=NOW + 2)
    assert denied.value.status_code == 401 and calls == ["provider"]
    assert store.read_run(target.host_run_id) is None
    assert len(await usage.receipts(target.host_run_id, identity("owner-a"), db_session)) == 1


async def test_wrong_target_and_revoked_membership_cannot_read(active, db_session):
    store, owner, target = active
    token = await mint_model_token(owner, target, now=NOW)

    async def model():
        return {"usage": {"input_tokens": 0, "output_tokens": 1}}

    usage = CrewModelUsage(store)
    await usage.invoke(token, target, "test-model", model, now=NOW + 1)
    db_session.add(Organization(id="tenant-a", name="Tenant A"))
    db_session.add(User(id="admin-a", org_id="tenant-a", team_id="team", email="admin@example.test"))
    db_session.add(TenantMembership(id="membership-admin", user_id="admin-a", tenant_id="tenant-a", role="admin", revoked_at=datetime.now(UTC)))
    await db_session.commit()
    with pytest.raises(HTTPException) as denied:
        await usage.receipts(target.host_run_id, SimpleNamespace(account_type="human", user_id="admin-a", org_id="tenant-a"), db_session)
    assert denied.value.status_code == 403


async def test_signed_host_refresh_delivers_only_through_pinned_client(active, monkeypatch):
    import httpx

    from src.crew import handoff, proxy

    store, owner, target = active
    captured = []

    async def host_client(selected):
        assert selected is target

        def deliver(request):
            captured.append(request)
            return httpx.Response(204)

        return httpx.AsyncClient(transport=httpx.MockTransport(deliver), trust_env=False)

    async def resolve(_owner, *, now):
        assert _owner == owner and now == NOW
        return target

    monkeypatch.setattr(handoff, "crew_host_client", host_client)
    monkeypatch.setattr(proxy, "get_target_resolver", lambda: SimpleNamespace(resolve=resolve))
    monkeypatch.setattr(proxy, "time", SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr("src.agentauth.chat_crew_run.current_crew_store", lambda: store)
    context = SimpleNamespace(account_type="service", auth_source="iam", _dev_box_instance_id="i-current")
    await proxy.refresh_crew_model_token(context, target.host_run_id, proxy.HostActivity(), None)
    assert len(captured) == 1
    assert str(captured[0].url) == "https://10.4.0.3:8443/model-token"
    import json

    delivered = json.loads(captured[0].content)
    assert delivered["run_id"] == target.host_run_id and delivered["lease_generation"] == 3
    assert delivered["token"] and "server.key" not in delivered
    with pytest.raises(HTTPException) as foreign:
        await proxy.refresh_crew_model_token(
            SimpleNamespace(account_type="service", auth_source="iam", _dev_box_instance_id="i-foreign"), target.host_run_id
        )
    assert foreign.value.status_code == 403 and len(captured) == 1
    store.revoke_for_lease(tenant_id="tenant-a", session_id="box-a", lease_generation=3, expected_run_id=target.host_run_id)
    with pytest.raises(HTTPException):
        await proxy.refresh_crew_model_token(context, target.host_run_id, proxy.HostActivity(), None)
    assert len(captured) == 1


async def test_model_receipt_route_uses_owner_or_admin_membership(active, db_session, monkeypatch):
    from src.crew import proxy

    store, owner, target = active
    token = await mint_model_token(owner, target, now=NOW)

    async def model():
        return {"usage": {"input_tokens": 1, "output_tokens": 2}}

    await CrewModelUsage(store).invoke(token, target, "test-model", model, now=NOW + 1)
    db_session.add(Organization(id="tenant-a", name="Tenant A"))
    for name, role in (("owner-a", "member"), ("admin-a", "admin"), ("foreign-a", "member")):
        db_session.add(User(id=name, org_id="tenant-a", team_id="team", email=f"{name}@example.test"))
        db_session.add(TenantMembership(id=f"membership-{name}", user_id=name, tenant_id="tenant-a", role=role))
    await db_session.commit()
    monkeypatch.setattr("src.agentauth.chat_crew_run.current_crew_store", lambda: store)
    for name in ("owner-a", "admin-a"):
        rows = await proxy.crew_model_receipts(target.host_run_id, SimpleNamespace(user_id=name, org_id="tenant-a", account_type="human"), db_session)
        assert len(rows) == 1 and rows[0]["run_id"] == target.host_run_id
    with pytest.raises(HTTPException) as denied:
        await proxy.crew_model_receipts(target.host_run_id, SimpleNamespace(user_id="foreign-a", org_id="tenant-a", account_type="human"), db_session)
    assert denied.value.status_code == 403
