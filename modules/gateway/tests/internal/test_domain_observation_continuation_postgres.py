"""Real native SQL and HTTP bootstrap across one closed observer delivery."""

import copy
import json
import os
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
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


async def repeated_running_source(paid, *, released_observer=False):  # noqa: F811
    """Create retained history through real recovery and retry transactions.

    Only owner/provider proof transports use the existing harness test proof.
    Claims and retry receipts use their native transitions. The retained-accounting
    fixture callback writes each settlement inside the native settlement transaction.
    """
    from harness_jobs import settled_bootstrap
    from harness_jobs.execution import OperationExecutor
    from harness_jobs.execution_plan import admitted_steps, step_key
    from harness_jobs.identity import OperationRequest, OperationState, ResolvedPrincipal, encode_payload, payload_digest
    from harness_jobs.leases import acquire, fence_expired_lease
    from harness_jobs.provider_retry import active_call_rows, recover_uncredentialed
    from harness_jobs.recovery import sweep_scoped_expired_leases
    from harness_jobs.store import OperationStore, _record

    # Import the canonical fixture under its repository namespace, avoiding the
    # Gateway's own `tests` package and a duplicate hand-built lineage contract.
    repository = str(Path(__file__).resolve().parents[4])
    if repository not in sys.path:
        sys.path.insert(0, repository)
    from modules.harness.jobs.tests.test_bootstrap_retry_postgres import complete_acquisition_boundary
    from modules.harness.jobs.tests.test_settled_bootstrap_repeat_postgres import component_proof

    request = OperationRequest(
        action="provision",
        idempotency_key="approved-key",
        parameters={
            "execution_steps": json.dumps(
                [
                    {
                        "step_id": "bootstrap-workspace",
                        "provider": "superplane-lifecycle",
                        "operation_kind": "bootstrap-workspace",
                        "target": "a" * 64,
                    }
                ]
            )
        },
    )
    async with paid.connect() as connection:
        await connection.execute("UPDATE harness_operations SET request_payload=$1,plan_digest=$2", encode_payload(request), payload_digest(request))
        await connection.execute("UPDATE harness_approval_consumption SET plan_digest=$1,max_runtime_seconds=10800", payload_digest(request))
        await connection.execute(
            "UPDATE operation_approvals SET request_payload=$1,plan_digest=$2,max_runtime_seconds=10800",
            encode_payload(request),
            payload_digest(request),
        )
        await connection.execute("UPDATE operation_budget_reservations SET max_runtime_seconds=10800")
        record = _record(await connection.fetchrow("SELECT * FROM harness_operations"))
        lease = await acquire(connection, operation_id=record.operation_id, holder="source-worker-1", attempt_id="source-worker-1")
        if released_observer:
            record = await OperationStore().transition(
                connection,
                record.operation_id,
                expected_version=record.version,
                state=OperationState.RUNNING,
            )
        else:
            await connection.execute("UPDATE harness_operations SET state='running'")
    (step,) = admitted_steps(record)
    key = step_key(record, step)
    prior = None
    deadline = datetime.now(UTC) + timedelta(hours=3)

    async def authorize(*_):
        return deadline

    for index in range(1 if released_observer else 2):
        await OperationExecutor(lease, connect=paid.connect).record_intent(
            idempotency_key=key,
            provider=step.provider,
            operation_kind=step.operation_kind,
            target=step.target,
        )
        async with paid.connect() as connection:
            await connection.execute(
                "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second',"
                "runtime_deadline=clock_timestamp()-interval '1 second'"
            )
            if index == 0:
                # A genuine earlier timed-out recovery claim makes the final
                # execution fence 8 without consuming an execution attempt.
                for prior_claim in range(2 if released_observer else 1):
                    assert await fence_expired_lease(
                        connection,
                        operation_id=record.operation_id,
                        recovery_principal=ResolvedPrincipal(
                            ORG, WORKSPACE, "earlier-observer-" + str(prior_claim), frozenset({"workspace:recover"})
                        ),
                    )
                    await connection.execute(
                        "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second',"
                        "runtime_deadline=clock_timestamp()-interval '1 second'"
                    )

            async def retained(connection, claim, result):
                await connection.execute(
                    "INSERT INTO harness_recovery_settlements(receipt_id,operation_id,org_id,workspace_id,job_id,attempt_id,"
                    "claim_holder,claim_attempt_id,claim_fence_token,payload_digest,accounting) "
                    "VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb)",
                    "retained-settlement-" + str(index),
                    record.operation_id,
                    ORG,
                    WORKSPACE,
                    record.job_id,
                    record.attempt_id,
                    claim.holder,
                    claim.attempt_id,
                    claim.fence_token,
                    str(index + 1) * 64,
                    json.dumps({"action": "unknown", "budget": "retain", "release_permitted": False}),
                )

            result = await sweep_scoped_expired_leases(
                connection,
                principal=ResolvedPrincipal(ORG, WORKSPACE, "settling-observer-" + str(index), frozenset({"workspace:recover"})),
                max_reconcile_attempts=1,
                on_settled=retained,
            )
            assert result.results[0].action == "unknown"
            await connection.execute(
                "UPDATE harness_recovery_settlements SET delivered_at=clock_timestamp() WHERE receipt_id=$1", "retained-settlement-" + str(index)
            )
            operation = dict(await connection.fetchrow("SELECT * FROM harness_operations"))

            async def prove(operation, closed, call):
                closure = await settled_bootstrap.read(connection, operation, closed, call)
                if released_observer:
                    proof = await complete_acquisition_boundary(operation, closed, call)
                    for target in (proof, proof["owner_evidence"]):
                        target.pop("attempt_extension")
                        target["settled_bootstrap"] = closure
                    proof["runtime_amendment"] = {
                        "version": 1,
                        "kind": "bootstrap-runtime-reauthorization-v1",
                        "original_max_runtime_seconds": 10800,
                        "max_runtime_seconds": 10800,
                    }
                else:
                    proof = await component_proof(operation, closed, call, closure, prior=prior)
                proof["runtime_authority_expires_at"] = deadline.isoformat()
                return proof

            prior = await recover_uncredentialed(
                connection,
                principal=ResolvedPrincipal(ORG, WORKSPACE, "human", frozenset({"workspace:provision"})),
                operation_id=record.operation_id,
                expected_version=operation["version"],
                reauthorization_id="retained-decision-" + str(index),
                authorize=authorize,
                prove_not_started=prove,
                recovery_scope="unstarted-bootstrap",
                settled_bootstrap=True,
            )
            lease = await acquire(
                connection,
                operation_id=record.operation_id,
                holder="source-worker-" + str(index + 2),
                attempt_id="source-worker-" + str(index + 2),
            )
            key = prior["replacement_key"]
    if released_observer:
        async with paid.connect() as connection:
            # Attempt 2 died before its replacement intent. Native observation
            # sees no active call after authenticating the retained retry receipt,
            # journals recovery.retry, and releases its own claim without closing
            # the operation. This is not an operator clearing a held lease.
            await connection.execute(
                "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second',"
                "runtime_deadline=clock_timestamp()-interval '1 second'"
            )
            settlement_hook = AsyncMock(side_effect=AssertionError("retry must not create a settlement"))
            retry_result = await sweep_scoped_expired_leases(
                connection,
                principal=ResolvedPrincipal(ORG, WORKSPACE, "released-observer", frozenset({"workspace:recover"})),
                max_reconcile_attempts=1,
                on_settled=settlement_hook,
            )
            assert retry_result.results[0].action == "retried"
            settlement_hook.assert_not_awaited()
            assert await connection.fetchval("SELECT holder IS NULL AND closed_at IS NULL FROM harness_operation_leases")
            assert (
                await connection.fetchval("SELECT count(*) FROM harness_execution_audit WHERE event='recovery.retry' AND fence_token=7 AND allowed")
                == 1
            )
            lease = await acquire(connection, operation_id=record.operation_id, holder="source-worker-3", attempt_id="source-worker-3")
    await OperationExecutor(lease, connect=paid.connect).record_intent(
        idempotency_key=key,
        provider=step.provider,
        operation_kind=step.operation_kind,
        target=step.target,
    )
    async with paid.connect() as connection:
        await connection.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second',"
            "runtime_deadline=clock_timestamp()-interval '1 second'"
        )
        operation = dict(await connection.fetchrow("SELECT * FROM harness_operations"))
        current_lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
        calls = await active_call_rows(connection, record.operation_id, await connection.fetch("SELECT * FROM harness_provider_call_intent"))
        assert len(calls) == 1 and calls[0]["stage"] == "intended"
        assert await connection.fetchval("SELECT count(*) FROM harness_provider_retries") == (1 if released_observer else 2)
        assert await connection.fetchval("SELECT count(*) FROM harness_recovery_settlements") == (1 if released_observer else 2)
        assert await connection.fetchval("SELECT count(*) FROM harness_recovery_claim_bindings") == (4 if released_observer else 3)
        assert (operation["version"], current_lease["fence_token"], current_lease["attempts"]) == (4 if released_observer else 5, 8, 3)
        assert current_lease["max_attempts"] == 5
    return operation, current_lease


