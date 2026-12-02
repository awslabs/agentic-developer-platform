"""Real conditional DynamoDB and SQS reconciliation of one failed observer."""

import copy
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import boto3
import pytest
from botocore.exceptions import ClientError
from pydantic import ValidationError

from src.agentauth import bootstrap as bootstrap_module
from src.agentauth.archived_worker_exit import ExitRecoveryRefusedError
from src.agentauth.bootstrap import BootstrapRefusedError, _iso, envelope_digest
from src.agentauth.grants import AgentAction
from src.agentauth.task_delivery import TaskDelivery
from src.agentauth.workload import VerifiedPod
from src.internal import domain_current_identity, domain_operation_runtime
from src.internal import domain_observation_continuation as continuation
from src.internal import domain_operation_dispatch as dispatch_module
from src.internal.domain_operation_dispatch import provision
from src.internal.domain_operation_routes import DispatchRequest
from src.internal.domain_operation_store import DomainBinding
from tests.agentauth.test_bootstrap_routes import store  # noqa: F401

UID = "d0390e08-7cc4-42c2-a6ac-9d0b53a31c68"
AUDIT = "24b873d7-d9c2-4ff8-8abf-b7810ff346db"
OLD_IMAGE = "sha256:" + "a" * 64
NEW_IMAGE = "sha256:" + "b" * 64


