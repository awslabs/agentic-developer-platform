"""Emulator checks for persistent Crew lease run attribution."""

import boto3
import pytest
from moto import mock_aws

from src.agentauth.chat_crew_run import CrewRunConflictError, CrewRunStore
from src.budget.run_binding import RunBindingResolver, verify_row_matches_caller

NOW = 1_800_000_000


@pytest.fixture
def registry():
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="webhook-events",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}, {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": attribute, "AttributeType": "S"} for attribute in ("event_id", "arrived_at", "user_id", "root_human_id")
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": index,
                    "KeySchema": [{"AttributeName": attribute, "KeyType": "HASH"}, {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
                    "Projection": {"ProjectionType": "ALL"},
                }
                for index, attribute in (("user-index", "user_id"), ("root-human-index", "root_human_id"))
            ],
        )
        yield table


def mint(table, **changes):
    arguments = dict(
        tenant_id="tenant",
        user_id="alice",
        session_id="session-a",
        lease_generation=2,
        lease_expires_at=NOW + 300,
        target_kind="eks-pod",
        target_ref="pod-123",
        now=NOW,
    )
    return CrewRunStore(table, host_role_arn="arn:aws:iam::000000000000:role/guest").mint(**{**arguments, **changes})


def test_failed_creation_receipt_write_cannot_leave_a_crew_binding(registry):
    with pytest.raises(CrewRunConflictError):
        mint(
            registry,
            creation_update={
                "TableName": registry.name,
                "Key": {"event_id": "missing-creation", "arrived_at": "creation"},
                "ConditionExpression": "attribute_exists(event_id)",
                "ExpressionAttributeValues": {},
            },
        )
    assert registry.scan()["Count"] == 0


@pytest.mark.asyncio
async def test_crew_run_is_server_recorded_and_resolves_to_human(registry, monkeypatch):
    monkeypatch.setattr("time.time", lambda: NOW)
    run_id = mint(registry)
    assert run_id != "session-a"
    row = await RunBindingResolver(registry.name, "us-east-1", table=registry).read_current(run_id)
    assert row["kind"] == "crew"
    assert row["lease_expires_at"] == NOW + 300
    assert CrewRunStore(registry).read_run(run_id)["target_ref"] == "pod-123"
    binding = verify_row_matches_caller(run_id=run_id, row=row, caller_user_id="worker", caller_org_id="tenant")
    assert binding.root_human_id == "alice"
    assert binding.is_human_rooted is True
    with pytest.raises(CrewRunConflictError):
        mint(registry)


def active_session(monkeypatch, *, expires_at=NOW + 300):
    table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName="chat-context",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}, {"AttributeName": "SK", "AttributeType": "S"}],
    )
    table.put_item(
        Item={
            "PK": "session#session-a",
            "SK": "header",
            "tenantId": "tenant",
            "ownerUserId": "alice",
            "sessionMode": "persistent",
            "sessionState": "active",
            "status": "active",
            "ttl": NOW + 3600,
            "chatLease": {"run_id": "original-run", "generation": 2, "sandbox_uid": "pod-123", "expires_at": expires_at},
        }
    )
    monkeypatch.setattr("src.proxy.bedrock_principal._get_context_table", lambda: table)
    return table


