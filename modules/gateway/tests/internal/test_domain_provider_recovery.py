# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""Real protected dispatch and SQL evidence before original planning recovery."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from src.internal import domain_provider_recovery as owner
from src.shared.models.audit import AuditLog
from tests.internal.test_domain_dispatch_reauthorization import recovery as recovery
from tests.internal.test_paid_domain_operation_postgres import (
    ORG,
    lifecycle_session_window,
    start,
)
from tests.internal.test_paid_domain_operation_postgres import (
    kubernetes as kubernetes,
)
from tests.internal.test_paid_domain_operation_postgres import (
    paid as paid,
)
from tests.internal.test_paid_domain_operation_postgres import (
    pg_server as pg_server,
)
from tests.internal.test_paid_domain_operation_postgres import (
    pg_url as pg_url,
)
from tests.internal.test_paid_domain_operation_postgres import (
    store as store,
)


@pytest.fixture
async def interrupted(recovery, db_session, monkeypatch):
    from harness_jobs.execution import OperationExecutor
    from harness_jobs.execution_plan import admitted_steps, step_key
    from harness_jobs.identity import OperationRequest, encode_payload, payload_digest
    from harness_jobs.leases import _lease
    from harness_jobs.store import _record

    paid, body, cognito = recovery
    monkeypatch.setattr(owner, "domain_connect", paid.connect)
    monkeypatch.setattr(owner, "operation_connect", paid.connect)
    await lifecycle_session_window(paid)
    request = OperationRequest(
        action="provision",
        idempotency_key="approved-key",
        parameters={
            "runtime_config_sha256": "a" * 64,
            "credential_id": "spda1:10000000-0000-0000-0000-000000000001",
            "credential_service": "aws",
            "credential_label": "provider",
            "provider": "aws",
            "provider_account_id": "123456789012",
            "lifecycle_request": json.dumps({"mode": "existing-account-managed", "target_account_id": "123456789012", "region": "us-east-1"}),
            "execution_steps": json.dumps(
                [
                    {
                        "step_id": "prepare-infrastructure",
                        "provider": "superplane-lifecycle",
                        "operation_kind": "prepare-infrastructure",
                        "target": "target",
                    }
                ]
            ),
        },
    )
    async with paid.connect() as connection:
        await connection.execute(
            "UPDATE harness_operations SET state='pending',request_payload=$1,plan_digest=$2", encode_payload(request), payload_digest(request)
        )
        await connection.execute("UPDATE harness_approval_consumption SET plan_digest=$1", payload_digest(request))
        await connection.execute("UPDATE operation_approvals SET request_payload=$1,plan_digest=$2", encode_payload(request), payload_digest(request))
        await connection.execute(
            "ALTER TABLE workspaces ADD COLUMN org_id uuid, ADD COLUMN provisioning_operation_id text,"
            "ADD COLUMN status text, ADD COLUMN cluster_id uuid"
        )
        await connection.execute(
            "UPDATE workspaces SET org_id=$1::text::uuid,provisioning_operation_id='original-operation',status='Provisioning'", ORG
        )
        await connection.execute("CREATE TABLE workspace_lifecycle_artifacts(source_operation_id text)")
        await connection.execute("ALTER TABLE operation_reauthorizations ADD COLUMN scope text NOT NULL DEFAULT 'undispatched'")
    dispatched, credential = await start(paid)
    assert (await paid.post("/lease", {"operation_id": "original-operation"}, credential=credential)).status_code == 200
    async with paid.connect() as connection:
        record = _record(await connection.fetchrow("SELECT * FROM harness_operations"))
        lease = _lease(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
    step = admitted_steps(record)[0]
    await OperationExecutor(lease, connect=paid.connect).record_intent(
        idempotency_key=step_key(record, step), provider=step.provider, operation_kind=step.operation_kind, target=step.target
    )
    expired = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Simulate passage of the original grant's lifetime in isolated Moto/SQL.
    items = paid.store.client.scan(TableName=paid.store.table)["Items"]
    for item in items:
        if item["sk"]["S"].startswith("DOMAIN_OPERATION#"):
            value = json.loads(item["mapping"]["S"])
            value["not_after"] = expired
            item["mapping"]["S"] = json.dumps(value)
            paid.store.client.put_item(TableName=paid.store.table, Item=item)
        elif item["sk"]["S"].startswith(("GRANT#", "AUTHORITY#")):
            item["expires_at"] = {"S": expired}
            paid.store.client.put_item(TableName=paid.store.table, Item=item)
    async with paid.connect() as connection:
        await connection.execute("UPDATE harness_operations SET state='running'")
        await connection.execute("UPDATE operation_approvals SET expires_at=clock_timestamp()-interval '1 hour'")
        await connection.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 hour',runtime_deadline=clock_timestamp()-interval '1 hour'"
        )
        await connection.execute(
            "UPDATE operation_reauthorizations SET reauthorization_id='credential-renewal',scope='uncredentialed-planning',plan_digest=$1",
            record.plan_digest,
        )
    body.update(reauthorization_id="credential-renewal", expected_version=record.version)

    async def audit_session():
        yield db_session

    # get_db is the audit owner, independent of the real operation PostgreSQL pool.
    from src.shared.database import get_db as dependency

    paid.client._transport.app.dependency_overrides[dependency] = audit_session
    return paid, body, credential, lease, db_session