@pytest.fixture
def closed(store, monkeypatch, request):  # noqa: F811
    sqs = boto3.client("sqs", region_name="us-east-1")
    queue = sqs.create_queue(QueueName="observation")["QueueUrl"]
    binding = DomainBinding(
        "superplane",
        "org",
        "tenant",
        "producer",
        "worker",
        "db",
        "operations",
        queue,
        "superplane",
        "superplane-paid-worker",
        "paid-worker",
        (NEW_IMAGE,),
        "org/repo",
        "https://domain.invalid",
        "observation-secret",
        current_identity_enforced=True,
    )
    operation = {
        "operation_id": "operation",
        "org_id": "org",
        "workspace_id": "workspace",
        "job_id": "job",
        "attempt_id": "admission",
        "action": "provision",
        "max_runtime_seconds": 3600,
        "approved_by": "human",
        "requester": "human",
        "approval_id": "original-approval",
        "plan_digest": "f" * 64,
        "state": "running",
        "version": 2,
        "cleanup_required": False,
        "cancel_requested_at": None,
        "budget_state": "confirmed",
        "reservation_state": "confirmed",
    }
    identity = {k: operation[k] for k in ("operation_id", "job_id", "attempt_id", "org_id", "workspace_id")}
    identity.update(domain="superplane", domain_org_id="org", adp_org_id="tenant", mode="recovery")
    unbound = getattr(request, "param", None) == "expired-unbound"
    issued_at = datetime.now(UTC) - (timedelta(hours=2) if unbound else timedelta())

    class OriginalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return issued_at

    with monkeypatch.context() as past:
        past.setattr(dispatch_module, "datetime", OriginalClock)
        past.setattr(bootstrap_module, "datetime", OriginalClock)
        mapping = provision(store, binding, identity, operation, 1, allow_retry=True, retry=5, allow_observer=True)
    envelope = mapping["envelope"]
    sqs.send_message(QueueUrl=queue, MessageBody=json.dumps(envelope))
    delivery = TaskDelivery(store=store, sqs=sqs, queue_url=queue)
    pod = VerifiedPod(UID, "original-observer", binding.worker_namespace, binding.worker_service_account, "10.0.0.1", image_digest=OLD_IMAGE)
    if not unbound:
        assert json.loads(delivery.acquire(UID, wait_seconds=0)) == envelope
        store.bind(invocation_id=envelope["message_id"], digest=envelope_digest(envelope), pod=pod, now=datetime.now(UTC))
    body = DispatchRequest(
        domain="superplane",
        org_id="org",
        operation_id="operation",
        workspace_id="workspace",
        job_id="job",
        attempt_id="admission",
        mode="recovery",
        expected_version=2,
        expected_fence=1,
        observation_continuation={
            "kind": "expired-unbound",
            "predecessor_invocation_id": envelope["message_id"],
            "expected_credential_epoch": 1,
        }
        if unbound
        else {
            "predecessor_invocation_id": envelope["message_id"],
            "expected_workload_uid": UID,
            "expected_credential_epoch": 1,
            "audit_id": AUDIT,
            "audit_at": datetime.now(UTC).isoformat(),
        },
    )
    now = datetime.now(UTC)
    selector = {k: identity[k] for k in ("operation_id", "job_id", "attempt_id", "org_id", "workspace_id")}
    # Shape of the captured EKS delete event: terminal paid-worker, exact UID,
    # read-only state and native observation entrypoint. No provider data copied.
    audit = {
        "kind": "Event",
        "apiVersion": "audit.k8s.io/v1",
        "level": "RequestResponse",
        "stage": "ResponseComplete",
        "verb": "delete",
        "responseStatus": {"code": 200},
        "auditID": AUDIT,
        "stageTimestamp": now.isoformat(),
        "requestURI": "/api/v1/namespaces/superplane/pods/original-observer",
        "objectRef": {"resource": "pods", "namespace": "superplane", "name": "original-observer"},
        "responseObject": {
            "kind": "Pod",
            "apiVersion": "v1",
            "metadata": {"name": "original-observer", "uid": UID, "namespace": "superplane"},
            "spec": {
                "serviceAccountName": "superplane-paid-worker",
                "restartPolicy": "Never",
                "containers": [
                    {
                        "name": "paid-worker",
                        "image": "registry/worker@" + OLD_IMAGE,
                        "env": [{"name": "SUPERPLANE_OBSERVATION_ONLY", "value": json.dumps(selector)}],
                        "volumeMounts": [{"name": "state", "readOnly": True}],
                    }
                ],
            },
            "status": {
                "phase": "Failed",
                "containerStatuses": [
                    {
                        "name": "paid-worker",
                        "imageID": "registry/worker@" + OLD_IMAGE,
                        "state": {"terminated": {"exitCode": 1, "startedAt": envelope["arrived_at"], "finishedAt": now.isoformat()}},
                    }
                ],
            },
        },
    }
    logs = Mock()
    logs.filter_log_events.side_effect = lambda **kwargs: {"events": [{"eventId": "protected-delete-event", "message": json.dumps(audit)}]}
    monkeypatch.setenv("AGENT_WORKER_AUDIT_LOG_GROUP", "/aws/eks/adp-dev-eks-cluster/cluster")
    monkeypatch.setattr(continuation, "aws_client", lambda service: logs)
    humans = AsyncMock()
    monkeypatch.setattr(domain_current_identity, "revalidate_original_humans", humans)
    workload = SimpleNamespace(is_absent=Mock(return_value=True))
    monkeypatch.setattr(domain_operation_runtime, "runtime_for", lambda binding: SimpleNamespace(workloads=workload))
    connection = SimpleNamespace(fetchval=AsyncMock(return_value=False))
    # These store tests isolate atomic DynamoDB behavior. The companion native
    # PostgreSQL tests exercise the complete historical settlement contract.
    if unbound:
        native_guard = AsyncMock()
        monkeypatch.setattr(continuation, "require_unclaimed", native_guard)
        monkeypatch.setattr(continuation, "unbound_source", native_guard)
    lease = {"fence_token": 1}
    authorize = Mock()
    original = store._read("TENANT#tenant", "EXEC#" + envelope["message_id"])
    original_grant = store._read("TENANT#tenant", "GRANT#" + envelope["message_id"] + "#1")
    return SimpleNamespace(**locals())


async def run(c):
    return await continuation.continue_observation(c.binding, c.body, c.store, c.connection, c.operation, c.lease, c.identity, authorize=c.authorize)


