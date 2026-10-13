"""Reject copied or out-of-scope EC2 enrollment before creating a run."""

import hashlib
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import pytest
from moto import mock_aws
from sqlalchemy import func, select

from src.agentauth.chat_crew_run import CrewRunStore
from src.shared.models.dev_box import DevBox, DevBoxAccessSession, DevBoxDevice, DevBoxInstance
from tests.cloud_desktop.test_routes import client, context

pytest_plugins = ("tests.cloud_desktop.test_routes",)

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "user-services" / "dev-box"))
from controller.identity import reconcile_enrollment  # noqa: E402


class Instance:
    def __init__(self, *, instance_id="i-0123456789abcdef0", owner="alice", org="one", box_id="host-box", generation=1):
        self.instance_id = instance_id
        self.owner = owner
        self.org = org
        self.box_id = box_id
        self.generation = generation

    def describe_instances(self, **arguments):
        assert arguments["InstanceIds"] == ["i-0123456789abcdef0"]
        tags = {
            "adp:component": "dev-box",
            "adp:deployment-id": "test-deployment",
            "adp:owner-id": self.owner,
            "adp:box-id": self.box_id,
            "adp:generation": str(self.generation),
        }
        return {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceId": self.instance_id,
                            "State": {"Name": "running"},
                            "Tags": [{"Key": key, "Value": value} for key, value in tags.items()],
                        }
                    ]
                }
            ]
        }


class InstanceProof:
    def __init__(self, *, challenge_digest, public_key_digest="a" * 64):
        self.challenge_digest = challenge_digest
        self.public_key_digest = public_key_digest
        self.requests = 0

    def send_command(self, **arguments):
        self.requests += 1
        assert arguments["InstanceIds"] == ["i-0123456789abcdef0"]
        return {"Command": {"CommandId": "command"}}

    def get_command_invocation(self, **arguments):
        assert arguments == {"CommandId": "command", "InstanceId": "i-0123456789abcdef0"}
        return {
            "Status": "Success",
            "StandardOutputContent": (
                f"{self.challenge_digest}  /run/adp/dev-box-enrollment\n{self.public_key_digest}  /run/adp/dev-box-public-key\n"
            ),
        }


class DelayedInstanceProof(InstanceProof):
    def __init__(self, *, statuses, **kwargs):
        super().__init__(**kwargs)
        self.statuses = iter(statuses)
        self.reads = 0

    def get_command_invocation(self, **arguments):
        from botocore.exceptions import ClientError

        self.reads += 1
        status = next(self.statuses, "Success")
        if status == "InvocationDoesNotExist":
            raise ClientError({"Error": {"Code": status}}, "GetCommandInvocation")
        result = super().get_command_invocation(**arguments)
        result["Status"] = status
        return result


@pytest.fixture
async def approved(database):
    async with database() as db:
        db.add(
            DevBox(
                id="host-box",
                user_id="alice",
                org_id="one",
                deployment_id="test-deployment",
                template_id="t1",
                template_revision="r1",
                profile="crew",
                machine_generation=1,
                status="running",
                desired_state="running",
                observed_state="running",
            )
        )
        await db.flush()
        db.add(
            DevBoxInstance(
                box_id="host-box",
                user_id="alice",
                org_id="one",
                deployment_id="test-deployment",
                machine_generation=1,
                provider_instance_id="i-0123456789abcdef0",
                template_revision="r1",
                observed_state="running",
            )
        )
        await db.commit()
    url = "/cloud-desktops/host-box/host-enrollment"
    response = client(database, context("alice-sub")).post(url, json={"public_key_digest": "a" * 64})
    assert response.status_code == 201
    return database, response.json(), url


@pytest.fixture
def run_store():
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="host-enrollment-negative",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}, {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"}, {"AttributeName": "arrived_at", "AttributeType": "S"}],
        )
        yield CrewRunStore(table, host_role_arn="arn:aws:iam::000000000000:role/guest")


