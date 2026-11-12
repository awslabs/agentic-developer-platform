"""Real native SQL and HTTP bootstrap across one closed observer delivery."""

import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.agentauth import bootstrap as bootstrap_module
from src.agentauth.bootstrap import BootstrapRefusedError, envelope_digest, issue_bound_credential
from src.agentauth.task_delivery import TaskDelivery
from src.agentauth.workload import VerifiedPod
from src.internal import domain_current_identity
from src.internal import domain_observation_continuation as continuation
from src.internal import domain_operation_dispatch as dispatch_module
from src.internal.domain_operation_dispatch import paid_operation, provision
from src.internal.domain_operation_store import binding_for
from tests.internal.test_paid_domain_operation_postgres import (  # noqa: F401
    DIGEST,
    ORG,
    WORKSPACE,
    kubernetes,
    paid,
    pg_server,
    pg_url,
    store,
)

OLD_UID = "80f70985-4b31-4735-8856-6713b966c776"
NEW_UID = "be427e1b-b3b7-4cb5-b896-cbf3b67d5ec0"
AUDIT = "a2f6ad28-676c-43ba-b391-f88e436b8df8"


async def snapshot(context):
    """Compare every original SQL table, including immutable native journals."""
    async with context.connect() as connection:
        names = await connection.fetch(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema() AND table_type='BASE TABLE' ORDER BY table_name"
        )
        return {
            row["table_name"]: [
                value["data"]
                for value in await connection.fetch(f'SELECT row_to_json(t)::text AS data FROM "{row["table_name"]}" t ORDER BY row_to_json(t)::text')
            ]
            for row in names
        }