async def test_atomic_successor_preserves_source_history_and_drains_old_envelope(closed):
    c = closed
    before = copy.deepcopy((c.operation, c.lease))
    result = await run(c)
    assert (c.operation, c.lease) == before
    predecessor = c.envelope["message_id"]
    assert c.store._read("TENANT#tenant", "EXEC#" + predecessor) == {
        **c.original,
        "status": {"S": "completed"},
        "terminal_outcome": {"S": "failed"},
        "domain_observation_continuation": {"S": result["receipt_id"]},
    }
    assert c.store._read("TENANT#tenant", "GRANT#" + predecessor + "#1") == {
        **c.original_grant,
        "revoked": {"BOOL": True},
        "revocation_epoch": {"N": "2"},
    }
    with pytest.raises(BootstrapRefusedError):
        c.store.live_grant(invocation_id=predecessor, tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    assignment = c.delivery.read(UID)
    assert assignment["state"] == "assigned"
    assert c.store._read("POD#" + UID, "BINDING")["invocation_id"] == {"S": predecessor}
    c.sqs.change_message_visibility(QueueUrl=c.queue, ReceiptHandle=assignment["receipt"], VisibilityTimeout=0)
    c.sqs.send_message(QueueUrl=c.queue, MessageBody=json.dumps(result["envelope"]))
    # A fresh native worker discards only the completed predecessor, persists its
    # actual SQS ack, then resumes once to acquire the pending successor.
    assert c.delivery.acquire("new-pod", wait_seconds=0) is None
    ack = c.delivery.read("new-pod")
    assert ack["state"] == "acknowledged" and ack["invocation_id"] == predecessor and ack["sqs_http_status"] == 200
    assert c.delivery.resume_after_obsolete("new-pod", ack)
    successor_envelope = json.loads(c.delivery.acquire("new-pod", wait_seconds=0))
    assert successor_envelope == result["envelope"]
    new = successor_envelope["message_id"]
    c.delivery.require_assignment("new-pod", new, envelope_digest(successor_envelope))
    bound = c.store.bind(
        invocation_id=new,
        digest=envelope_digest(successor_envelope),
        pod=VerifiedPod("new-pod", "new-observer", "superplane", "superplane-paid-worker", "10.0.0.2", image_digest=NEW_IMAGE),
        now=datetime.now(UTC),
    )
    assert bound.workload_binding == "new-pod"
    grant = c.store.live_grant(invocation_id=new, tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    assert grant.expires_at == datetime.fromisoformat(result["issued_at"]) + timedelta(seconds=3600)
    assert result["predecessor_not_after"] == datetime.fromisoformat(c.mapping["not_after"]).isoformat()
    assert grant.authority.reference_id == "paid-domain-observation:" + result["receipt_id"]
    assert domain_operation_runtime.metadata(c.store, bound) == c.identity
    # A replacement pod still cannot steal either bound invocation.
    with pytest.raises(BootstrapRefusedError):
        c.store.bind(invocation_id=new, digest=envelope_digest(successor_envelope), pod=c.pod, now=datetime.now(UTC))


async def test_lost_response_reuses_one_receipt_without_second_archive_or_authority(closed):
    result = await run(closed)
    calls = closed.logs.filter_log_events.call_count
    assert await run(closed) == result
    assert closed.logs.filter_log_events.call_count == calls
    closed.body.observation_continuation.audit_id = "11111111-1111-4111-8111-111111111111"
    with pytest.raises(BootstrapRefusedError):
        await run(closed)


async def test_expired_predecessor_gets_fresh_bounded_authority_without_old_renewal(closed):
    c = closed
    expiry = _iso(datetime.now(UTC) - timedelta(seconds=1))
    reference = c.original_grant["authority_reference_id"]["S"]
    for key in ("GRANT#" + c.envelope["message_id"] + "#1", "AUTHORITY#" + reference):
        c.store.client.update_item(
            TableName=c.store.table,
            Key={"pk": {"S": "TENANT#tenant"}, "sk": {"S": key}},
            UpdateExpression="SET expires_at=:value",
            ExpressionAttributeValues={":value": {"S": expiry}},
        )
    c.mapping["not_after"] = expiry
    mapping_key = "DOMAIN_OPERATION#" + reference.removeprefix("paid-domain:")
    c.store.client.update_item(
        TableName=c.store.table,
        Key={"pk": {"S": "TENANT#tenant"}, "sk": {"S": mapping_key}},
        UpdateExpression="SET mapping=:value",
        ExpressionAttributeValues={":value": {"S": continuation.canonical(c.mapping)}},
    )
    historical_authority = c.store._read("TENANT#tenant", "AUTHORITY#" + reference)
    c.operation["max_runtime_seconds"] = 120
    with pytest.raises(BootstrapRefusedError):
        c.store.live_grant(invocation_id=c.envelope["message_id"], tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    result = await run(c)
    assert result["predecessor_not_after"] == datetime.fromisoformat(expiry).isoformat()
    assert datetime.fromisoformat(result["not_after"]) == datetime.fromisoformat(result["issued_at"]) + timedelta(seconds=120)
    assert c.store._read("TENANT#tenant", "AUTHORITY#" + reference) == historical_authority
    assert c.store._read("TENANT#tenant", "GRANT#" + c.envelope["message_id"] + "#1")["expires_at"] == {"S": expiry}
    assert (
        c.store.live_grant(
            invocation_id=result["envelope"]["message_id"], tenant_id="tenant", attempt=1, now=datetime.now(UTC)
        ).authority.reference_id
        != reference
    )
    assert await run(c) == result


@pytest.mark.parametrize("field", ["human_id", "expires_at", "authority_kind"])
async def test_invalid_fresh_authority_cannot_partially_retire_predecessor(closed, monkeypatch, field):
    c = closed
    original = c.store.provision_pending

    def malformed(**kwargs):
        kwargs["authority_item"][field] = {"S": "wrong"}
        return original(**kwargs)

    monkeypatch.setattr(c.store, "provision_pending", malformed)
    with pytest.raises(BootstrapRefusedError):
        await run(c)
    assert c.store._read("TENANT#tenant", "EXEC#" + c.envelope["message_id"]) == c.original
    assert c.store._read("TENANT#tenant", "GRANT#" + c.envelope["message_id"] + "#1") == c.original_grant
    assert continuation._receipt(c.store, "tenant", c.envelope["message_id"]) is None


@pytest.mark.parametrize("scope", ["action", "target", "delegation", "flow", "concurrency", "chain", "mode", "receipt", "runtime"])
async def test_fresh_authority_primitive_refuses_non_observation_scope(closed, monkeypatch, scope):
    c = closed
    original = c.store.provision_pending

    def widened(**kwargs):
        kwargs = copy.deepcopy(kwargs)
        grant = kwargs["grant"]
        if scope == "action":
            grant = replace(grant, allowed_actions=frozenset({AgentAction.MONITOR, AgentAction.DISPATCH}))
        elif scope == "target":
            grant = replace(grant, target_run_ids=frozenset({"other-run"}))
        elif scope == "delegation":
            grant = replace(grant, delegable_actions=frozenset({AgentAction.MONITOR}))
        elif scope == "flow":
            grant = replace(grant, flow_id="other-flow")
        elif scope == "concurrency":
            grant = replace(grant, max_dispatch_concurrency=1)
        elif scope == "chain":
            grant = replace(grant, max_chain_depth=1)
        elif scope == "mode":
            changed = {**c.identity, "mode": "execution"}
            kwargs["envelope"]["domain_operation"] = changed
            kwargs["execution_metadata"]["domain_operation"] = {"S": continuation.canonical(changed)}
        elif scope == "receipt":
            kwargs["execution_metadata"]["domain_observation_continuation"] = {"S": "invalid"}
            grant = replace(grant, authority=replace(grant.authority, reference_id="paid-domain-observation:invalid"))
            kwargs["authority_item"]["sk"] = {"S": "AUTHORITY#" + grant.authority.reference_id}
        else:
            grant = replace(grant, expires_at=datetime.now(UTC) + timedelta(hours=2))
            kwargs["authority_item"]["expires_at"] = {"S": _iso(grant.expires_at)}
        kwargs["grant"] = grant
        return original(**kwargs)

    monkeypatch.setattr(c.store, "provision_pending", widened)
    with pytest.raises(BootstrapRefusedError):
        await run(c)
    assert c.store._read("TENANT#tenant", "EXEC#" + c.envelope["message_id"]) == c.original
    keys = [row["sk"]["S"] for row in c.store.client.scan(TableName=c.store.table)["Items"]]
    assert not any(key.startswith("AUTHORITY#paid-domain-observation:") for key in keys)


@pytest.mark.parametrize(
    "mutation",
    [
        "claim",
        "late_claim",
        "pod_present",
        "human_revoked",
        "wrong_uid",
        "wrong_scope",
        "wrong_epoch",
        "budget",
        "version",
        "fence",
        "unbound",
        "assignment",
        "expiry",
        "revoked",
        "authority_revoked",
    ],
)
async def test_closed_scope_or_identity_failure_has_no_retirement(closed, mutation):
    c = closed
    if mutation == "claim":
        c.connection.fetchval.return_value = True
    if mutation == "late_claim":
        c.connection.fetchval.side_effect = [False, True]
    if mutation == "pod_present":
        c.workload.is_absent.return_value = False
    if mutation == "human_revoked":
        c.humans.side_effect = BootstrapRefusedError("revoked")
    if mutation == "wrong_uid":
        c.body.observation_continuation.expected_workload_uid = "11111111-1111-4111-8111-111111111111"
    if mutation == "wrong_scope":
        c.body.mode = "execution"
    if mutation == "wrong_epoch":
        c.body.observation_continuation.expected_credential_epoch = 2
    if mutation == "budget":
        c.operation["budget_state"] = "released"
    if mutation == "version":
        c.body.expected_version = 3
    if mutation == "fence":
        c.body.expected_fence = 2
    if mutation == "unbound":
        c.store.client.delete_item(TableName=c.store.table, Key={"pk": {"S": "POD#" + UID}, "sk": {"S": "BINDING"}})
    if mutation == "assignment":
        c.store.client.update_item(
            TableName=c.store.table,
            Key={"pk": {"S": "PODTASK#" + UID}, "sk": {"S": "DELIVERY"}},
            UpdateExpression="SET invocation_id=:other",
            ExpressionAttributeValues={":other": {"S": "other"}},
        )
    if mutation == "expiry":
        c.store.client.update_item(
            TableName=c.store.table,
            Key={"pk": {"S": "TENANT#tenant"}, "sk": c.original_grant["sk"]},
            UpdateExpression="SET expires_at=:past",
            ExpressionAttributeValues={":past": {"S": "2020-01-01T00:00:00Z"}},
        )
    if mutation == "revoked":
        c.store.client.update_item(
            TableName=c.store.table,
            Key={k: c.original_grant[k] for k in ("pk", "sk")},
            UpdateExpression="SET revoked=:value",
            ExpressionAttributeValues={":value": {"BOOL": True}},
        )
    if mutation == "authority_revoked":
        c.store.client.update_item(
            TableName=c.store.table,
            Key={"pk": {"S": "TENANT#tenant"}, "sk": {"S": "AUTHORITY#" + c.original_grant["authority_reference_id"]["S"]}},
            UpdateExpression="SET #st=:value",
            ExpressionAttributeNames={"#st": "status"},
            ExpressionAttributeValues={":value": {"S": "revoked"}},
        )
    with pytest.raises(BootstrapRefusedError):
        await run(c)
    assert c.store._read("TENANT#tenant", "EXEC#" + c.envelope["message_id"]) == c.original
    assert continuation._receipt(c.store, "tenant", c.envelope["message_id"]) is None


@pytest.mark.parametrize("mutation", ["uid", "sa", "digest", "running", "selector", "writable", "command", "success"])
async def test_untrusted_or_nonterminal_archive_is_not_exit_authority(closed, mutation):
    c = closed
    pod = c.audit["responseObject"]
    worker = pod["spec"]["containers"][0]
    if mutation == "uid":
        pod["metadata"]["uid"] = "different"
    if mutation == "sa":
        pod["spec"]["serviceAccountName"] = "different"
    if mutation == "digest":
        pod["status"]["containerStatuses"][0]["imageID"] = "registry/worker@malformed"
    if mutation == "running":
        pod["status"]["phase"] = "Running"
    if mutation == "selector":
        worker["env"][0]["value"] = "{}"
    if mutation == "writable":
        worker["volumeMounts"][0]["readOnly"] = False
    if mutation == "command":
        worker["command"] = ["sh"]
    if mutation == "success":
        pod["status"]["containerStatuses"][0]["state"]["terminated"]["exitCode"] = 0
    with pytest.raises((BootstrapRefusedError, ExitRecoveryRefusedError)):
        await run(c)
    assert c.store._read("TENANT#tenant", "EXEC#" + c.envelope["message_id"]) == c.original


async def test_concurrent_assignment_change_rolls_back_entire_dynamodb_transaction(closed):
    c = closed

    def race():
        c.store.client.update_item(
            TableName=c.store.table,
            Key={"pk": {"S": "PODTASK#" + UID}, "sk": {"S": "DELIVERY"}},
            UpdateExpression="SET #v=:v",
            ExpressionAttributeNames={"#v": "version"},
            ExpressionAttributeValues={":v": {"S": "racing-version"}},
        )

    c.authorize.side_effect = race
    with pytest.raises(BootstrapRefusedError):
        await run(c)
    assert c.store._read("TENANT#tenant", "EXEC#" + c.envelope["message_id"]) == c.original
    assert c.store._read("TENANT#tenant", "GRANT#" + c.envelope["message_id"] + "#1") == c.original_grant
    assert continuation._receipt(c.store, "tenant", c.envelope["message_id"]) is None
    keys = [row["sk"]["S"] for row in c.store.client.scan(TableName=c.store.table)["Items"]]
    assert not any(key.startswith("AUTHORITY#paid-domain-observation:") for key in keys)


async def test_ambiguous_committed_transaction_recovers_same_successor(closed, monkeypatch):
    original = closed.store.client.transact_write_items

    def lost_response(**kwargs):
        original(**kwargs)
        raise ClientError({"Error": {"Code": "InternalServerError", "Message": "lost response"}}, "TransactWriteItems")

    monkeypatch.setattr(closed.store.client, "transact_write_items", lost_response)
    result = await run(closed)
    assert result == await run(closed)


@pytest.mark.parametrize("closed", ["expired-unbound"], indirect=True)
async def test_expired_unbound_successor_keeps_predecessor_pending_and_preserves_history(closed):
    c = closed
    predecessor = c.envelope["message_id"]
    mapping_key = "DOMAIN_OPERATION#" + c.original_grant["authority_reference_id"]["S"].removeprefix("paid-domain:")
    original_mapping = c.store._read("TENANT#tenant", mapping_key)
    authority_key = "AUTHORITY#" + c.original_grant["authority_reference_id"]["S"]
    authority = c.store._read("TENANT#tenant", authority_key)
    assert c.original["status"] == {"S": "pending"}
    assert "workload_binding" not in c.original
    assert datetime.fromisoformat(c.mapping["not_after"]) < datetime.now(UTC)
    assert c.delivery.read(UID) is None
    before = copy.deepcopy((c.operation, c.lease))
    result = await run(c)
    assert (c.operation, c.lease) == before
    assert c.store._read("TENANT#tenant", "EXEC#" + predecessor) == c.original
    assert c.store._read("TENANT#tenant", mapping_key) == original_mapping
    assert c.store._read("TENANT#tenant", authority_key) == authority
    assert c.store._read("TENANT#tenant", "GRANT#" + predecessor + "#1") == {
        **c.original_grant,
        "revoked": {"BOOL": True},
        "revocation_epoch": {"N": "2"},
    }
    assert c.store._read("POD#" + UID, "BINDING") is None
    assert c.delivery.read(UID) is None
    assert result["predecessor_kind"] == "expired-unbound"
    assert "exit" not in result
    c.logs.filter_log_events.assert_not_called()
    c.workload.is_absent.assert_not_called()
    c.humans.assert_awaited_once()
    assert await run(c) == result
    grant = c.store.live_grant(invocation_id=result["envelope"]["message_id"], tenant_id="tenant", attempt=1, now=datetime.now(UTC))
    assert grant.allowed_actions == frozenset({AgentAction.MONITOR})
    assert not grant.delegable_actions and not grant.target_run_ids
    assert grant.max_chain_depth == grant.max_dispatch_concurrency == 0
    assert grant.expires_at == datetime.fromisoformat(result["issued_at"]) + timedelta(hours=1)
    with pytest.raises(BootstrapRefusedError):
        c.store.bind(invocation_id=predecessor, digest=envelope_digest(c.envelope), pod=c.pod, now=datetime.now(UTC))


@pytest.mark.parametrize("closed", ["expired-unbound"], indirect=True)
@pytest.mark.parametrize("fault", ["bound", "active", "epoch", "revoked", "authority", "unexpired", "claim", "human"])
async def test_expired_unbound_refuses_changed_source_without_partial_issuance(closed, fault):
    c = closed
    predecessor = c.envelope["message_id"]
    if fault == "claim":
        c.native_guard.side_effect = BootstrapRefusedError("native history changed")
    elif fault == "human":
        c.humans.side_effect = BootstrapRefusedError("original human revoked")
    else:
        key, field, value = "EXEC#" + predecessor, "workload_binding", {"S": UID}
        if fault == "active":
            field, value = "status", {"S": "active"}
        elif fault == "epoch":
            field, value = "current_credential_epoch", {"N": "2"}
        elif fault == "revoked":
            key, field, value = "GRANT#" + predecessor + "#1", "revoked", {"BOOL": True}
        elif fault == "authority":
            key, field, value = "AUTHORITY#" + c.original_grant["authority_reference_id"]["S"], "status", {"S": "revoked"}
        elif fault == "unexpired":
            # A coherent but still-live old authority is not eligible. Preserve
            # agreement between the three historical records under test.
            expiry = _iso(datetime.now(UTC) + timedelta(hours=1))
            for historical in ("GRANT#" + predecessor + "#1", "AUTHORITY#" + c.original_grant["authority_reference_id"]["S"]):
                c.store.client.update_item(
                    TableName=c.store.table,
                    Key={"pk": {"S": "TENANT#tenant"}, "sk": {"S": historical}},
                    UpdateExpression="SET expires_at=:expiry",
                    ExpressionAttributeValues={":expiry": {"S": expiry}},
                )
            c.mapping["not_after"] = expiry
            key = "DOMAIN_OPERATION#" + c.original_grant["authority_reference_id"]["S"].removeprefix("paid-domain:")
            field, value = "mapping", {"S": continuation.canonical(c.mapping)}
        c.store.client.update_item(
            TableName=c.store.table,
            Key={"pk": {"S": "TENANT#tenant"}, "sk": {"S": key}},
            UpdateExpression="SET #field=:value",
            ExpressionAttributeNames={"#field": field},
            ExpressionAttributeValues={":value": value},
        )
    before = c.store.client.scan(TableName=c.store.table)["Items"]
    with pytest.raises(BootstrapRefusedError):
        await run(c)
    assert c.store.client.scan(TableName=c.store.table)["Items"] == before
    assert continuation._receipt(c.store, "tenant", predecessor) is None


@pytest.mark.parametrize("closed", ["expired-unbound"], indirect=True)
async def test_expired_unbound_atomic_check_refuses_racing_binding(closed):
    c = closed

    def race():
        c.store.client.update_item(
            TableName=c.store.table,
            Key={"pk": {"S": "TENANT#tenant"}, "sk": {"S": "EXEC#" + c.envelope["message_id"]}},
            UpdateExpression="SET workload_binding=:uid",
            ExpressionAttributeValues={":uid": {"S": UID}},
        )

    c.authorize.side_effect = race
    with pytest.raises(BootstrapRefusedError):
        await run(c)
    assert c.store._read("TENANT#tenant", "GRANT#" + c.envelope["message_id"] + "#1") == c.original_grant
    assert continuation._receipt(c.store, "tenant", c.envelope["message_id"]) is None


@pytest.mark.parametrize("field,value", [("expected_workload_uid", UID), ("audit_id", AUDIT), ("audit_at", "2026-01-01T00:00:00+00:00")])
def test_expired_unbound_request_cannot_assert_workload_or_archived_exit(field, value):
    with pytest.raises(ValidationError):
        DispatchRequest(
            domain="superplane",
            org_id="org",
            operation_id="operation",
            workspace_id="workspace",
            job_id="job",
            attempt_id="admission",
            mode="recovery",
            expected_version=4,
            expected_fence=8,
            observation_continuation={
                "kind": "expired-unbound",
                "predecessor_invocation_id": "domain-" + "a" * 32,
                "expected_credential_epoch": 1,
                field: value,
            },
        )