async def first_reader_component_proof(operation, lease, call, closure):
    """Model the new component roster while retaining the old acquisition as-is."""
    from harness_jobs import settled_bootstrap, settled_bootstrap_repeat
    from modules.harness.jobs.tests.test_settled_bootstrap_repeat_postgres import component_proof

    proof = await component_proof(operation, lease, call, closure)
    current = proof["revoked_bootstrap"]["journals"][0]
    prior = closure["predecessor"]
    previous = json.loads(prior["proof"])["revoked_bootstrap"]["journals"]
    current["generation"] = settled_bootstrap.digest(call["fence_token"])
    current["claim"] = settled_bootstrap.digest(call["attempt_id"])
    grants, progress = current["retained_plan"]["grants"], current["retained_progress"]
    for scope in ("cluster", "namespace"):
        for resource in ("role", "binding"):
            key = "reader-issuer-" + scope + "-" + resource
            grants.append({"key": key, "cluster_arn": current["cluster_arn"]})
            progress[key] = {"phase": "revoked", "identity": {"uid": key}}
    for grant in grants:
        grant["generation"] = current["generation"]
    progress["workspace-namespace"] = {
        "phase": "adopted",
        "identity": copy.deepcopy(previous[0]["retained_namespace"]["progress"]["identity"]),
    }
    current["plan_sha256"] = settled_bootstrap.digest(current["retained_plan"])
    current["revoked_progress_sha256"] = settled_bootstrap.digest(progress)
    revoked = {
        "journals": [*copy.deepcopy(previous), current],
        "current_generation": current["generation"],
        "predecessor": {
            "reauthorization_id": prior["reauthorization_id"],
            "source_fence": prior["source_fence"],
            "proof_sha256": settled_bootstrap.digest(json.loads(prior["proof"])),
        },
    }
    for target in (proof, proof["owner_evidence"]):
        target.update(evidence_kind=settled_bootstrap_repeat.COMPONENTS_KIND, revoked_bootstrap=copy.deepcopy(revoked))
    assert settled_bootstrap_repeat.recoverable(proof)
    return proof