@pytest.mark.parametrize("paid", [True, False], indirect=True)
async def test_recovery_retains_original_and_dispatches_fresh_bound_attempt(interrupted):
    paid, body, old_credential, lease, _ = interrupted
    response = await paid.post("/recover-uncredentialed", body, role="producer")
    assert response.status_code == 200, response.text
    assert (await paid.post("/recover-uncredentialed", body, role="producer")).json() == response.json()
    assert (await paid.post("/lease", {"operation_id": "original-operation"}, credential=old_credential)).status_code == 403
    async with paid.connect() as connection:
        assert await connection.fetchval("SELECT count(*) FROM harness_provider_retries") == 1
        assert await connection.fetchval("SELECT count(*) FROM harness_provider_call_intent") == 1
        assert await connection.fetchval("SELECT fence_token FROM harness_operation_leases") == lease.fence_token + 1
        assert await connection.fetchval("SELECT expires_at<clock_timestamp() FROM operation_approvals")
    dispatched = await paid.post("/dispatch", paid.body, role="producer")
    assert dispatched.status_code == 200, dispatched.text
    assert dispatched.json()["principal"] != lease.holder
    paid.kubernetes[1].update(uid="pod-successor", token_uid="pod-successor")
    _, credential = await start(paid)
    fresh = await paid.post("/lease", {"operation_id": "original-operation"}, credential=credential)
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["fence_token"] == lease.fence_token + 2