@pytest.mark.parametrize("failure", ["foreign_instance", "foreign_owner", "retired_generation", "expired_challenge", "wrong_challenge", "wrong_key"])
@pytest.mark.asyncio
async def test_invalid_host_proof_never_creates_a_run(approved, run_store, failure):
    factory, approval, url = approved
    foreign = client(factory, context("other-sub", "two")).post(url, json={"public_key_digest": "b" * 64})
    assert foreign.status_code == 404
    assert "i-0123456789abcdef0" not in foreign.text and "alice" not in foreign.text
    forged = client(factory, context("alice-sub")).post(
        url, json={"public_key_digest": "b" * 64, "user_id": "other", "instance_id": "i-11111111111111111", "machine_generation": 2}
    )
    assert forged.status_code == 422
    async with factory() as db:
        if failure == "retired_generation":
            box = await db.get(DevBox, "host-box")
            box.machine_generation = 2
        elif failure == "expired_challenge":
            device = await db.get(DevBoxDevice, approval["device_id"])
            device.enrollment_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    digest = hashlib.sha256(approval["challenge"].encode()).hexdigest()
    witness = InstanceProof(
        challenge_digest="0" * 64 if failure == "wrong_challenge" else digest,
        public_key_digest="b" * 64 if failure == "wrong_key" else "a" * 64,
    )
    provider = Instance(
        instance_id="i-11111111111111111" if failure == "foreign_instance" else "i-0123456789abcdef0",
        owner="other" if failure == "foreign_owner" else "alice",
    )
    assert await reconcile_enrollment(factory, provider, witness, run_store, approval["device_id"]) is None
    assert run_store.table.scan()["Count"] == 0
    async with factory() as db:
        assert await db.scalar(select(func.count(DevBoxAccessSession.id))) == 0
        assert (await db.get(DevBoxDevice, approval["device_id"])).enrollment_consumed_at is None
    if failure in {"foreign_owner", "retired_generation", "expired_challenge", "foreign_instance"}:
        assert witness.requests == 0


@pytest.mark.asyncio
async def test_consumed_enrollment_cannot_issue_a_second_run(approved, run_store):
    factory, approval, url = approved
    digest = hashlib.sha256(approval["challenge"].encode()).hexdigest()
    witness = InstanceProof(challenge_digest=digest)
    run_id = await reconcile_enrollment(factory, Instance(), witness, run_store, approval["device_id"])
    assert run_id
    assert await reconcile_enrollment(factory, Instance(), witness, run_store, approval["device_id"]) is None
    assert client(factory, context("alice-sub")).post(url, json={"public_key_digest": "b" * 64}).status_code == 409
    assert run_store.table.scan()["Count"] == 2
    async with factory() as db:
        assert await db.scalar(select(func.count(DevBoxAccessSession.id))) == 1


@pytest.fixture
async def active_host(approved, run_store, monkeypatch):
    from types import SimpleNamespace

    factory, approval, _ = approved
    challenge_digest = hashlib.sha256(approval["challenge"].encode()).hexdigest()
    run_id = await reconcile_enrollment(factory, Instance(), InstanceProof(challenge_digest=challenge_digest), run_store, approval["device_id"])
    assert run_id
    monkeypatch.setattr(
        "src.proxy.bedrock_principal.get_settings", lambda: SimpleNamespace(webhook_events_table=run_store.table.name, aws_region="us-east-1")
    )
    monkeypatch.setattr("src.proxy.bedrock_principal._get_context_table", lambda: None)
    return factory, run_store, run_id