@pytest.fixture
async def unbound_native(paid, monkeypatch, request):  # noqa: F811
    released_observer = getattr(request, "param", False)
    await repeated_running_source(paid, released_observer=released_observer)
    configured = json.loads(os.environ["ADP_DOMAIN_OPERATION_BINDINGS"])
    configured[0]["current_identity_enforced"] = True
    monkeypatch.setenv("ADP_DOMAIN_OPERATION_BINDINGS", json.dumps(configured))
    humans = AsyncMock()
    monkeypatch.setattr(domain_current_identity, "revalidate_original_humans", humans)
    binding = binding_for("superplane", ORG)
    async with paid.connect() as connection:
        operation = await paid_operation(binding, "original-operation", connection=connection)
        lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
    identity = {key: operation[key] for key in ("operation_id", "job_id", "attempt_id", "org_id", "workspace_id")}
    identity.update(domain="superplane", domain_org_id=ORG, adp_org_id="tenant", mode="recovery")
    issued_at = datetime.now(UTC) - timedelta(hours=2)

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
    body = {
        **paid.body,
        "mode": "recovery",
        "expected_version": operation["version"],
        "expected_fence": lease["fence_token"],
        "observation_continuation": {"kind": "expired-unbound", "predecessor_invocation_id": envelope["message_id"], "expected_credential_epoch": 1},
    }
    delivery = TaskDelivery(store=paid.store, sqs=paid.sqs, queue_url=paid.queue)
    logs = Mock(side_effect=AssertionError("an unbound execution has no workload exit to observe"))
    monkeypatch.setattr(continuation, "aws_client", logs)
    return SimpleNamespace(**locals())