@pytest.mark.asyncio
async def test_crew_run_expires_even_before_ttl_deletes_row(registry, monkeypatch):
    from types import SimpleNamespace

    from src.proxy.bedrock_principal import read_routing_run

    monkeypatch.setattr("time.time", lambda: NOW)
    monkeypatch.setattr(
        "src.proxy.bedrock_principal.get_settings",
        lambda: SimpleNamespace(webhook_events_table=registry.name, aws_region="us-east-1"),
    )
    context = active_session(monkeypatch)
    run_id = mint(registry)
    assert await read_routing_run(run_id) is not None
    resolver = RunBindingResolver(registry.name, "us-east-1", table=registry)
    assert await resolver.resolve(run_id) is not None
    context.update_item(
        Key={"PK": "session#session-a", "SK": "header"},
        UpdateExpression="SET chatLease.expires_at = :expiry",
        ExpressionAttributeValues={":expiry": NOW + 600},
    )
    monkeypatch.setattr("time.time", lambda: NOW + 301)
    assert await read_routing_run(run_id) is not None
    context.update_item(
        Key={"PK": "session#session-a", "SK": "header"},
        UpdateExpression="SET chatLease.expires_at = :expiry",
        ExpressionAttributeValues={":expiry": NOW + 300},
    )
    assert await read_routing_run(run_id) is None
    assert await resolver.resolve(run_id) is not None
    assert CrewRunStore(registry).read_run(run_id) is not None
    context.update_item(
        Key={"PK": "session#session-a", "SK": "header"},
        UpdateExpression="SET chatLease.expires_at = :future, sessionState = :ending",
        ExpressionAttributeValues={":future": NOW + 600, ":ending": "ending"},
    )
    assert await read_routing_run(run_id) is None


@pytest.mark.asyncio
async def test_revocation_deletes_both_run_and_lease_marker_without_a_cached_verdict(registry, monkeypatch):
    from types import SimpleNamespace

    from src.proxy.bedrock_principal import read_routing_run

    monkeypatch.setattr("time.time", lambda: NOW)
    monkeypatch.setattr(
        "src.proxy.bedrock_principal.get_settings",
        lambda: SimpleNamespace(webhook_events_table=registry.name, aws_region="us-east-1"),
    )
    active_session(monkeypatch)
    run_id = mint(registry)
    import fakeredis.aioredis

    resolver = RunBindingResolver(registry.name, "us-east-1", client=fakeredis.aioredis.FakeRedis(), table=registry)
    assert await resolver.resolve(run_id) is not None
    assert await read_routing_run(run_id) is not None
    assert CrewRunStore(registry).revoke_for_lease(tenant_id="tenant", session_id="session-a", lease_generation=2)
    assert await read_routing_run(run_id) is None
    assert await resolver.resolve(run_id) is None
    from src.proxy.bedrock_principal import BedrockRoutingIdentityError, resolve_routing_principal
    from tests.proxy.test_bedrock_routing_resolver import _context

    caller = _context(
        user_id="worker",
        org_id="__platform__",
        team_id="__agents__",
        account_type="service",
        auth_source="iam",
        scope="internal",
        attributed_org_id="tenant",
    )
    with pytest.raises(BedrockRoutingIdentityError) as error:
        await resolve_routing_principal(None, caller, agent_run_id=run_id)
    assert error.value.details["reason"] == "unknown_run"
    assert not CrewRunStore(registry).revoke_for_lease(tenant_id="tenant", session_id="session-a", lease_generation=2)
    assert mint(registry) != run_id


@pytest.mark.asyncio
async def test_minted_run_routes_to_owner_via_uncached_principal_lookup(registry, monkeypatch):
    from types import SimpleNamespace

    from src.proxy.bedrock_principal import resolve_routing_principal
    from tests.proxy.test_bedrock_routing_resolver import _context

    monkeypatch.setattr("time.time", lambda: NOW)
    monkeypatch.setattr(
        "src.proxy.bedrock_principal.get_settings",
        lambda: SimpleNamespace(webhook_events_table=registry.name, aws_region="us-east-1"),
    )
    active_session(monkeypatch)
    run_id = mint(registry)

    class Database:
        async def scalar(self, statement):
            return SimpleNamespace(id="alice", user_kind="human", org_id="tenant", team_id="team")

    caller = _context(
        user_id="scaledjob-worker",
        org_id="__platform__",
        team_id="__agents__",
        account_type="service",
        auth_source="iam",
        scope="internal",
        attributed_org_id="tenant",
    )
    principal, root_human = await resolve_routing_principal(Database(), caller, agent_run_id=run_id)
    assert root_human == "alice"
    assert (principal.user_id, principal.org_id, principal.team_id) == ("alice", "tenant", "team")
    assert caller._crew_root_human_id == "alice"
    assert caller._crew_root_run_id == run_id


