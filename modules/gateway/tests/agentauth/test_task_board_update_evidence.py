"""Historical HTTP evidence identifies implementation, never the missing receipt."""

import copy
import json
from types import SimpleNamespace

import pytest

from src.agentauth import task_board_update_evidence as module
from src.agentauth.task_board_update_recovery import SCHEMA_CONTRACT, SCHEMA_SOURCE_HASHES, SOURCE_HASHES, _time, validate_proof


@pytest.fixture
def historical(monkeypatch):
    task = {
        "task_id": "tsk_10000000-0000-4000-8000-000000000001",
        "invocation_id": "10000000-0000-4000-8000-000000000002",
        "child_exit": {"stopped_at": "2026-01-01T10:00:09Z"},
    }
    workload = {"uid": "10000000-0000-4000-8000-000000000003", "name": "worker-pod", "namespace": "workers"}
    basis = {"task": task, "tool": {"claimed_at": "2026-01-01T10:00:04Z", "completed_at": "2026-01-01T10:00:08Z"}, "workload": workload}
    request = "10000000-0000-4000-8000-000000000004"
    images = {kind: f"111111111111.dkr.ecr.us-east-1.amazonaws.com/{kind}@sha256:" + char * 64 for kind, char in (("worker", "a"), ("gateway", "b"))}
    stamp = int(_time("2026-01-01T10:00:05Z").timestamp() * 1000)

    def event(number, value, pod, timestamp):
        return {
            "eventId": f"event-{number}",
            "logStreamName": "stream",
            "timestamp": timestamp,
            "message": json.dumps({"log": json.dumps(value), "kubernetes": pod}),
        }

    worker_pod = {
        "pod_id": workload["uid"],
        "pod_name": workload["name"],
        "namespace_name": workload["namespace"],
        "container_name": "agent-worker",
        "container_hash": images["worker"],
    }
    gateway_pod = {
        "pod_id": "10000000-0000-4000-8000-000000000005",
        "namespace_name": "gateway",
        "container_name": "bedrockgateway",
        "container_hash": images["gateway"],
    }
    worker = [event(1, {"message": "Stopped " + task["invocation_id"]}, worker_pod, stamp)]
    request_value = {"request_id": request, "method": "POST", "path": "/internal/v1/agent/task/artifact"}
    gateway = [
        event(2, {**request_value, "event": "request_start"}, gateway_pod, stamp),
        event(3, {**request_value, "event": "request_end", "status_code": 409}, gateway_pod, stamp + 200),
    ]
    calls = []
    aws = SimpleNamespace(client=lambda service, **kwargs: SimpleNamespace(get_caller_identity=lambda: {"Account": "111111111111"}))
    evidence = module.HistoricalBoardUpdateEvidence(
        aws=aws,
        account="111111111111",
        region="us-east-1",
        log_group="fixture",
        gateway_request_id=request,
        worker_namespace="workers",
        gateway_namespace="gateway",
        worker_image=images["worker"],
        gateway_image=images["gateway"],
    )
    monkeypatch.setattr(module, "_events", lambda logs, group, **kwargs: worker if kwargs["needle"] == workload["uid"] else gateway)

    def sources(ecr, **kwargs):
        calls.append(kwargs)
        return {"image": kwargs["image"], "manifest_sha256": kwargs["image"].split("@")[1], "sources": kwargs["expected"], "layers": []}

    monkeypatch.setattr(module, "image_sources", sources)
    return SimpleNamespace(evidence=evidence, basis=basis, worker=worker, gateway=gateway, calls=calls)


def edit_event(event, *, value=None, pod=None):
    envelope = json.loads(event["message"])
    if value:
        envelope["log"] = json.dumps({**json.loads(envelope["log"]), **value})
    if pod:
        envelope["kubernetes"].update(pod)
    event["message"] = json.dumps(envelope)