@pytest.mark.parametrize("unbound_native", [False, True], indirect=True, ids=["two-settlements", "released-observer-after-settlement"])
async def test_expired_unbound_repeated_history_bootstraps_only_monitor_successor(unbound_native):
    ctx = unbound_native
    predecessor = ctx.envelope["message_id"]
    sql_before = await snapshot(ctx.paid)
    original = ctx.paid.store._read("TENANT#tenant", "EXEC#" + predecessor)
    old_grant = ctx.paid.store._read("TENANT#tenant", "GRANT#" + predecessor + "#1")
    mapping_key = "DOMAIN_OPERATION#" + old_grant["authority_reference_id"]["S"].removeprefix("paid-domain:")
    old_mapping = ctx.paid.store._read("TENANT#tenant", mapping_key)
    old_authority = ctx.paid.store._read("TENANT#tenant", "AUTHORITY#" + old_grant["authority_reference_id"]["S"])
    assert original["status"] == {"S": "pending"} and "workload_binding" not in original
    response = await ctx.paid.post("/dispatch", ctx.body, role="producer")
    assert response.status_code == 200, response.text
    result = response.json()
    receipt = continuation._receipt(ctx.paid.store, "tenant", predecessor)
    assert receipt["predecessor_kind"] == "expired-unbound"
    assert ctx.paid.store._read("TENANT#tenant", "EXEC#" + predecessor) == original
    assert ctx.paid.store._read("TENANT#tenant", mapping_key) == old_mapping
    assert ctx.paid.store._read("TENANT#tenant", "AUTHORITY#" + old_grant["authority_reference_id"]["S"]) == old_authority
    assert ctx.paid.store._read("TENANT#tenant", "GRANT#" + predecessor + "#1") == {
        **old_grant,
        "revoked": {"BOOL": True},
        "revocation_epoch": {"N": "2"},
    }
    assert await snapshot(ctx.paid) == sql_before
    duplicate = await ctx.paid.post("/dispatch", ctx.body, role="producer")
    assert duplicate.status_code == 200 and duplicate.json() == result
    assert continuation._receipt(ctx.paid.store, "tenant", predecessor) == receipt
    ctx.logs.assert_not_called()
    assert datetime.fromisoformat(receipt["not_after"]) - datetime.fromisoformat(receipt["issued_at"]) == timedelta(hours=1)

    ctx.paid.kubernetes[1].update(uid=NEW_UID, token_uid=NEW_UID)
    acquired = await ctx.paid.post("/task/acquire")
    assert acquired.status_code == 200, acquired.text
    envelope = json.loads(acquired.json()["body"])
    assert envelope["message_id"] == result["invocation_id"]
    assignment = ctx.delivery.read(NEW_UID)
    assert len(assignment["discarded_acknowledgements"]) == 1
    discarded = ctx.paid.store._read("PODTASK#" + NEW_UID, "DISCARDED#" + assignment["discarded_acknowledgements"][0])
    assert discarded["invocation_id"] == {"S": predecessor}
    assert discarded["sqs_http_status"] == {"N": "200"}
    boot = await ctx.paid.post("/bootstrap", {"invocation_id": envelope["message_id"], "envelope_digest": envelope_digest(envelope)})
    assert boot.status_code == 200, boot.text
    credential = boot.json()["credential"]
    scope = await ctx.paid.post("/recovery/scope", credential=credential)
    assert scope.status_code == 200, scope.text
    assert scope.json()["permissions"] == ["workspace:recover"]
    assert scope.json()["workspace_id"] == WORKSPACE and scope.json()["observation_only"] is True
    grant = ctx.paid.store._read("TENANT#tenant", "GRANT#" + result["principal"])
    assert grant["allowed_actions"] == {"SS": ["monitor"]}
    assert grant["target_relationships"] == {"SS": ["self"]}
    assert "delegable_actions" not in grant
    assert (await ctx.paid.post("/lease", {"operation_id": "original-operation"}, credential=credential)).status_code == 403
    chained = {**ctx.body, "observation_continuation": {**ctx.body["observation_continuation"], "predecessor_invocation_id": result["invocation_id"]}}
    assert (await ctx.paid.post("/dispatch", chained, role="producer")).status_code == 403
    assert ctx.paid.store._read("TENANT#tenant", "EXEC#" + predecessor) == original
    assert await snapshot(ctx.paid) == sql_before

    if ctx.released_observer:
        # Exercise the consumer of the fresh authority, not just its issuance.
        # The current source carries an earlier paid attempt which safely ended
        # without a call. Closing it must preserve and authenticate that lineage.
        from harness_jobs import settled_bootstrap, settled_bootstrap_repeat
        from harness_jobs.identity import OperationRefused, ResolvedPrincipal
        from harness_jobs.leases import acquire
        from harness_jobs.provider_retry import active_call_rows, recover_uncredentialed
        from harness_jobs.recovery import sweep_scoped_expired_leases

        async with ctx.paid.connect() as connection:
            paid_before = dict(await connection.fetchrow("SELECT * FROM harness_approval_consumption"))
            retained_before = [dict(row) for row in await connection.fetch("SELECT * FROM harness_recovery_settlements ORDER BY claim_fence_token")]

            async def retained(connection, claim, result):
                await connection.execute(
                    "INSERT INTO harness_recovery_settlements(receipt_id,operation_id,org_id,workspace_id,job_id,attempt_id,"
                    "claim_holder,claim_attempt_id,claim_fence_token,payload_digest,accounting) "
                    "VALUES('fresh-observer-settlement',$1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb)",
                    "original-operation",
                    ORG,
                    WORKSPACE,
                    ctx.operation["job_id"],
                    ctx.operation["attempt_id"],
                    claim.holder,
                    claim.attempt_id,
                    claim.fence_token,
                    "e" * 64,
                    json.dumps({"action": "unknown", "budget": "retain", "release_permitted": False}),
                )

            recovered = await sweep_scoped_expired_leases(
                connection,
                principal=ResolvedPrincipal(ORG, WORKSPACE, scope.json()["subject"], frozenset(scope.json()["permissions"])),
                max_reconcile_attempts=1,
                on_settled=retained,
            )
            assert recovered.results[0].action == "unknown"
            await connection.execute(
                "UPDATE harness_recovery_settlements SET delivered_at=clock_timestamp() WHERE receipt_id='fresh-observer-settlement'"
            )
            operation = dict(await connection.fetchrow("SELECT * FROM harness_operations"))
            lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
            calls = await active_call_rows(connection, "original-operation", await connection.fetch("SELECT * FROM harness_provider_call_intent"))
            assert operation["state"] == "unknown" and operation["version"] == 5
            assert lease["holder"] is None and lease["closed_at"] is not None
            assert (lease["fence_token"], lease["attempts"], lease["max_attempts"]) == (9, 3, 5)
            assert dict(await connection.fetchrow("SELECT * FROM harness_approval_consumption")) == paid_before
            assert [
                dict(row)
                for row in await connection.fetch(
                    "SELECT * FROM harness_recovery_settlements WHERE receipt_id<>'fresh-observer-settlement' ORDER BY claim_fence_token"
                )
            ] == retained_before
            closure = await settled_bootstrap.read(connection, operation, lease, calls[0])
            assert closure["kind"] == settled_bootstrap_repeat.KIND
            assert settled_bootstrap_repeat.validate(closure) == closure
            assert "unstarted_retries" not in json.loads(closure["predecessor"]["proof"])["settled_bootstrap"]
            (unstarted,) = closure["unstarted_retries"]
            assert [(row["fence_token"], row["event"]) for row in unstarted["audits"]] == [
                (6, "lease.acquire"),
                (7, "recovery.claim"),
                (7, "recovery.retry"),
            ]
            assert [row["fence_token"] for row in unstarted["claims"]] == [7]
            assert unstarted["provider_calls"] == unstarted["settlements"] == []
            for fault in ("omitted", "provider_calls", "settlements", "claim", "scope"):
                changed = copy.deepcopy(closure)
                if fault == "omitted":
                    changed.pop("unstarted_retries")
                elif fault in {"provider_calls", "settlements"}:
                    changed["unstarted_retries"][0][fault].append({"unexpected": "effect"})
                elif fault == "claim":
                    changed["unstarted_retries"][0]["claims"][0]["fence_token"] = 6
                else:
                    changed["unstarted_retries"][0]["audits"][0]["workspace_id"] = "another-workspace"
                with pytest.raises(OperationRefused):
                    settled_bootstrap_repeat.validate(changed)

            # Consume one fresh owner proof/decision through the maintained
            # recovery transition, then acquire exactly the next paid attempt.
            # Owner observations are fixture transports; the SQL decision,
            # proof validation, receipt, fencing and budget guards remain real.
            deadline = datetime.now(UTC) + timedelta(hours=3)
            original_receipt = dict(await connection.fetchrow("SELECT * FROM harness_provider_retries"))

            async def authorize(*_):
                return deadline

            async def fresh_proof(operation, lease, call):
                proof = await first_reader_component_proof(operation, lease, call, closure)
                proof["runtime_authority_expires_at"] = deadline.isoformat()
                return proof

            decision = await recover_uncredentialed(
                connection,
                principal=ResolvedPrincipal(ORG, WORKSPACE, "human", frozenset({"workspace:provision"})),
                operation_id="original-operation",
                expected_version=operation["version"],
                reauthorization_id="fresh-reader-decision",
                authorize=authorize,
                prove_not_started=fresh_proof,
                recovery_scope="unstarted-bootstrap",
                settled_bootstrap=True,
            )
            assert decision["source_fence"] == 8 and decision["restored_version"] == 6
            next_lease = await acquire(
                connection,
                operation_id="original-operation",
                holder="source-worker-4",
                attempt_id="source-worker-4",
            )
            assert (next_lease.fence_token, next_lease.attempts, next_lease.max_attempts) == (11, 4, 5)
            assert dict(await connection.fetchrow("SELECT * FROM harness_approval_consumption")) == paid_before
            assert (
                dict(
                    await connection.fetchrow(
                        "SELECT * FROM harness_provider_retries WHERE reauthorization_id=$1",
                        original_receipt["reauthorization_id"],
                    )
                )
                == original_receipt
            )
            assert await connection.fetchval("SELECT count(*) FROM harness_provider_retries") == 2


