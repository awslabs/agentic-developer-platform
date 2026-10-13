import json
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from types import SimpleNamespace
from uuid import UUID

import boto3
import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException

from tools_facade.executions import ADMISSION_KEY, ExecutionStore


def decision(*, owner="person-one", tenant="tenant-one", team="team-one", run=None, pod=None, expiry=None):
    return SimpleNamespace(
        principal=SimpleNamespace(user_id=owner, tenant_id=tenant, team_id=team),
        run_id=run, workload_id=pod, run_expires_at=expiry, receipt_id="first-gateway-receipt",
    )


def test_owner_can_resume_after_restarting_store_and_refreshing_token():
    first = ExecutionStore(clock=lambda: 1000)
    identifier = first.admit(None, "websearch___search", decision())
    assert str(UUID(identifier)) == identifier
    resumed = ExecutionStore(clock=lambda: 1010)
    assert resumed.admit(UUID(identifier), "websearch___search", decision()) == identifier
    row = boto3.client("dynamodb", region_name="us-east-1").get_item(
        TableName="adp-tools-dev-executions", Key={"execution_id": {"S": identifier}}, ConsistentRead=True,
    )["Item"]
    assert row["deadline_at"]["N"] == "1900" and row["retention_ttl"]["N"] == str(1900 + 30 * 86400)
    assert row["schema_version"]["S"] == "1.0" and row["generation"]["N"] == "1"
    assert row["frozen_grants"]["S"] == '["websearch___search"]'


@pytest.mark.parametrize("other", [
    decision(owner="other"), decision(tenant="other"), decision(team="other"),
    decision(run="run-one", pod="pod-one", expiry=1700),
])
def test_foreign_ownership_and_binding_fail_without_revealing_record(other):
    store = ExecutionStore(clock=lambda: 1000)
    identifier = UUID(store.admit(None, "websearch___search", decision()))
    with pytest.raises(HTTPException) as failure:
        store.admit(identifier, "websearch___search", other)
    assert failure.value.status_code == 404


def test_workload_run_and_pod_binding_and_frozen_tool_survive_restart():
    origin = decision(run="run-one", pod="pod-one", expiry=1200)
    identifier = UUID(ExecutionStore(clock=lambda: 1000).admit(None, "websearch___search", origin))
    store = ExecutionStore(clock=lambda: 1001)
    assert store.admit(identifier, "websearch___search", origin) == str(identifier)
    for other in (decision(run="run-two", pod="pod-one", expiry=1200),
                  decision(run="run-one", pod="pod-two", expiry=1200)):
        with pytest.raises(HTTPException) as failure:
            store.admit(identifier, "websearch___search", other)
        assert failure.value.status_code == 404
    with pytest.raises(HTTPException) as failure:
        store.admit(identifier, "browser___open", origin)
    assert failure.value.status_code == 404
    with pytest.raises(HTTPException) as failure:
        ExecutionStore(clock=lambda: 1200).admit(identifier, "websearch___search", origin)
    assert failure.value.status_code == 403


def test_unavailable_store_and_expired_run_never_admit(monkeypatch):
    monkeypatch.delenv("ADP_TOOLS_EXECUTION_TABLE")
    with pytest.raises(HTTPException) as missing:
        ExecutionStore(clock=lambda: 1000).admit(None, "websearch___search", decision())
    assert missing.value.status_code == 503
    with pytest.raises(HTTPException) as expired:
        ExecutionStore(table="adp-tools-dev-executions", clock=lambda: 1000).admit(
            None, "websearch___search", decision(run="run-one", pod="pod-one", expiry=1000),
        )
    assert expired.value.status_code == 403


REQUEST = UUID("00000000-0000-4000-8000-000000000099")
TOOL = "websearch___search"
ARGUMENTS = {"query": "site:example.org"}


def pause_admission():
    boto3.client("dynamodb", region_name="us-east-1").put_item(
        TableName="adp-tools-dev-executions",
        Item={"execution_id": {"S": ADMISSION_KEY}, "schema_version": {"S": "1.0"}},
        ConditionExpression="attribute_not_exists(execution_id)",
    )