def test_pinned_sources_and_compact_logs_do_not_attribute_missing_receipt(historical):
    state = historical
    proof = state.evidence._read(state.basis)
    validate_proof(proof, state.basis)
    assert proof["request_evidence"]["http_receipt_attributed_to_task"] is False
    assert proof["request_evidence"]["worker"]["count"] == 1 and proof["request_evidence"]["gateway"]["count"] == 2
    assert all(set(call["expected"]) == set(SOURCE_HASHES[kind]) for call, kind in zip(state.calls, ("worker", "gateway"), strict=True))
    assert "event-1" not in json.dumps(proof)  # bounded digests, not unlimited raw logs


def test_schema_contract_requires_its_own_400_window_and_image_sources(historical):
    state = historical
    state.basis["contract"] = SCHEMA_CONTRACT
    with pytest.raises(ValueError, match="rejected update window"):
        state.evidence._read(state.basis)
    assert not state.calls
    edit_event(state.gateway[1], value={"status_code": 400})
    proof = state.evidence._read(state.basis)
    validate_proof(proof, state.basis)
    assert proof["sources"] == SCHEMA_SOURCE_HASHES
    assert all(call["expected"] == SCHEMA_SOURCE_HASHES[kind] for call, kind in zip(state.calls, ("worker", "gateway"), strict=True))


@pytest.mark.parametrize(
    "change",
    [
        "no_worker",
        "worker_uid",
        "worker_namespace",
        "worker_image",
        "worker_correlation",
        "gateway_image",
        "gateway_pod",
        "gateway_namespace",
        "request_id",
        "wrong_route",
        "wrong_status",
        "window",
        "missing_boundary",
        "duplicate_boundary",
        "account",
    ],
)
def test_ambiguous_or_wrong_implementation_never_reaches_image_reader(historical, change):
    state = historical
    if change == "no_worker":
        state.worker.clear()
    elif change == "worker_uid":
        edit_event(state.worker[0], pod={"pod_id": "other"})
    elif change == "worker_namespace":
        edit_event(state.worker[0], pod={"namespace_name": "other"})
    elif change == "worker_image":
        edit_event(state.worker[0], pod={"container_hash": "latest"})
    elif change == "worker_correlation":
        edit_event(state.worker[0], value={"message": "Unrelated task"})
    elif change == "gateway_image":
        edit_event(state.gateway[0], pod={"container_hash": "latest"})
    elif change == "gateway_pod":
        edit_event(state.gateway[0], pod={"pod_id": "other"})
    elif change == "gateway_namespace":
        edit_event(state.gateway[0], pod={"namespace_name": "other"})
    elif change == "request_id":
        edit_event(state.gateway[0], value={"request_id": "other"})
    elif change == "wrong_route":
        edit_event(state.gateway[1], value={"path": "/somewhere-else"})
    elif change == "wrong_status":
        edit_event(state.gateway[1], value={"status_code": 200})
    elif change == "window":
        state.gateway[1]["timestamp"] += 30000
    elif change == "missing_boundary":
        state.gateway.pop()
    elif change == "duplicate_boundary":
        state.gateway.append(copy.deepcopy(state.gateway[-1]))
    elif change == "account":
        state.evidence.account = "222222222222"
    with pytest.raises(ValueError):
        state.evidence._read(state.basis)
    assert state.calls == []


def test_image_source_hash_mismatch_cannot_return_a_proof(historical, monkeypatch):
    def mismatch(*args, **kwargs):
        raise ValueError("Historical image sources differ from the reviewed implementation")

    monkeypatch.setattr(module, "image_sources", mismatch)
    with pytest.raises(ValueError, match="sources differ"):
        historical.evidence._read(historical.basis)


def test_validation_input_contract_requires_own_original_worker_sources(historical):
    from src.agentauth.task_board_update_recovery import VALIDATION_CONTRACT, VALIDATION_SOURCE_HASHES

    state = historical
    state.basis["contract"] = VALIDATION_CONTRACT
    with pytest.raises(ValueError):
        state.evidence._read(state.basis)
    edit_event(state.gateway[1], value={"status_code": 200})
    proof = state.evidence._read(state.basis)
    validate_proof(proof, state.basis)
    assert proof["sources"] == VALIDATION_SOURCE_HASHES
    assert proof["request_evidence"]["http_receipt_attributed_to_task"] is False