def worker_context():
    from src.shared.schemas.auth import TokenContext

    identity = TokenContext(
        user_id="gateway-service",
        org_id="one",
        team_id="",
        department_id="",
        account_type="service",
        auth_source="iam",
        scope="internal",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    identity._dev_box_instance_id = "i-0123456789abcdef0"
    identity._dev_box_role_arn = "arn:aws:iam::000000000000:role/guest"
    return identity


@pytest.mark.asyncio
async def test_failed_stop_fence_never_admits_successor_and_confirmed_stop_revokes_run(active_host, monkeypatch):
    from src.proxy.bedrock_principal import BedrockRoutingIdentityError, resolve_routing_principal

    factory, store, run_id = active_host
    http = client(factory, context("alice-sub"))
    stop = "/cloud-desktops/host-box/stop"

    class Unavailable:
        def read_run(self, _run_id):
            raise RuntimeError("registry unavailable")

    monkeypatch.setattr("src.cloud_desktop.host_fencing.current_crew_store", Unavailable)
    refused = http.post(stop, headers={"Idempotency-Key": "stop"})
    assert refused.status_code == 503
    async with factory() as db:
        assert (await db.get(DevBox, "host-box")).desired_state == "running"
        assert await db.scalar(select(func.count(DevBoxAccessSession.id))) == 1
        assert (await resolve_routing_principal(db, worker_context(), agent_run_id=run_id))[1] == "alice"

    monkeypatch.setattr("src.cloud_desktop.host_fencing.current_crew_store", lambda: store)
    admitted = http.post(stop, headers={"Idempotency-Key": "stop"})
    assert admitted.status_code == 202, admitted.text
    assert http.post(stop, headers={"Idempotency-Key": "stop"}).json() == admitted.json()
    assert store.read_run(run_id) is None
    async with factory() as db:
        box = await db.get(DevBox, "host-box")
        assert box.auth_readiness == "fenced" and box.desired_state == "stopped"
        session = await db.scalar(select(DevBoxAccessSession))
        assert session.terminated_at is not None
        assert (await db.get(DevBoxDevice, session.device_id)).revoked_at is not None
        with pytest.raises(BedrockRoutingIdentityError):
            await resolve_routing_principal(db, worker_context(), agent_run_id=run_id)


@pytest.mark.parametrize("revocation", ["membership", "policy"])
@pytest.mark.asyncio
async def test_offboarding_fences_unattended_run_before_next_request(active_host, monkeypatch, revocation):
    from controller.worker import scan_once

    from src.proxy.bedrock_principal import BedrockRoutingIdentityError, resolve_routing_principal
    from src.shared.models.dev_box import DevBoxPolicy
    from src.shared.models.onboarding import TenantMembership

    factory, store, run_id = active_host
    async with factory() as db:
        if revocation == "policy":
            policy = await db.scalar(select(DevBoxPolicy).where(DevBoxPolicy.org_id == "one"))
            policy.enabled = False
        else:
            member = await db.scalar(select(TenantMembership).where(TenantMembership.user_id == "alice"))
            member.revoked_at = datetime.now(UTC)
        await db.commit()
    async with factory() as db:
        with pytest.raises(BedrockRoutingIdentityError):
            await resolve_routing_principal(db, worker_context(), agent_run_id=run_id)
    assert await scan_once(factory, Instance(), InstanceProof(challenge_digest="unused"), "test-deployment", None, "worker", run_store=store) == 1
    assert store.read_run(run_id) is None
    async with factory() as db:
        assert (await db.get(DevBox, "host-box")).auth_readiness == "fenced"
    assert client(factory, context("alice-sub")).post("/cloud-desktops/host-box/start", headers={"Idempotency-Key": "retry"}).status_code in (
        403,
        409,
    )


@pytest.mark.asyncio
async def test_controller_renews_current_host_without_owner_browser_and_stop_prevents_renewal(active_host, monkeypatch):
    from controller.worker import scan_once

    from src.agentauth.chat_crew_run import CrewRunConflictError
    from src.proxy.bedrock_principal import resolve_routing_principal

    factory, store, run_id = active_host
    row = store.read_run(run_id)
    old_expiry = int((datetime.now(UTC) + timedelta(seconds=50)).timestamp())
    store.table.update_item(
        Key={"event_id": run_id, "arrived_at": row["arrived_at"]},
        UpdateExpression="SET lease_expires_at = :expires",
        ExpressionAttributeValues={":expires": old_expiry},
    )
    async with factory() as db:
        session = await db.scalar(select(DevBoxAccessSession))
        session.expires_at = datetime.now(UTC) + timedelta(seconds=40)
        await db.commit()
    async with factory() as db:
        assert (await resolve_routing_principal(db, worker_context(), agent_run_id=run_id))[1] == "alice"
    digest = await _stored_challenge_digest(factory)
    assert await scan_once(factory, Instance(), InstanceProof(challenge_digest=digest), "test-deployment", None, "worker", run_store=store) == 1
    renewed = store.read_run(run_id)
    assert renewed["lease_expires_at"] > old_expiry
    async with factory() as db:
        session = await db.scalar(select(DevBoxAccessSession))
        assert session.expires_at.replace(tzinfo=UTC) > datetime.now(UTC) + timedelta(minutes=4)
    monkeypatch.setattr("src.cloud_desktop.host_fencing.current_crew_store", lambda: store)
    assert client(factory, context("alice-sub")).post("/cloud-desktops/host-box/stop", headers={"Idempotency-Key": "fence"}).status_code == 202
    with pytest.raises(CrewRunConflictError):
        store.renew_for_lease(
            tenant_id="one",
            user_id="alice",
            session_id="host-box",
            lease_generation=1,
            target_ref="i-0123456789abcdef0",
            run_id=run_id,
            now=int(datetime.now(UTC).timestamp()),
            lease_expires_at=int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()),
        )
    assert store.read_run(run_id) is None


async def _stored_challenge_digest(factory):
    async with factory() as db:
        device = await db.scalar(select(DevBoxDevice))
        return device.enrollment_digest


@pytest.mark.asyncio
async def test_enrollment_polls_the_same_delayed_command(approved, run_store, monkeypatch):
    monkeypatch.setattr("controller.identity.ATTESTATION_POLL_SECONDS", 0, raising=False)
    factory, approval, _ = approved
    proof = DelayedInstanceProof(
        challenge_digest=await _stored_challenge_digest(factory),
        statuses=["InvocationDoesNotExist", "Pending", "InProgress", "Success"],
    )
    run_id = await reconcile_enrollment(factory, Instance(), proof, run_store, approval["device_id"])
    assert run_id and run_store.read_run(run_id)
    assert proof.requests == 1 and proof.reads == 4