def test_expired_row_marker_can_be_cleaned_after_independent_ttl_deletion(registry):
    run_id = mint(registry)
    registry.delete_item(Key={"event_id": run_id, "arrived_at": CrewRunStore(registry).read_run(run_id)["arrived_at"]})
    assert not CrewRunStore(registry).revoke_for_lease(tenant_id="tenant", session_id="session-a", lease_generation=2)
    assert registry.get_item(Key={"event_id": "crew-lease#tenant#session-a#2", "arrived_at": "crew"}).get("Item") is None


@pytest.mark.asyncio
async def test_crew_binding_rejects_changed_session_owner_and_tenant(registry, monkeypatch):
    from types import SimpleNamespace

    from src.budget.run_binding import RunBindingError
    from src.proxy.bedrock_principal import read_routing_run

    monkeypatch.setattr("time.time", lambda: NOW)
    monkeypatch.setattr(
        "src.proxy.bedrock_principal.get_settings",
        lambda: SimpleNamespace(webhook_events_table=registry.name, aws_region="us-east-1"),
    )
    context = active_session(monkeypatch)
    run_id = mint(registry)
    row = await read_routing_run(run_id)
    assert verify_row_matches_caller(run_id=run_id, row=row, caller_user_id="worker", caller_org_id="tenant").root_human_id == "alice"
    with pytest.raises(RunBindingError) as error:
        verify_row_matches_caller(run_id=run_id, row=row, caller_user_id="worker", caller_org_id="tenant-b")
    assert error.value.reason == "tenant_mismatch"

    header_key = {"PK": "session#session-a", "SK": "header"}
    context.update_item(Key=header_key, UpdateExpression="SET ownerUserId = :owner", ExpressionAttributeValues={":owner": "bob"})
    assert await read_routing_run(run_id) is None
    context.update_item(Key=header_key, UpdateExpression="SET ownerUserId = :owner", ExpressionAttributeValues={":owner": "alice"})
    context.update_item(Key=header_key, UpdateExpression="SET tenantId = :tenant", ExpressionAttributeValues={":tenant": "tenant-b"})
    assert await read_routing_run(run_id) is None
    context.update_item(Key=header_key, UpdateExpression="SET tenantId = :tenant", ExpressionAttributeValues={":tenant": "tenant"})
    key = {"event_id": run_id, "arrived_at": CrewRunStore(registry).read_run(run_id)["arrived_at"]}
    registry.update_item(Key=key, UpdateExpression="SET user_id = :user", ExpressionAttributeValues={":user": "bob"})
    assert await read_routing_run(run_id) is None


@pytest.mark.asyncio
async def test_crew_routing_refuses_owner_moved_to_another_tenant(registry, monkeypatch):
    from types import SimpleNamespace

    from src.proxy.bedrock_principal import BedrockRoutingIdentityError, resolve_routing_principal
    from tests.proxy.test_bedrock_routing_resolver import _context

    monkeypatch.setattr("time.time", lambda: NOW)
    monkeypatch.setattr(
        "src.proxy.bedrock_principal.get_settings",
        lambda: SimpleNamespace(webhook_events_table=registry.name, aws_region="us-east-1"),
    )
    active_session(monkeypatch)
    run_id = mint(registry)

    class Database:
        async def scalar(self, statement):
            return SimpleNamespace(id="alice", user_kind="human", org_id="tenant-b", team_id="team")

    caller = _context(
        user_id="worker",
        org_id="__platform__",
        team_id="__agents__",
        account_type="service",
        auth_source="iam",
        scope="internal",
        attributed_org_id="tenant",
    )
    with pytest.raises(BedrockRoutingIdentityError) as error:
        await resolve_routing_principal(Database(), caller, agent_run_id=run_id)
    assert error.value.details["reason"] == "run_owner_mismatch"