@pytest.mark.parametrize("change", ["issued", "artifact", "wrong-scope", "withdrawn", "live-grant", "worker"])
async def test_source_evidence_or_withdrawn_authority_prevents_retry(interrupted, change):
    paid, body, _, lease, db = interrupted
    role = "producer"
    if change == "issued":
        db.add(
            AuditLog(
                org_id="tenant",
                event_type="paid_domain_provider_session_issued",
                actor_id=lease.holder,
                details={"operation_id": "original-operation"},
            )
        )
        await db.commit()
    elif change == "live-grant":
        grant = paid.store._read("TENANT#tenant", "GRANT#" + lease.holder)
        grant["expires_at"] = {"S": (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        paid.store.client.put_item(TableName=paid.store.table, Item=grant)
    elif change == "worker":
        role = "worker"
    else:
        async with paid.connect() as connection:
            await connection.execute(
                {
                    "artifact": "INSERT INTO workspace_lifecycle_artifacts VALUES('original-operation')",
                    "wrong-scope": "UPDATE operation_reauthorizations SET scope='undispatched'",
                    "withdrawn": "UPDATE operation_approvals SET revoked=true",
                }[change]
            )
    response = await paid.post("/recover-uncredentialed", body, role=role)
    assert response.status_code in (403, 409), response.text
    async with paid.connect() as connection:
        assert await connection.fetchval("SELECT count(*) FROM harness_provider_retries") == 0
        assert await connection.fetchval("SELECT stage FROM harness_provider_call_intent") == "intended"


def original_envelope(paid):
    item = next(row for row in paid.store.client.scan(TableName=paid.store.table)["Items"] if row["sk"]["S"].startswith("DOMAIN_OPERATION#"))
    return json.loads(item["mapping"]["S"])["envelope"]


async def test_recovered_expired_redelivery_is_journalled_without_consuming_retry(interrupted):
    from src.internal.domain_operation_runtime import tasks
    from src.internal.domain_operation_store import binding_for

    paid, body, _, lease, _ = interrupted
    envelope = original_envelope(paid)
    assert (await paid.post("/recover-uncredentialed", body, role="producer")).status_code == 200
    before_record = paid.store._read("TENANT#tenant", "EXEC#" + envelope["message_id"])
    before_grant = paid.store._read("TENANT#tenant", "GRANT#" + lease.holder)
    async with paid.connect() as connection:
        before_lease = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
        before_intent = dict(await connection.fetchrow("SELECT * FROM harness_provider_call_intent"))
    paid.sqs.send_message(QueueUrl=paid.queue, MessageBody=json.dumps(envelope))
    paid.kubernetes[1].update(uid="pod-drain", token_uid="pod-drain")
    response = await paid.post("/task/acquire")
    assert response.status_code == 200, response.text
    assert response.json() == {"body": None}
    binding = binding_for("superplane", ORG)
    journal = tasks(paid.runtime, binding).read("pod-drain")
    assert journal["state"] == "acknowledged"
    assert journal["invocation_id"] == envelope["message_id"]
    assert journal["sqs_http_status"] == 200 and journal["receipt_handle_sha256"]
    assert (await paid.post("/task/acquire")).status_code == 403
    assert paid.store._read("TENANT#tenant", "EXEC#" + envelope["message_id"]) == before_record
    assert paid.store._read("TENANT#tenant", "GRANT#" + lease.holder) == before_grant
    async with paid.connect() as connection:
        assert dict(await connection.fetchrow("SELECT * FROM harness_operation_leases")) == before_lease
        assert dict(await connection.fetchrow("SELECT * FROM harness_provider_call_intent")) == before_intent
    paid.kubernetes[1].update(uid="pod-fresh", token_uid="pod-fresh")
    dispatched, credential = await start(paid)
    assert dispatched["principal"] != lease.holder
    assert (await paid.post("/lease", {"operation_id": "original-operation"}, credential=credential)).status_code == 200


@pytest.mark.parametrize("mutation", ["missing-recovery", "foreign-tenant", "foreign-operation", "changed-envelope", "live-grant", "missing-mapping"])
async def test_only_exact_expired_delivery_in_retained_recovery_proof_can_drain(interrupted, mutation):
    from src.internal.domain_operation_store import binding_for

    paid, body, _, lease, _ = interrupted
    envelope = original_envelope(paid)
    if mutation != "missing-recovery":
        assert (await paid.post("/recover-uncredentialed", body, role="producer")).status_code == 200
    if mutation == "foreign-tenant":
        envelope["tenant_id"] = "other"
    elif mutation == "foreign-operation":
        envelope["domain_operation"]["operation_id"] = "other"
    elif mutation == "changed-envelope":
        envelope["persona"] = "other"
    elif mutation == "live-grant":
        grant = paid.store._read("TENANT#tenant", "GRANT#" + lease.holder)
        grant["expires_at"] = {"S": (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        paid.store.client.put_item(TableName=paid.store.table, Item=grant)
    elif mutation == "missing-mapping":
        item = next(row for row in paid.store.client.scan(TableName=paid.store.table)["Items"] if row["sk"]["S"].startswith("DOMAIN_OPERATION#"))
        paid.store.client.delete_item(TableName=paid.store.table, Key={k: item[k] for k in ("pk", "sk")})
    assert await owner.recovered_delivery(binding_for("superplane", ORG), envelope, paid.store) is False