@pytest.fixture
async def native(paid, monkeypatch, request):  # noqa: F811
    from harness_jobs.leases import acquire

    configured = json.loads(os.environ["ADP_DOMAIN_OPERATION_BINDINGS"])
    configured[0]["current_identity_enforced"] = True
    monkeypatch.setenv("ADP_DOMAIN_OPERATION_BINDINGS", json.dumps(configured))
    humans = AsyncMock()
    monkeypatch.setattr(domain_current_identity, "revalidate_original_humans", humans)
    binding = binding_for("superplane", ORG)
    async with paid.connect() as connection:
        await acquire(connection, operation_id="original-operation", holder="dead-run#1", attempt_id="dead-run#1")
        await connection.execute("UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second'")
        await connection.execute("UPDATE harness_operations SET state='running',version=version+1")
        operation = await paid_operation(binding, "original-operation", connection=connection)
        lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
    identity = {key: operation[key] for key in ("operation_id", "job_id", "attempt_id", "org_id", "workspace_id")}
    identity.update(domain="superplane", domain_org_id=ORG, adp_org_id="tenant", mode="recovery")
    # Fixture establishment uses the maintained provisioner for the fixed final
    # slot, representing five previously exhausted ordinary delivery windows.
    expired = getattr(request, "param", False)
    issued_at = datetime.now(UTC) - (timedelta(hours=2) if expired else timedelta())

    class OriginalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return issued_at

    with monkeypatch.context() as past:
        past.setattr(dispatch_module, "datetime", OriginalClock)
        past.setattr(bootstrap_module, "datetime", OriginalClock)
        mapping = provision(paid.store, binding, identity, operation, lease["fence_token"], allow_retry=True, retry=5, allow_observer=True)
    envelope = mapping["envelope"]
    paid.sqs.send_message(QueueUrl=paid.queue, MessageBody=json.dumps(envelope))
    state = paid.kubernetes[1]
    state.update(uid=OLD_UID, token_uid=OLD_UID)
    if expired:
        # Establish a past valid binding through the maintained stores under its
        # original clock. Never rewrite an immutable mapping or expiry to make
        # the predecessor expired. Fresh HTTP calls below use the real clock.
        with monkeypatch.context() as past:
            past.setattr(bootstrap_module, "datetime", OriginalClock)
            historical_delivery = TaskDelivery(store=paid.store, sqs=paid.sqs, queue_url=paid.queue, clock=lambda: issued_at.timestamp())
            assert json.loads(historical_delivery.acquire(OLD_UID, wait_seconds=0)) == envelope
            record = paid.store.bind(
                invocation_id=envelope["message_id"],
                digest=envelope_digest(envelope),
                now=issued_at,
                pod=VerifiedPod(OLD_UID, "worker-a", "adp-agents", "agent-scaledjob-sa", "10.0.1.2", image_digest=DIGEST),
            )
            old_credential = issue_bound_credential(record, now=issued_at)["credential"]
        now = (issued_at + timedelta(seconds=1)).isoformat()
    else:
        acquired = await paid.post("/task/acquire")
        assert acquired.status_code == 200, acquired.text
        assert json.loads(acquired.json()["body"]) == envelope
        boot = await paid.post("/bootstrap", {"invocation_id": envelope["message_id"], "envelope_digest": envelope_digest(envelope)})
        assert boot.status_code == 200, boot.text
        old_credential = boot.json()["credential"]
        now = datetime.now(UTC).isoformat()
    selector = {key: identity[key] for key in ("operation_id", "job_id", "attempt_id", "org_id", "workspace_id")}
    audit = {
        "kind": "Event",
        "apiVersion": "audit.k8s.io/v1",
        "level": "RequestResponse",
        "stage": "ResponseComplete",
        "verb": "delete",
        "responseStatus": {"code": 200},
        "auditID": AUDIT,
        "stageTimestamp": now,
        "requestURI": "/api/v1/namespaces/adp-agents/pods/worker-a",
        "objectRef": {"resource": "pods", "namespace": "adp-agents", "name": "worker-a"},
        "responseObject": {
            "kind": "Pod",
            "apiVersion": "v1",
            "metadata": {"name": "worker-a", "uid": OLD_UID, "namespace": "adp-agents"},
            "spec": {
                "serviceAccountName": "agent-scaledjob-sa",
                "restartPolicy": "Never",
                "containers": [
                    {
                        "name": "agent-worker",
                        "image": "registry/worker@" + DIGEST,
                        "env": [{"name": "SUPERPLANE_OBSERVATION_ONLY", "value": json.dumps(selector)}],
                        "volumeMounts": [{"name": "state", "readOnly": True}],
                    }
                ],
            },
            "status": {
                "phase": "Failed",
                "containerStatuses": [
                    {
                        "name": "agent-worker",
                        "imageID": "registry/worker@" + DIGEST,
                        "state": {"terminated": {"exitCode": 1, "startedAt": envelope["arrived_at"], "finishedAt": now}},
                    }
                ],
            },
        },
    }
    logs = Mock()
    logs.filter_log_events.return_value = {"events": [{"eventId": "provider-delete", "message": json.dumps(audit)}]}
    monkeypatch.setattr(continuation, "aws_client", lambda service: logs)
    monkeypatch.setenv("AGENT_WORKER_AUDIT_LOG_GROUP", "/aws/eks/fixture-cluster/cluster")
    # Only the provider absence transport is replaced. TokenReview and every
    # bootstrap/assignment/native SQL check still execute their normal code.
    monkeypatch.setattr(paid.runtime.workloads, "is_absent", lambda *, name: name == "worker-a")
    body = {
        **paid.body,
        "mode": "recovery",
        "expected_version": operation["version"],
        "expected_fence": lease["fence_token"],
        "observation_continuation": {
            "predecessor_invocation_id": envelope["message_id"],
            "expected_workload_uid": OLD_UID,
            "expected_credential_epoch": 1,
            "audit_id": AUDIT,
            "audit_at": now,
        },
    }
    delivery = TaskDelivery(store=paid.store, sqs=paid.sqs, queue_url=paid.queue)
    return SimpleNamespace(**locals())