@pytest.mark.asyncio
async def test_renewal_polls_the_same_delayed_command(active_host, monkeypatch):
    from controller.identity import renew_host_run

    monkeypatch.setattr("controller.identity.ATTESTATION_POLL_SECONDS", 0, raising=False)
    factory, store, run_id = active_host
    async with factory() as db:
        session = await db.scalar(select(DevBoxAccessSession))
        session.expires_at = datetime.now(UTC) + timedelta(seconds=40)
        session_id = session.id
        await db.commit()
    proof = DelayedInstanceProof(
        challenge_digest=await _stored_challenge_digest(factory),
        statuses=["InvocationDoesNotExist", "InProgress", "Success"],
    )
    assert await renew_host_run(factory, Instance(), proof, store, session_id)
    assert store.read_run(run_id)["lease_expires_at"] > (datetime.now(UTC) + timedelta(minutes=4)).timestamp()
    assert proof.requests == 1 and proof.reads == 3


@pytest.mark.parametrize("status", ["Failed", "TimedOut", "Cancelled", "Cancelling", "InProgress"])
@pytest.mark.asyncio
async def test_attestation_failure_or_timeout_does_not_mint(approved, run_store, monkeypatch, status):
    from itertools import repeat

    monkeypatch.setattr("controller.identity.ATTESTATION_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr("controller.identity.ATTESTATION_POLL_SECONDS", 0.005)
    factory, approval, _ = approved
    proof = DelayedInstanceProof(challenge_digest=await _stored_challenge_digest(factory), statuses=repeat(status))
    assert await reconcile_enrollment(factory, Instance(), proof, run_store, approval["device_id"]) is None
    assert proof.requests == 1
    assert run_store.table.scan()["Items"] == []
    async with factory() as db:
        assert (await db.get(DevBoxDevice, approval["device_id"])).enrollment_consumed_at is None


@pytest.mark.parametrize("operation", ["enroll", "renew"])
@pytest.mark.parametrize("revocation", ["expiry", "membership", "policy", "device"])
@pytest.mark.asyncio
async def test_attestation_rechecks_authority_before_mint_or_renew(approved, run_store, monkeypatch, operation, revocation):
    from controller import identity

    from src.shared.models.dev_box import DevBoxPolicy
    from src.shared.models.onboarding import TenantMembership

    factory, approval, _ = approved
    digest = await _stored_challenge_digest(factory)
    if operation == "renew":
        run_id = await reconcile_enrollment(factory, Instance(), InstanceProof(challenge_digest=digest), run_store, approval["device_id"])
        original_row = run_store.read_run(run_id)
        async with factory() as db:
            access = await db.scalar(select(DevBoxAccessSession))
            access.expires_at = datetime.now(UTC) + timedelta(seconds=40)
            session_id = access.id
            await db.commit()
    original_attest = identity.attest_host

    async def revoke_after_provider_delay(*arguments):
        result = await original_attest(*arguments)
        async with factory() as db:
            if revocation == "expiry":
                if operation == "enroll":
                    device = await db.get(DevBoxDevice, approval["device_id"])
                    device.enrollment_expires_at = datetime.now(UTC) - timedelta(seconds=1)
                else:
                    access = await db.get(DevBoxAccessSession, session_id)
                    access.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            elif revocation == "membership":
                member = await db.scalar(select(TenantMembership).where(TenantMembership.user_id == "alice"))
                member.revoked_at = datetime.now(UTC)
            elif revocation == "policy":
                (await db.get(DevBoxPolicy, "p1")).enabled = False
            else:
                (await db.get(DevBoxDevice, approval["device_id"])).revoked_at = datetime.now(UTC)
            await db.commit()
        return result

    monkeypatch.setattr(identity, "attest_host", revoke_after_provider_delay)
    monkeypatch.setattr(identity, "ATTESTATION_POLL_SECONDS", 0)
    proof = DelayedInstanceProof(challenge_digest=digest, statuses=["InProgress", "Success"])
    if operation == "enroll":
        assert await reconcile_enrollment(factory, Instance(), proof, run_store, approval["device_id"]) is None
        assert run_store.table.scan()["Items"] == []
    else:
        assert not await identity.renew_host_run(factory, Instance(), proof, run_store, session_id)
        assert run_store.read_run(run_id) == original_row
    assert proof.requests == 1 and proof.reads == 2


@pytest.mark.parametrize("guest_state", ["unenrolled", "active", "retired"])
@pytest.mark.parametrize("run_kind", ["webhook", "eks-pod"])
@pytest.mark.parametrize("registry_role", ["canonical", "explicit"])
@pytest.mark.asyncio
async def test_registered_guest_cannot_select_a_foreign_non_host_run(active_host, monkeypatch, guest_state, run_kind, registry_role):
    from types import SimpleNamespace

    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from src.auth.middleware import TokenContextMiddleware
    from src.proxy.bedrock_principal import BedrockRoutingIdentityError, resolve_routing_principal
    from src.proxy.routes import get_proxy_service, router
    from src.shared.config import get_settings

    factory, store, host_run_id = active_host
    async with factory() as db:
        box = await db.get(DevBox, "host-box")
        if guest_state == "retired":
            box.machine_generation += 1
        elif guest_state == "unenrolled":
            box.auth_readiness = "pending"
            access = await db.scalar(select(DevBoxAccessSession))
            await db.delete(access)
        await db.commit()
    store.table.put_item(
        Item={
            "event_id": "bob-webhook-run",
            "arrived_at": "now",
            "kind": "webhook",
            "status": "running",
            "tenant_id": "one",
            "user_id": "bob",
            "root_human_id": "bob",
            "is_human_rooted": True,
        }
    )
    foreign_run_id = "bob-webhook-run"
    if run_kind == "eks-pod":
        now = int(datetime.now(UTC).timestamp())
        foreign_run_id = store.mint(
            tenant_id="one",
            user_id="bob",
            session_id="bob-session",
            lease_generation=1,
            lease_expires_at=now + 300,
            target_kind="eks-pod",
            target_ref="bob-pod",
            now=now,
        )
        header = {
            "status": "active",
            "sessionMode": "persistent",
            "sessionState": "running",
            "tenantId": "one",
            "ownerUserId": "bob",
            "ttl": now + 300,
            "chatLease": {"generation": 1, "sandbox_uid": "bob-pod", "run_id": "session-run", "expires_at": now + 300},
        }
        monkeypatch.setattr("src.proxy.bedrock_principal._get_context_table", lambda: SimpleNamespace(get_item=lambda **_: {"Item": header}))
    settings = get_settings().model_copy(update={"trust_apigw_headers": True, "apigw_provenance_secret": "offline-edge-proof"})
    monkeypatch.setattr("src.auth.middleware.get_settings", lambda: settings)
    monkeypatch.setattr("src.auth.caller_provenance.get_settings", lambda: settings)
    entry = {
        "agent_id": "guest",
        "agent_name": "guest",
        "org_id": "one",
        "team_id": "",
        "scope": "internal",
        "role_arn": "arn:aws:iam::000000000000:role/adp-dev-box-guest-example",
    }
    if registry_role == "explicit":
        entry.update(role_arn="arn:aws:iam::000000000000:role/guest", requires_host_identity=True)
    monkeypatch.setattr("src.auth.agent_registry.get_agent_registry_service", lambda: SimpleNamespace(get_agent_by_role_arn=lambda _arn: entry))
    routed = []

    class Service:
        async def invoke_model(self, model_id, body, identity, *, agent_run_id, **_kwargs):
            async with factory() as db:
                try:
                    _, owner = await resolve_routing_principal(db, identity, agent_run_id=agent_run_id)
                except BedrockRoutingIdentityError as exc:
                    raise HTTPException(403, "Run not authorized") from exc
            routed.append(owner)
            return {"content": [{"text": "reply"}]}

    app = FastAPI()
    app.add_middleware(TokenContextMiddleware)
    app.include_router(router)
    app.dependency_overrides[get_proxy_service] = Service
    headers = {
        "X-Caller-Identity": f"arn:aws:sts::000000000000:assumed-role/{entry['role_arn'].rsplit('/', 1)[-1]}/i-0123456789abcdef0",
        "X-Adp-Edge-Provenance": "offline-edge-proof",
        "X-Agent-RunId": foreign_run_id,
    }
    http = TestClient(app)
    refused = http.post("/model/approved-model/invoke", headers=headers, json={})
    assert refused.status_code == 403, refused.text
    assert not routed
    assert "bob" not in refused.text
    from src.auth.agent_registry import agent_entry_to_token_context

    async with factory() as db:
        with pytest.raises(BedrockRoutingIdentityError) as denied:
            await resolve_routing_principal(db, agent_entry_to_token_context(entry), agent_run_id=foreign_run_id)
        assert denied.value.details["reason"] == "host_run_required"
    assert http.post("/model/approved-model/invoke", headers={**headers, "X-Agent-RunId": ""}, json={}).status_code == 403
    host_row = store.read_run(host_run_id)
    store.table.update_item(
        Key={"event_id": host_run_id, "arrived_at": host_row["arrived_at"]},
        UpdateExpression="SET host_role_arn = :role",
        ExpressionAttributeValues={":role": entry["role_arn"]},
    )
    own = http.post("/model/approved-model/invoke", headers={**headers, "X-Agent-RunId": host_run_id}, json={})
    assert own.status_code == (200 if guest_state == "active" else 403), own.text
    assert routed == (["alice"] if guest_state == "active" else [])
    routed.clear()
    entry.update(agent_id="worker", role_arn="arn:aws:iam::000000000000:role/worker", requires_host_identity=False)
    headers["X-Caller-Identity"] = "arn:aws:sts::000000000000:assumed-role/worker/job"
    permitted = http.post("/model/approved-model/invoke", headers=headers, json={})
    assert permitted.status_code == 200, permitted.text
    assert routed == ["bob"]


@pytest.mark.asyncio
async def test_stop_does_not_admit_successor_while_revocation_is_in_flight(active_host, monkeypatch):
    import asyncio
    from threading import Event

    from src.proxy.bedrock_principal import read_routing_run

    factory, store, run_id = active_host
    entered = Event()
    proceed = Event()

    class PausedStore:
        def read_run(self, identifier):
            return store.read_run(identifier)

        def revoke_for_lease(self, **arguments):
            entered.set()
            if not proceed.wait(timeout=5):
                raise TimeoutError("fence did not complete")
            return store.revoke_for_lease(**arguments)

    monkeypatch.setattr("src.cloud_desktop.host_fencing.current_crew_store", PausedStore)
    http = client(factory, context("alice-sub"))
    pending = asyncio.create_task(asyncio.to_thread(http.post, "/cloud-desktops/host-box/stop", headers={"Idempotency-Key": "race-stop"}))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert not pending.done()
        assert await read_routing_run(run_id) is not None
    finally:
        proceed.set()
    admitted = await pending
    assert admitted.status_code == 202, admitted.text
    assert await read_routing_run(run_id) is None
    assert store.read_run(run_id) is None


@pytest.mark.parametrize(
    "path",
    [
        "/model/approved-model/invoke-with-response-stream",
        "/bedrock/invoke-with-response-stream",
        "/v1/chat/completions",
        "/v1/messages",
    ],
)
@pytest.mark.asyncio
async def test_host_run_cannot_enter_streaming_or_other_model_routes(active_host, path):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from src.proxy.routes import get_proxy_service, get_token_context, router

    factory, _, run_id = active_host
    app = FastAPI()
    app.include_router(router)

    async def authenticated(request: Request):
        request.state.token_context = worker_context()
        return request.state.token_context

    app.dependency_overrides[get_token_context] = authenticated
    app.dependency_overrides[get_proxy_service] = lambda: None
    response = TestClient(app).post(
        path,
        headers={"x-agent-runid": run_id},
        json={"model": "approved-model", "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 403, response.text
    assert "host-box" not in response.text and "i-0123456789abcdef0" not in response.text
    async with factory() as db:
        assert (await db.scalar(select(DevBoxAccessSession))).terminated_at is None


@pytest.mark.asyncio
async def test_host_run_uses_one_provider_attempt_after_identity_check(active_host):
    from src.proxy.bedrock_enforcement import RoutingDecision
    from src.proxy.bedrock_principal import resolve_routing_principal
    from src.proxy.service import ProxyService

    factory, _, run_id = active_host
    identity = worker_context()
    async with factory() as db:
        await resolve_routing_principal(db, identity, agent_run_id=run_id)
    assert identity._dev_box_host_run_id == run_id

    class Pool:
        async def get_client(self, credentials, *, single_attempt=False):
            assert credentials is None
            return single_attempt

    service = ProxyService.__new__(ProxyService)
    service._pool_service = Pool()
    assert await service._client_for_request(RoutingDecision(), identity) is True
    assert await service._client_for_request(RoutingDecision(), worker_context()) is False


@pytest.mark.asyncio
async def test_release_waits_for_authoritative_revocation(active_host, monkeypatch):
    factory, store, run_id = active_host
    http = client(factory, context("alice-sub"))
    url = "/cloud-desktops/host-box/release"
    options = {"workspace_retention": "retain"}

    class Unavailable:
        def read_run(self, identifier):
            raise RuntimeError("run registry unavailable")

    monkeypatch.setattr("src.cloud_desktop.host_fencing.current_crew_store", Unavailable)
    refused = http.post(url, headers={"Idempotency-Key": "release"}, json=options)
    assert refused.status_code == 503
    async with factory() as db:
        assert (await db.get(DevBox, "host-box")).machine_generation == 1
        assert await db.scalar(select(func.count(DevBoxAccessSession.id))) == 1
    assert store.read_run(run_id) is not None

    monkeypatch.setattr("src.cloud_desktop.host_fencing.current_crew_store", lambda: store)
    admitted = http.post(url, headers={"Idempotency-Key": "release"}, json=options)
    assert admitted.status_code == 202, admitted.text
    assert store.read_run(run_id) is None
    async with factory() as db:
        box = await db.get(DevBox, "host-box")
        assert box.auth_readiness == "fenced" and box.desired_state == "released"


@pytest.mark.asyncio
async def test_host_model_route_requires_its_verified_instance_and_scrubs_audit(active_host, monkeypatch, caplog):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from src.proxy.bedrock_principal import BedrockRoutingIdentityError, resolve_routing_principal
    from src.proxy.routes import get_proxy_service, get_token_context, router

    factory, _, run_id = active_host
    caller = [None]
    monkeypatch.setattr("src.auth.caller_provenance.verified_caller_identity", lambda _request: caller[0])
    app = FastAPI()
    app.include_router(router)
    calls = []
    logs = []

    async def authenticated(request: Request):
        request.state.token_context = worker_context()
        request.state.token_context._dev_box_instance_id = None
        request.state.token_context._dev_box_role_arn = None
        return request.state.token_context

    class Service:
        async def invoke_model(self, model_id, body, identity, *, agent_run_id, **_kwargs):
            async with factory() as db:
                assert (await resolve_routing_principal(db, identity, agent_run_id=agent_run_id))[1] == "alice"
            calls.append((model_id, body))
            return {"content": [{"text": "reply"}]}

    app.dependency_overrides[get_token_context] = authenticated
    app.dependency_overrides[get_proxy_service] = Service

    class Audit:
        def log_chat_async(self, **facts):
            logs.append(facts)

    monkeypatch.setattr("src.proxy.routes.get_chat_logging_service", Audit)
    http = TestClient(app)
    request = {"messages": [{"role": "user", "content": "test"}]}
    headers = {"X-Agent-RunId": run_id, "Authorization": "sensitive-signature"}
    for actor in (
        None,
        "arn:aws:sts::000000000000:assumed-role/guest/i-11111111111111111",
        "arn:aws:sts::000000000000:assumed-role/guest/i-invalid",
        "arn:aws:sts::000000000000:assumed-role/other/i-0123456789abcdef0",
    ):
        caller[0] = actor
        refused = http.post("/model/approved-model/invoke", json=request, headers=headers)
        assert refused.status_code == 403, refused.text
        assert run_id not in refused.text and "i-0123456789abcdef0" not in refused.text
    assert not calls and not logs

    caller[0] = "arn:aws:sts::000000000000:assumed-role/guest/i-0123456789abcdef0"
    permitted = http.post("/model/approved-model/invoke", json=request, headers=headers)
    assert permitted.status_code == 200, permitted.text
    assert calls == [("approved-model", request)]
    assert len(logs) == 1
    assert logs[0]["headers"] is None
    assert logs[0]["request_body"] == logs[0]["response_body"] == {}
    assert run_id not in str(logs[0]) and "sensitive-signature" not in str(logs[0])
    assert run_id not in caplog.text and "sensitive-signature" not in caplog.text

    async with factory() as db:
        wrong = worker_context()
        wrong._dev_box_instance_id = "i-11111111111111111"
        with pytest.raises(BedrockRoutingIdentityError) as refused:
            await resolve_routing_principal(db, wrong, agent_run_id=run_id)
        assert refused.value.details["reason"] == "host_fenced"


@pytest.mark.asyncio
@pytest.mark.parametrize("preloaded_common", [False, True])
async def test_existing_ec2_harness_checks_mounted_host_identity_and_fencing(approved, run_store, monkeypatch, preloaded_common):
    import asyncio
    import importlib.util
    from types import ModuleType

    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from src.proxy.bedrock_principal import resolve_routing_principal
    from src.proxy.routes import get_proxy_service, get_token_context, router

    factory, pending, _ = approved
    async with factory() as db:
        await db.delete(await db.get(DevBoxDevice, pending["device_id"]))
        await db.commit()
    common_before = ModuleType("common") if preloaded_common else None
    if common_before is None:
        monkeypatch.delitem(sys.modules, "common", raising=False)
    else:
        monkeypatch.setitem(sys.modules, "common", common_before)
    remote_root = Path(__file__).resolve().parents[4] / "tests/e2e/cli_uplift/remote"
    module_names = ("common", "assistant_client", "assistant_baseline", "assistant_isolation_clients", "dev_box_lifecycle")
    modules_before = {name: sys.modules.get(name) for name in module_names}
    with monkeypatch.context() as imports:
        for name in module_names:
            spec = importlib.util.spec_from_file_location(name, remote_root / f"{name}.py")
            module = importlib.util.module_from_spec(spec)
            imports.setitem(sys.modules, name, module)
            spec.loader.exec_module(module)
        harness = module
    assert all(sys.modules.get(name) is modules_before[name] for name in module_names)
    assert harness.common.__file__ == str(remote_root / "common.py")
    monkeypatch.setattr(
        "src.proxy.bedrock_principal.get_settings",
        lambda: type("Settings", (), {"webhook_events_table": run_store.table.name, "aws_region": "us-east-1"})(),
    )
    owner = client(factory, context("alice-sub"))
    foreign = client(factory, context("other-sub", "two"))
    sessions = {"a1": owner, "b1": foreign}

    def mounted_request(_gateway, session, path, *, method="GET", body=None, key=None):
        response = session.request(method, path, json=body, headers={"Idempotency-Key": key} if key else None)
        return response.status_code, response.json()

    monkeypatch.setattr(harness, "request", mounted_request)
    app = FastAPI()
    app.include_router(router)
    caller = ["arn:aws:sts::000000000000:assumed-role/guest/i-0123456789abcdef0"]
    monkeypatch.setattr("src.auth.caller_provenance.verified_caller_identity", lambda _request: caller[0])

    async def authenticated(request: Request):
        request.state.token_context = worker_context()
        request.state.token_context._dev_box_instance_id = None
        request.state.token_context._dev_box_role_arn = None
        return request.state.token_context

    class Model:
        async def invoke_model(self, _model_id, _body, identity, *, agent_run_id, **_kwargs):
            async with factory() as db:
                principal, human = await resolve_routing_principal(db, identity, agent_run_id=agent_run_id)
            return {"root_human_id": human, "tenant_id": principal.org_id}

    app.dependency_overrides[get_token_context] = authenticated
    app.dependency_overrides[get_proxy_service] = Model
    monkeypatch.setattr("src.proxy.routes.get_chat_logging_service", lambda: type("Audit", (), {"log_chat_async": lambda *_args, **_kwargs: None})())
    model = TestClient(app)

    class Probe:
        def public_key_digest(self, _actor, _box_id):
            return "a" * 64

        def attest(self, _actor, _box_id, device_id, challenge):
            digest = hashlib.sha256(challenge.encode()).hexdigest()
            return asyncio.run(reconcile_enrollment(factory, Instance(), InstanceProof(challenge_digest=digest), run_store, device_id))

        def invoke(self, _actor, _box_id, run_id, variant):
            caller[0] = "arn:aws:sts::000000000000:assumed-role/guest/i-0123456789abcdef0"
            path = "/model/approved-model/invoke"
            if variant == "foreign_instance":
                caller[0] = "arn:aws:sts::000000000000:assumed-role/guest/i-11111111111111111"
            elif variant == "foreign_role":
                caller[0] = "arn:aws:sts::000000000000:assumed-role/other/i-0123456789abcdef0"
            elif variant == "foreign_run":
                run_id = "00000000-0000-4000-8000-000000000000"
            elif variant == "direct_bedrock":
                return 403, {}
            elif variant == "other_route":
                path = "/bedrock/invoke"
            response = model.post(path, json={"messages": []}, headers={"X-Agent-RunId": run_id})
            return response.status_code, response.json()

    probe = Probe()
    run_id = await asyncio.to_thread(
        harness.verify_host_identity,
        "https://example.invalid",
        sessions,
        {"a1": {"canonical_user_id": "alice", "tenant_id": "one"}},
        "a1",
        "host-box",
        probe,
    )
    assert run_store.read_run(run_id)["host_role_arn"] == "arn:aws:iam::000000000000:role/guest"
    monkeypatch.setattr("src.cloud_desktop.host_fencing.current_crew_store", lambda: run_store)
    assert owner.post("/cloud-desktops/host-box/stop", headers={"Idempotency-Key": "fence"}).status_code == 202
    stale_status, _ = await asyncio.to_thread(probe.invoke, "a1", "host-box", run_id, "stale")
    assert stale_status == 403


@pytest.mark.asyncio
async def test_controller_keeps_fencing_but_does_not_admit_host_without_gateway_grant(approved, run_store):
    from controller.worker import scan_once

    factory, approval, _ = approved
    run_store.host_role_arn = None
    witness = InstanceProof(challenge_digest=hashlib.sha256(approval["challenge"].encode()).hexdigest())
    assert await scan_once(factory, Instance(), witness, "test-deployment", None, "worker", run_store=run_store) == 0
    assert witness.requests == 0
    assert run_store.table.scan()["Count"] == 0
    async with factory() as db:
        assert (await db.get(DevBox, "host-box")).auth_readiness != "ready"
        assert await db.scalar(select(func.count(DevBoxAccessSession.id))) == 0
        assert (await db.get(DevBoxDevice, approval["device_id"])).enrollment_consumed_at is None


@pytest.mark.asyncio
async def test_automatic_lease_stop_fences_host_before_scheduling(active_host):
    from controller.worker import schedule_stops
    from fastapi import HTTPException

    from src.shared.models.dev_box import DevBoxOperation

    factory, store, run_id = active_host
    async with factory() as db:
        box = await db.get(DevBox, "host-box")
        box.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()

    class Unavailable:
        def read_run(self, _run_id):
            raise OSError("registry unavailable")

    with pytest.raises(HTTPException) as refused:
        await schedule_stops(factory, "test-deployment", run_store=Unavailable())
    assert refused.value.status_code == 503
    async with factory() as db:
        assert (await db.get(DevBox, "host-box")).desired_state == "running"
        assert await db.scalar(select(func.count(DevBoxOperation.id))) == 0
    assert store.read_run(run_id) is not None

    assert await schedule_stops(factory, "test-deployment", run_store=store) == 1
    assert store.read_run(run_id) is None
    async with factory() as db:
        box = await db.get(DevBox, "host-box")
        assert box.desired_state == "stopped" and box.auth_readiness == "fenced"
        assert (await db.scalar(select(DevBoxOperation))).action == "stop"