@pytest.mark.parametrize("unbound_native", [False, True], indirect=True, ids=["two-settlements", "released-observer-after-settlement"])
@pytest.mark.parametrize("fault", ["current-claim", "predecessor-audit", "unlinked-settlement", "wrong-current-intent", "wrong-version", "human"])
async def test_unbound_current_or_unretained_native_evidence_refuses_issuance(unbound_native, fault):
    from harness_jobs.execution import audit
    from harness_jobs.identity import ResolvedPrincipal
    from harness_jobs.leases import fence_expired_lease

    ctx = unbound_native
    async with ctx.paid.connect() as connection:
        if fault == "current-claim":
            assert await fence_expired_lease(
                connection,
                operation_id="original-operation",
                recovery_principal=ResolvedPrincipal(ORG, WORKSPACE, ctx.envelope["message_id"] + "#1", frozenset({"workspace:recover"})),
            )
            await connection.execute("UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second'")
            ctx.body["expected_fence"] = await connection.fetchval("SELECT fence_token FROM harness_operation_leases")
        elif fault == "predecessor-audit":
            await audit(
                connection,
                operation_id="original-operation",
                org_id=ORG,
                workspace_id=WORKSPACE,
                attempt_id="source-worker-3",
                fence_token=8,
                event="recovery-observed",
                actor=ctx.envelope["message_id"] + "#1",
                allowed=True,
            )
        elif fault == "unlinked-settlement":
            await connection.execute(
                "INSERT INTO harness_recovery_settlements(receipt_id,operation_id,org_id,workspace_id,job_id,attempt_id,"
                "claim_holder,claim_attempt_id,claim_fence_token,payload_digest,accounting) "
                "SELECT 'unlinked-retained-settlement',operation_id,org_id,workspace_id,job_id,attempt_id,"
                "'unlinked-observer','unlinked-observer',7,payload_digest,accounting FROM harness_recovery_settlements LIMIT 1"
            )
        elif fault == "wrong-current-intent":
            await connection.execute("UPDATE harness_operation_leases SET holder='another-source'")
        elif fault == "wrong-version":
            ctx.body["expected_version"] += 1
        else:
            ctx.humans.side_effect = BootstrapRefusedError("original human revoked")
    before = await snapshot(ctx.paid)
    protected = ctx.paid.store.client.scan(TableName=ctx.paid.store.table)["Items"]
    response = await ctx.paid.post("/dispatch", ctx.body, role="producer")
    assert response.status_code == (409 if fault == "wrong-version" else 403), response.text
    assert ctx.paid.store.client.scan(TableName=ctx.paid.store.table)["Items"] == protected
    assert await snapshot(ctx.paid) == before