@pytest.mark.parametrize("native", [False, True], indirect=True, ids=["live-predecessor", "expired-predecessor"])
async def test_native_continuation_drains_predecessor_bootstraps_successor_and_preserves_sql(native):
    ctx = native
    before = await snapshot(ctx.paid)
    old_assignment = ctx.delivery.read(OLD_UID)
    predecessor = ctx.envelope["message_id"]
    old_grant = ctx.paid.store._read("TENANT#tenant", "GRANT#" + predecessor + "#1")
    old_authority_key = "AUTHORITY#" + old_grant["authority_reference_id"]["S"]
    old_authority = ctx.paid.store._read("TENANT#tenant", old_authority_key)
    if ctx.expired:
        assert datetime.fromisoformat(ctx.mapping["not_after"]) < datetime.now(UTC)
        with pytest.raises(BootstrapRefusedError):
            ctx.paid.store.live_grant(invocation_id=predecessor, tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    started = datetime.now(UTC)
    response = await ctx.paid.post("/dispatch", ctx.body, role="producer")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["invocation_id"] != predecessor
    receipt = continuation._receipt(ctx.paid.store, "tenant", predecessor)
    fresh_issued = datetime.fromisoformat(receipt["issued_at"])
    assert started.replace(microsecond=0) <= fresh_issued <= datetime.now(UTC)
    assert datetime.fromisoformat(result["not_after"]) - fresh_issued == timedelta(seconds=min(ctx.operation["max_runtime_seconds"], 3600))
    assert datetime.fromisoformat(receipt["predecessor_not_after"]) == datetime.fromisoformat(ctx.mapping["not_after"])
    assert ctx.paid.store._read("TENANT#tenant", old_authority_key) == old_authority
    successor_grant = ctx.paid.store._read("TENANT#tenant", "GRANT#" + result["principal"])
    assert successor_grant["authority_reference_id"] != old_grant["authority_reference_id"]
    assert successor_grant["allowed_actions"] == {"SS": ["monitor"]}
    assert successor_grant["target_relationships"] == {"SS": ["self"]}
    assert "delegable_actions" not in successor_grant
    duplicate = await ctx.paid.post("/dispatch", ctx.body, role="producer")
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json() == result
    assert continuation._receipt(ctx.paid.store, "tenant", predecessor) == receipt
    assert ctx.logs.filter_log_events.call_count == 1
    assert result["continuation"]["predecessor_invocation_id"] == predecessor
    assert await snapshot(ctx.paid) == before

    assert ctx.delivery.read(OLD_UID) == old_assignment
    assert (await ctx.paid.post("/recovery/scope", credential=ctx.old_credential)).status_code == 403
    # Put the original message back first. The normal acquisition route must
    # journal its actual acknowledgement, then select the one new invocation.
    ctx.paid.sqs.change_message_visibility(QueueUrl=ctx.paid.queue, ReceiptHandle=old_assignment["receipt"], VisibilityTimeout=0)
    ctx.state.update(uid=NEW_UID, token_uid=NEW_UID)
    acquired = await ctx.paid.post("/task/acquire")
    assert acquired.status_code == 200, acquired.text
    envelope = json.loads(acquired.json()["body"])
    assert envelope["message_id"] == result["invocation_id"]
    assigned = ctx.delivery.read(NEW_UID)
    assert len(assigned["discarded_acknowledgements"]) == 1
    discarded = ctx.paid.store._read("PODTASK#" + NEW_UID, "DISCARDED#" + assigned["discarded_acknowledgements"][0])
    assert discarded["invocation_id"] == {"S": predecessor}
    assert discarded["sqs_http_status"] == {"N": "200"}
    boot = await ctx.paid.post("/bootstrap", {"invocation_id": envelope["message_id"], "envelope_digest": envelope_digest(envelope)})
    assert boot.status_code == 200, boot.text
    credential = boot.json()["credential"]
    scope = await ctx.paid.post("/recovery/scope", credential=credential)
    assert scope.status_code == 200, scope.text
    assert scope.json()["subject"] == result["principal"]
    assert scope.json()["permissions"] == ["workspace:recover"]
    assert scope.json()["workspace_id"] == WORKSPACE
    assert scope.json()["observation_only"] is True
    assert (await ctx.paid.post("/lease", {"operation_id": "original-operation"}, credential=credential)).status_code == 403
    chained = {**ctx.body, "observation_continuation": {**ctx.body["observation_continuation"], "predecessor_invocation_id": result["invocation_id"]}}
    protected_before = {(v["pk"]["S"], v["sk"]["S"]): v for v in ctx.paid.store.client.scan(TableName=ctx.paid.store.table)["Items"]}
    assert (await ctx.paid.post("/dispatch", chained, role="producer")).status_code == 403
    assert {(v["pk"]["S"], v["sk"]["S"]): v for v in ctx.paid.store.client.scan(TableName=ctx.paid.store.table)["Items"]} == protected_before
    assert await snapshot(ctx.paid) == before


@pytest.mark.parametrize("native", [True], indirect=True)
@pytest.mark.parametrize("revocation", ["grant", "authority", "human"])
async def test_expiry_does_not_override_revocation_or_current_human_authority(native, revocation):
    ctx = native
    predecessor = ctx.envelope["message_id"]
    old_grant = ctx.paid.store._read("TENANT#tenant", "GRANT#" + predecessor + "#1")
    if revocation == "human":
        ctx.humans.side_effect = BootstrapRefusedError("original human revoked")
    else:
        sk = "GRANT#" + predecessor + "#1" if revocation == "grant" else "AUTHORITY#" + old_grant["authority_reference_id"]["S"]
        ctx.paid.store.client.update_item(
            TableName=ctx.paid.store.table,
            Key={"pk": {"S": "TENANT#tenant"}, "sk": {"S": sk}},
            UpdateExpression="SET #field=:value",
            ExpressionAttributeNames={"#field": "revoked" if revocation == "grant" else "status"},
            ExpressionAttributeValues={":value": {"BOOL": True} if revocation == "grant" else {"S": "revoked"}},
        )
    sql_before = await snapshot(ctx.paid)
    protected_before = {(v["pk"]["S"], v["sk"]["S"]): v for v in ctx.paid.store.client.scan(TableName=ctx.paid.store.table)["Items"]}
    response = await ctx.paid.post("/dispatch", ctx.body, role="producer")
    assert response.status_code == 403, response.text
    assert {(v["pk"]["S"], v["sk"]["S"]): v for v in ctx.paid.store.client.scan(TableName=ctx.paid.store.table)["Items"]} == protected_before
    assert await snapshot(ctx.paid) == sql_before


async def test_real_recovery_claim_prevents_closed_delivery_retirement(native):
    from harness_jobs.identity import ResolvedPrincipal
    from harness_jobs.leases import fence_expired_lease

    ctx = native
    async with ctx.paid.connect() as connection:
        principal = ResolvedPrincipal(ORG, WORKSPACE, ctx.envelope["message_id"] + "#1", frozenset({"workspace:recover"}))
        assert await fence_expired_lease(connection, operation_id="original-operation", recovery_principal=principal)
        await connection.execute("UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second'")
        ctx.body["expected_fence"] = await connection.fetchval("SELECT fence_token FROM harness_operation_leases")
    before = await snapshot(ctx.paid)
    original = ctx.paid.store._read("TENANT#tenant", "EXEC#" + ctx.envelope["message_id"])
    response = await ctx.paid.post("/dispatch", ctx.body, role="producer")
    assert response.status_code == 403, response.text
    assert ctx.paid.store._read("TENANT#tenant", "EXEC#" + ctx.envelope["message_id"]) == original
    assert continuation._receipt(ctx.paid.store, "tenant", ctx.envelope["message_id"]) is None
    assert await snapshot(ctx.paid) == before