def test_admission_off_survives_restart_without_removing_uncertain_reservations():
    store = ExecutionStore(clock=lambda: 1000)
    key, original, created = store.claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    assert created
    store.dispatched(key)
    receipt = store.lookup(UUID(original["operation_execution_id"]["S"]), REQUEST, TOOL, decision())
    assert receipt["status"]["S"] == "unknown"
    pause_admission()
    restarted = ExecutionStore(clock=lambda: 1001)
    with pytest.raises(HTTPException) as denied:
        restarted.claim(None, UUID("00000000-0000-4000-8000-000000000088"), TOOL, ARGUMENTS, decision())
    assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as denied:
        restarted.admit(None, TOOL, decision())
    assert denied.value.status_code == 403
    _, retry, created = restarted.claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    assert not created and retry == receipt
    confirmed = restarted.confirmed(key, {"jsonrpc": "2.0", "result": {"text": "paid"}})
    assert restarted.lookup(UUID(original["operation_execution_id"]["S"]), REQUEST, TOOL, decision()) == confirmed
    assert confirmed["receipt_id"]["S"] == original["receipt_id"]["S"]
    assert confirmed["request_id"]["S"] == original["request_id"]["S"]
    assert confirmed["dispatch_intent"]["S"] == "dispatched"
    assert confirmed["retention_ttl"] == original["retention_ttl"]
    assert restarted.result_chunk(confirmed, 0, 8192)["data_base64"]
    restarted.close(UUID(original["operation_execution_id"]["S"]), TOOL, decision())
    assert restarted.lookup(UUID(original["operation_execution_id"]["S"]), REQUEST, TOOL, decision()) == confirmed
    ExecutionStore(clock=lambda: 1900).fence_due()
    assert restarted.lookup(UUID(original["operation_execution_id"]["S"]), REQUEST, TOOL, decision()) == confirmed


def test_admission_off_fences_preexisting_pending_dispatch_without_erasing_receipt():
    store = ExecutionStore(clock=lambda: 1000)
    key, operation, _ = store.claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    pause_admission()
    with pytest.raises(HTTPException) as denied:
        ExecutionStore(clock=lambda: 1001).dispatched(key)
    assert denied.value.status_code == 403
    identifier = UUID(operation["operation_execution_id"]["S"])
    saved = ExecutionStore(clock=lambda: 1001).lookup(identifier, REQUEST, TOOL, decision())
    assert saved["status"]["S"] == "pending" and saved["dispatch_intent"]["S"] == "claimed"
    _, replay, created = ExecutionStore(clock=lambda: 1001).claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    assert not created and replay == saved
    with pytest.raises(HTTPException) as foreign:
        store.lookup(identifier, REQUEST, TOOL, decision(owner="another-person"))
    assert foreign.value.status_code == 404
    ExecutionStore(clock=lambda: 1900).fence_due()
    row = boto3.client("dynamodb", region_name="us-east-1").get_item(
        TableName="adp-tools-dev-executions", Key={"execution_id": {"S": str(identifier)}}, ConsistentRead=True,
    )["Item"]
    assert row["state"]["S"] == "closing" and row["cleanup_status"]["S"] == "unknown"
    assert ExecutionStore(clock=lambda: 1900).lookup(identifier, REQUEST, TOOL, decision()) == saved


def test_concurrent_same_request_has_one_execution_and_one_durable_operation():
    client = boto3.client("dynamodb", region_name="us-east-1")
    transaction_lock = Lock()

    class AtomicMotoClient:
        def transact_write_items(self, **kwargs):
            with transaction_lock:
                return client.transact_write_items(**kwargs)

        def get_item(self, **kwargs):
            with transaction_lock:
                return client.get_item(**kwargs)

    atomic_client = AtomicMotoClient()

    def claim():
        return ExecutionStore(client=atomic_client, table="adp-tools-dev-executions", clock=lambda: 1000).claim(
            None, REQUEST, TOOL, ARGUMENTS, decision(),
        )

    with ThreadPoolExecutor(max_workers=6) as workers:
        attempts = list(workers.map(lambda _: claim(), range(6)))
    assert sum(created for _, _, created in attempts) == 1
    assert len({operation["operation_execution_id"]["S"] for _, operation, _ in attempts}) == 1
    assert {operation["receipt_id"]["S"] for _, operation, _ in attempts} == {"first-gateway-receipt"}
    rows = boto3.client("dynamodb", region_name="us-east-1").scan(TableName="adp-tools-dev-executions")["Items"]
    assert len(rows) == 2


