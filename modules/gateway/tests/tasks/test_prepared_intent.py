"""Supersession competes with real native acceptance on the same DynamoDB item."""

# ruff: noqa: F811
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from botocore.exceptions import EndpointConnectionError

from src.agentauth.task_admission import TaskAdmission, TaskAdmissionError
from src.tasks.prepared_intent import AcceptedRequestError, SupersededRequestError, retire
from src.tasks.records import idempotency_partition, payload_digest, task_work_partition
from src.tasks.store import TaskStoreError
from tests.agentauth.test_task_admission_integration import flow, submit  # noqa: F401
from tests.tasks.test_store import _request, client, store  # noqa: F401


def guard(store, request, **changes):
    return retire(
        store,
        **{
            "tenant": request.tenant,
            "principal": request.canonical_principal,
            "idempotency_key": request.idempotency_key,
            "request_digest": payload_digest(request.request_payload),
            "replacement_key": "replacement-key",
            "correction_digest": "c" * 64,
            **changes,
        },
    )


def test_supersession_wins_without_task_dispatch_or_ttl(store):
    request = _request()
    proof = guard(store, request)
    assert guard(store, request) == proof
    with pytest.raises(SupersededRequestError):
        store.accept(request)
    assert store.read_task(request.task_id) is None
    assert store._get(task_work_partition(request.task_id), "DISPATCH") is None
    row = store._read_idempotency(
        idempotency_partition(tenant=request.tenant, canonical_principal=request.canonical_principal, idempotency_key=request.idempotency_key)
    )
    assert not {"expires_at", "ttl", "task_id", "dispatch_id", "work_shard", "work_due"} & row.keys()
    with pytest.raises(TaskStoreError):
        guard(store, request, correction_digest="d" * 64)


def test_acceptance_wins_and_is_never_overwritten(store):
    request = _request()
    accepted = store.accept(request)
    before = deepcopy(store.read_task(request.task_id))
    with pytest.raises(AcceptedRequestError):
        guard(store, request)
    assert store.read_task(request.task_id) == before
    assert store.accept(request).task_id == accepted.task_id


def test_lost_guard_reply_is_reconciled_by_exact_durable_marker(store, monkeypatch):
    put = store._client.put_item

    def lost(**kwargs):
        put(**kwargs)
        raise EndpointConnectionError(endpoint_url="https://offline.invalid")

    monkeypatch.setattr(store._client, "put_item", lost)
    proof = guard(store, _request())
    assert proof["record_sha256"]


def test_unconfirmed_guard_never_claims_success(store, monkeypatch):
    def lost(**kwargs):
        raise EndpointConnectionError(endpoint_url="https://offline.invalid")

    monkeypatch.setattr(store._client, "put_item", lost)
    with pytest.raises(TaskStoreError, match="unconfirmed"):
        guard(store, _request())


def test_guard_wins_after_acceptance_has_prepared_transaction(store, monkeypatch):
    request = _request()
    transact = store._client.transact_write_items

    def paused(**kwargs):
        guard(store, request)
        return transact(**kwargs)

    monkeypatch.setattr(store._client, "transact_write_items", paused)
    with pytest.raises(SupersededRequestError):
        store.accept(request)
    assert store.read_task(request.task_id) is None


@pytest.mark.asyncio
async def test_admission_replay_of_superseded_key_is_409_before_model_or_budget(store, monkeypatch):
    monkeypatch.setenv("ADP_TASK_API_ADMISSION_ENABLED", "true")
    from types import SimpleNamespace

    request = _request()
    submit = request.request_payload
    submit["persona"] = request.persona
    guard(store, request)
    policy = {"status": "active", "task_scopes": ["submit"], "allowed_personas": [request.persona], "repositories": {}}
    service = TaskAdmission(store, policies=SimpleNamespace(get=lambda **kwargs: policy), budget=AsyncMock(), model_resolver=AsyncMock())
    caller = SimpleNamespace(tenant_id=request.tenant, principal_id=request.canonical_principal, require=lambda scope: None)
    with pytest.raises(TaskAdmissionError) as error:
        await service.admit(caller=caller, submit=submit, idempotency_key=request.idempotency_key, db=None)
    assert (error.value.code, error.value.status) == ("idempotency_conflict", 409)
    service.model_resolver.assert_not_called()
    service.budget.reserve_admission.assert_not_called()


def test_supersession_during_ingress_aborts_unspent_hold_and_returns_conflict(flow, monkeypatch):
    accept = flow.store.accept
    attempted = []

    def overtaken(request):
        attempted.append(request)
        guard(flow.store, request)
        return accept(request)

    abort = AsyncMock(wraps=flow.budget.abort_admission)
    monkeypatch.setattr(flow.store, "accept", overtaken)
    monkeypatch.setattr(flow.budget, "abort_admission", abort)
    response = submit('{"schema_version":"1.0","persona":"agent-task-investigator","instructions":"inspect"}', key="superseded-ingress-key")
    assert response["statusCode"] == 409, response
    abort.assert_awaited_once()
    assert len(attempted) == 1
    assert flow.store.read_task(attempted[0].task_id) is None
    assert flow.store._get(task_work_partition(attempted[0].task_id), "DISPATCH") is None