def test_crew_run_is_visible_in_owner_activity_with_date_filters(registry):
    from datetime import UTC, datetime, timedelta

    from src.activity.service import ActivityService

    run_id = mint(registry)
    timestamp = datetime.fromtimestamp(NOW, UTC)
    arrived_at = timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")
    service = ActivityService(table_name=registry.name)
    result = service.query_by_user(
        "alice",
        tenant_id="tenant",
        since=(timestamp - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        until=(timestamp + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    assert [item.invocation_id for item in result.items] == [run_id]
    assert result.items[0].invoked_at == arrived_at
    assert result.items[0].root_human_id == "alice"
    assert result.items[0].is_human_rooted is True
    assert result.items[0].trigger_kind == "human"
    assert service.get_invocation(run_id, user_id="alice", tenant_id="tenant") is not None
    assert service.get_invocation(run_id, user_id="bob", tenant_id="tenant") is None
    assert service.get_invocation(run_id, user_id="alice", tenant_id="tenant-other") is None


@pytest.mark.asyncio
async def test_ec2_run_records_deployment_without_using_chat_session(registry, monkeypatch):
    from types import SimpleNamespace

    from src.proxy.bedrock_principal import read_routing_run

    monkeypatch.setattr(
        "src.proxy.bedrock_principal.get_settings", lambda: SimpleNamespace(webhook_events_table=registry.name, aws_region="us-east-1")
    )
    monkeypatch.setattr("src.proxy.bedrock_principal._get_context_table", lambda: None)
    with pytest.raises(ValueError, match="recorded deployment"):
        mint(registry, target_kind="ec2-instance", target_ref="i-example")
    with pytest.raises(ValueError, match="approved guest role"):
        CrewRunStore(registry).mint(
            tenant_id="tenant",
            user_id="alice",
            session_id="session-a",
            lease_generation=2,
            lease_expires_at=NOW + 300,
            target_kind="ec2-instance",
            target_ref="i-example",
            deployment_id="example-deployment",
            now=NOW,
        )
    run_id = mint(registry, target_kind="ec2-instance", target_ref="i-example", deployment_id="example-deployment")
    row = await read_routing_run(run_id)
    assert row["deployment_id"] == "example-deployment"
    assert row["target_ref"] == "i-example"
    assert row["host_role_arn"] == "arn:aws:iam::000000000000:role/guest"


def test_ec2_run_renewal_requires_current_owner_generation_and_live_marker(registry):
    store = CrewRunStore(registry, host_role_arn="arn:aws:iam::000000000000:role/guest")
    run_id = mint(registry, target_kind="ec2-instance", target_ref="i-example", deployment_id="example-deployment")
    arguments = dict(
        tenant_id="tenant",
        user_id="alice",
        session_id="session-a",
        lease_generation=2,
        target_ref="i-example",
        run_id=run_id,
        now=NOW + 200,
        lease_expires_at=NOW + 600,
    )
    with pytest.raises(CrewRunConflictError):
        store.renew_for_lease(**{**arguments, "target_ref": "i-foreign"})
    assert store.read_run(run_id)["lease_expires_at"] == NOW + 300
    store.renew_for_lease(**arguments)
    assert store.read_run(run_id)["lease_expires_at"] == NOW + 600
    with pytest.raises(CrewRunConflictError):
        store.renew_for_lease(**{**arguments, "now": NOW + 601, "lease_expires_at": NOW + 900})
    assert store.revoke_for_lease(tenant_id="tenant", session_id="session-a", lease_generation=2, expected_run_id=run_id)
    with pytest.raises(CrewRunConflictError):
        store.renew_for_lease(**arguments)