def test_changed_payload_conflicts_and_foreign_run_cannot_probe_payload():
    store = ExecutionStore(clock=lambda: 1000)
    store.claim(None, REQUEST, TOOL, ARGUMENTS, decision(run="run-one", pod="pod-one", expiry=1200))
    with pytest.raises(HTTPException) as conflict:
        store.claim(None, REQUEST, TOOL, {"query": "different"}, decision(run="run-one", pod="pod-one", expiry=1200))
    assert conflict.value.status_code == 409
    with pytest.raises(HTTPException) as foreign:
        store.claim(None, REQUEST, TOOL, {"query": "different"}, decision(run="run-two", pod="pod-one", expiry=1200))
    assert foreign.value.status_code == 404


def test_restart_before_and_after_dispatch_never_replays_paid_mutation():
    store = ExecutionStore(clock=lambda: 1000)
    key, original, created = store.claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    assert created and original["status"]["S"] == "pending"
    key_again, pending, created = ExecutionStore(clock=lambda: 1001).claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    assert key_again == key and not created and pending["status"]["S"] == "pending"
    store.dispatched(key)
    _, unknown, created = ExecutionStore(clock=lambda: 1002).claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    assert not created and unknown["status"]["S"] == "unknown"
    assert unknown["dispatch_intent"]["S"] == "dispatched"
    confirmed = store.confirmed(key, {"jsonrpc": "2.0", "error": {"code": -32000, "message": "failed"}})
    receipt = store.receipt(confirmed)
    assert receipt["status"] == "confirmed" and receipt["result_status"] == "error"
    _, replay, created = ExecutionStore(clock=lambda: 1003).claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    assert not created and store.receipt(replay) == receipt


def test_lost_transaction_reply_reads_original_claim_without_resubmitting():
    dynamodb = boto3.client("dynamodb", region_name="us-east-1")

    class LostResponse:
        def transact_write_items(self, **kwargs):
            dynamodb.transact_write_items(**kwargs)
            raise ClientError({"Error": {"Code": "RequestTimeout"}}, "TransactWriteItems")

        def get_item(self, **kwargs):
            return dynamodb.get_item(**kwargs)

    store = ExecutionStore(client=LostResponse(), table="adp-tools-dev-executions", clock=lambda: 1000)
    _, pending, created = store.claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    assert not created and pending["status"]["S"] == "pending"
    _, recovered, created = ExecutionStore(clock=lambda: 1001).claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    assert not created and store.receipt(recovered) == store.receipt(pending)


def test_deadline_worker_fences_original_execution_and_preserves_unknown_cleanup():
    store = ExecutionStore(clock=lambda: 1000)
    key, operation, _ = store.claim(None, REQUEST, TOOL, ARGUMENTS,
                                    decision(run="run-one", pod="pod-one", expiry=1200))
    identifier = operation["operation_execution_id"]["S"]
    ExecutionStore(clock=lambda: 1199).fence_due()
    assert store.admit(UUID(identifier), TOOL, decision(run="run-one", pod="pod-one", expiry=1200)) == identifier
    ExecutionStore(clock=lambda: 1200).fence_due()
    row = boto3.client("dynamodb", region_name="us-east-1").get_item(
        TableName="adp-tools-dev-executions", Key={"execution_id": {"S": identifier}}, ConsistentRead=True,
    )["Item"]
    assert row["state"]["S"] == "closing" and row["cleanup_status"]["S"] == "unknown"

    assert row["retention_ttl"]["N"] == str(1200 + 30 * 86400)
    ExecutionStore(clock=lambda: 1300).fence_due()
    with pytest.raises(HTTPException) as refused:
        store.dispatched(key)
    assert refused.value.status_code == 403
    assert store.receipt(operation)["status"] == "pending"