@pytest.mark.parametrize("unbound_native", [True], indirect=True)
@pytest.mark.parametrize("fault", ["missing", "actor", "event", "allowed"])
async def test_unbound_release_requires_exact_native_retry_audit(unbound_native, monkeypatch, fault):
    ctx = unbound_native
    altered = []

    class ProjectedConnection:
        """Corrupt a read result without rewriting any protected SQL history."""

        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        async def fetch(self, query, *args):
            rows = await self.connection.fetch(query, *args)
            if "harness_execution_audit" not in query:
                return rows
            projected = []
            for row in rows:
                if row.get("fence_token") != 7 or row.get("event") != "recovery.retry":
                    projected.append(row)
                    continue
                altered.append(dict(row))
                if fault == "missing":
                    continue
                changed = dict(row)
                changed[fault] = {"actor": "foreign-observer", "event": "recovery.settled", "allowed": False}[fault]
                projected.append(changed)
            return projected

    @asynccontextmanager
    async def projected_connect(binding):
        async with ctx.paid.connect() as connection:
            yield ProjectedConnection(connection)

    monkeypatch.setattr(dispatch_module, "operation_connect", projected_connect)
    before = await snapshot(ctx.paid)
    protected = ctx.paid.store.client.scan(TableName=ctx.paid.store.table)["Items"]
    response = await ctx.paid.post("/dispatch", ctx.body, role="producer")
    assert altered, "the actual retry audit reader was not exercised"
    assert response.status_code == 403, response.text
    assert ctx.paid.store.client.scan(TableName=ctx.paid.store.table)["Items"] == protected
    assert await snapshot(ctx.paid) == before