def test_lost_dispatch_reply_cannot_be_mistaken_for_expired_run_or_replayed():
    store = ExecutionStore(clock=lambda: 1000)
    key, original, _ = store.claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    dynamodb = boto3.client("dynamodb", region_name="us-east-1")

    class LostResponse:
        def get_item(self, **kwargs):
            return dynamodb.get_item(**kwargs)

        def transact_write_items(self, **kwargs):
            dynamodb.transact_write_items(**kwargs)
            raise ClientError({"Error": {"Code": "RequestTimeout"}}, "TransactWriteItems")

    uncertain = ExecutionStore(client=LostResponse(), table="adp-tools-dev-executions", clock=lambda: 1000)
    with pytest.raises(HTTPException) as failure:
        uncertain.dispatched(key)
    assert failure.value.status_code == 503
    _, recovered, created = ExecutionStore(clock=lambda: 1001).claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    assert not created and recovered["status"]["S"] == "unknown"
    assert recovered["operation_execution_id"] == original["operation_execution_id"]


def test_dispatch_rechecks_deadline_even_if_reconciler_has_not_run():
    now = [1000]
    store = ExecutionStore(clock=lambda: now[0])
    key, operation, _ = store.claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    now[0] = 1900
    with pytest.raises(HTTPException) as refused:
        store.dispatched(key)
    assert refused.value.status_code == 403
    assert store.receipt(operation)["status"] == "pending"
    ExecutionStore(clock=lambda: 1900).fence_due()
    identifier = operation["operation_execution_id"]["S"]
    row = boto3.client("dynamodb", region_name="us-east-1").get_item(
        TableName="adp-tools-dev-executions", Key={"execution_id": {"S": identifier}}, ConsistentRead=True,
    )["Item"]
    assert row["state"]["S"] == "closing" and row["cleanup_status"]["S"] == "unknown"


def test_concurrent_deadline_workers_do_not_widen_cleanup_or_invent_a_handle():
    store = ExecutionStore(clock=lambda: 1000)
    _, operation, _ = store.claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    with ThreadPoolExecutor(max_workers=3) as workers:
        list(workers.map(lambda _: ExecutionStore(clock=lambda: 1900).fence_due(), range(3)))
    identifier = operation["operation_execution_id"]["S"]
    row = boto3.client("dynamodb", region_name="us-east-1").get_item(
        TableName="adp-tools-dev-executions", Key={"execution_id": {"S": identifier}}, ConsistentRead=True,
    )["Item"]
    assert row["state"]["S"] == "closing" and row["cleanup_status"]["S"] == "unknown"
    assert "provider_handle" not in row and "cleanup_evidence" not in row


@pytest.mark.parametrize("dispatch_first", [True, False])
def test_close_and_dispatch_are_ordered_without_claiming_provider_stop(dispatch_first):
    store = ExecutionStore(clock=lambda: 1000)
    key, operation, _ = store.claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    identifier = UUID(operation["operation_execution_id"]["S"])
    if dispatch_first:
        store.dispatched(key)
    first = store.close(identifier, TOOL, decision())
    assert first == {"execution_id": str(identifier), "state": "closing", "cleanup_status": "unknown"}
    assert ExecutionStore(clock=lambda: 1001).close(identifier, TOOL, decision()) == first
    if not dispatch_first:
        with pytest.raises(HTTPException) as failure:
            store.dispatched(key)
        assert failure.value.status_code == 403
    saved = boto3.client("dynamodb", region_name="us-east-1").get_item(
        TableName="adp-tools-dev-executions", Key={"execution_id": {"S": key}}, ConsistentRead=True,
    )["Item"]
    assert saved["status"]["S"] == ("unknown" if dispatch_first else "pending")
    with pytest.raises(HTTPException) as refused:
        store.claim(identifier, UUID("00000000-0000-4000-8000-000000000098"), TOOL, ARGUMENTS, decision())
    assert refused.value.status_code == 403


def test_concurrent_dispatch_and_close_have_only_two_safe_outcomes():
    store = ExecutionStore(clock=lambda: 1000)
    key, operation, _ = store.claim(None, REQUEST, TOOL, ARGUMENTS, decision())
    identifier = UUID(operation["operation_execution_id"]["S"])

    def dispatch():
        try:
            store.dispatched(key)
            return "dispatched"
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        dispatched = workers.submit(dispatch)
        closed = workers.submit(store.close, identifier, TOOL, decision())
        assert closed.result()["cleanup_status"] == "unknown"
        result = dispatched.result()
    assert result in ("dispatched", 403)
    saved = boto3.client("dynamodb", region_name="us-east-1").get_item(
        TableName="adp-tools-dev-executions", Key={"execution_id": {"S": key}}, ConsistentRead=True,
    )["Item"]
    assert saved["status"]["S"] == ("unknown" if result == "dispatched" else "pending")


@pytest.mark.parametrize("other", [
    decision(owner="other"), decision(tenant="other"), decision(team="other"),
    decision(run="run-one", pod="pod-one", expiry=1700),
])
def test_only_original_owner_and_run_can_close(other):
    store = ExecutionStore(clock=lambda: 1000)
    identifier = UUID(store.admit(None, TOOL, decision()))
    with pytest.raises(HTTPException) as failure:
        store.close(identifier, TOOL, other)
    assert failure.value.status_code == 404
    with pytest.raises(HTTPException) as failure:
        store.close(identifier, "browser___open", decision())
    assert failure.value.status_code == 404
    assert store.admit(identifier, TOOL, decision()) == str(identifier)


def test_interpreter_session_preserves_frozen_tools_without_cross_family_widening():
    start_tool = "code_interpreter___start"
    execute_tool = "code_interpreter___execute"
    allowed = [start_tool, execute_tool, "code_interpreter___file", "code_interpreter___result"]
    store = ExecutionStore(clock=lambda: 1000)
    start_id = UUID("00000000-0000-4000-8000-000000000021")
    execute_id = UUID("00000000-0000-4000-8000-000000000022")
    _, start, created = store.claim(None, start_id, start_tool, {}, decision(), frozen_grants=allowed)
    assert created
    identifier = UUID(start["operation_execution_id"]["S"])
    restarted = ExecutionStore(clock=lambda: 1001)
    assert restarted.admit(identifier, execute_tool, decision()) == str(identifier)
    key, executed, fresh = restarted.claim(identifier, execute_id, execute_tool, {"code": "print(42)"}, decision())
    assert fresh and executed["operation_execution_id"]["S"] == str(identifier)
    assert restarted.lookup(identifier, execute_id, execute_tool, decision()) == executed
    with pytest.raises(HTTPException) as missing_grant:
        restarted.claim(identifier, UUID("00000000-0000-4000-8000-000000000023"),
                        "code_interpreter___close", {}, decision())
    assert missing_grant.value.status_code == 404
    with pytest.raises(HTTPException) as foreign_family:
        restarted.admit(identifier, "browser___step", decision())
    assert foreign_family.value.status_code == 404
    with pytest.raises(HTTPException) as foreign_owner:
        restarted.admit(identifier, execute_tool, decision(owner="other-person"))
    assert foreign_owner.value.status_code == 404
    original = boto3.client("dynamodb", region_name="us-east-1").get_item(
        TableName="adp-tools-dev-executions", Key={"execution_id": {"S": str(identifier)}})["Item"]
    assert json.loads(original["frozen_grants"]["S"]) == allowed
    assert original["tool"]["S"] == start_tool
    assert restarted.close(identifier, start_tool, decision())["state"] == "closing"
    with pytest.raises(HTTPException) as fenced:
        restarted.claim(identifier, UUID("00000000-0000-4000-8000-000000000024"),
                        execute_tool, {}, decision())
    assert fenced.value.status_code == 403
    assert restarted.lookup(identifier, execute_id, execute_tool, decision()) == executed


def test_preexisting_interpreter_start_only_record_does_not_gain_new_operations():
    store = ExecutionStore(clock=lambda: 1000)
    identifier = UUID(store.admit(None, "code_interpreter___start", decision()))
    with pytest.raises(HTTPException) as refused:
        store.admit(identifier, "code_interpreter___execute", decision())
    assert refused.value.status_code == 404
    assert store.admit(identifier, "code_interpreter___start", decision()) == str(identifier)
