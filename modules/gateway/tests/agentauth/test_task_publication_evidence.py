"""Historical proof comes from exact native bytes and correlated immutable images."""

import copy
import hashlib
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.agentauth import task_publication_evidence as module
from src.agentauth.task_publication_recovery import _basis, _read, validate_proof
from tests.agentauth.test_task_publication_recovery import TASK, recovery  # noqa: F401


@pytest.fixture
def historical(recovery, monkeypatch):  # noqa: F811
    basis = _basis(*_read(recovery.repo, TASK, "validation"))
    raw_manifest = {
        "schema_version": "1.0",
        "provider": "github",
        "repository": "example/project",
        "repository_id": "123",
        "source_revision": "a" * 40,
        "local_head": "b" * 40,
        "base_tree": "c" * 40,
        "tree": "d" * 40,
        "changes": [{"path": "src/main.py", "mode": "100644", "deleted": False, "content_base64": "cHJpbnQoMSk="}],
    }
    raw = json.dumps(raw_manifest).encode()
    manifest_digest = hashlib.sha256(raw).hexdigest()
    basis["publication"]["binding"]["artifact_digest"] = manifest_digest
    artifact = SimpleNamespace(
        task_id=TASK,
        tenant_id="fixture",
        owner_principal_id="human:owner",
        version=1,
        content_type="application/json",
        content_sha256=manifest_digest,
    )
    artifacts = SimpleNamespace(load_artifact=Mock(return_value=artifact), read_artifact=Mock(return_value=raw))
    account = "123456789012"
    gateway_image = account + ".dkr.ecr.us-east-1.amazonaws.com/gateway@sha256:" + "e" * 64
    worker_image = account + ".dkr.ecr.us-east-1.amazonaws.com/worker@sha256:" + "f" * 64
    request_id = "10000000-0000-4000-8000-000000000099"
    operation = "publication:" + basis["publication"]["request_digest"]
    gateway_pod = {"namespace_name": "gateway", "container_name": "bedrockgateway", "pod_id": "gateway-pod", "container_hash": gateway_image}
    worker_pod = {
        "namespace_name": "workers",
        "container_name": "agent-worker",
        "pod_id": basis["workload"]["uid"],
        "pod_name": basis["workload"]["name"],
        "container_hash": worker_image,
    }

    def event(identifier, value, pod):
        return {
            "eventId": identifier,
            "logStreamName": "fixture-stream",
            "timestamp": int(datetime.fromisoformat(value["timestamp"].replace("Z", "+00:00")).timestamp() * 1000),
            "message": json.dumps({"log": json.dumps(value), "log_processed": value, "kubernetes": pod}),
        }

    common = {"request_id": request_id, "path": "/internal/v1/agent/task/repository-publication", "method": "POST"}
    first = event("1", {**common, "event": "request_start", "timestamp": "2026-01-01T10:00:05Z"}, gateway_pod)
    last = event("2", {**common, "event": "request_end", "status_code": 202, "timestamp": "2026-01-01T10:00:06Z"}, gateway_pod)
    callback = event(
        "3",
        {
            "request_id": request_id,
            "operation_key": operation,
            "message": "Task provider operation stopped",
            "exception_type": "OperationRefusedError",
            "timestamp": "2026-01-01T10:00:07Z",
        },
        gateway_pod,
    )
    worker = event("0", {"message": "Task " + TASK, "timestamp": "2026-01-01T09:00:00Z"}, worker_pod)
    rows = {request_id: [first, last, callback], operation: [callback], basis["workload"]["uid"]: [worker]}
    reader = Mock(side_effect=lambda logs, group, **kwargs: copy.deepcopy(rows[kwargs["needle"]]))
    monkeypatch.setattr(module, "_events", reader)
    images = Mock(
        side_effect=lambda ecr, **kwargs: {
            "sources": kwargs["expected"],
            "manifest_sha256": kwargs["image"].split("@")[1],
            "image": kwargs["image"],
            "layers": ["sha256:" + "a" * 64],
        }
    )
    monkeypatch.setattr(module, "image_sources", images)
    aws = SimpleNamespace(client=lambda *args, **kwargs: SimpleNamespace(get_caller_identity=lambda: {"Account": account}))
    evidence = module.HistoricalPublicationEvidence(
        aws=aws,
        artifacts=artifacts,
        account=account,
        region="us-east-1",
        log_group="fixture",
        gateway_request_id=request_id,
        worker_namespace="workers",
        gateway_namespace="gateway",
        worker_image=worker_image,
        gateway_image=gateway_image,
    )
    return SimpleNamespace(**locals())


@pytest.mark.asyncio
async def test_exact_callback_and_eleven_reviewed_image_sources_without_invented_status(historical):
    h = historical
    proof = await h.evidence.read(h.basis)
    validate_proof(proof, h.basis)
    assert len(h.images.call_args_list[0].kwargs["expected"]) == 11
    assert proof["provider_http_status"] is None and proof["no_effect_proven"] is False
    assert proof["publisher"]["callback_event_id"] == "3"
    assert proof["request_evidence"]["gateway_http_status"] == 202
    assert h.artifacts.read_artifact.call_count == 1


def change_event(event, *, value=None, pod=None, inconsistent=False):
    envelope = json.loads(event["message"])
    parsed = json.loads(envelope["log"])
    parsed.update(value or {})
    envelope["kubernetes"].update(pod or {})
    envelope["log"] = json.dumps(parsed)
    if not inconsistent:
        envelope["log_processed"] = parsed
    event["message"] = json.dumps(envelope)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "transport",
        "timeout",
        "wrong_callback",
        "wrong_request",
        "wrong_image",
        "wrong_pod",
        "wrong_worker",
        "wrong_worker_image",
        "duplicate_callback",
        "absent_callback",
        "late_callback",
        "wrong_gateway_status",
        "raw_log_differs",
        "image_sources_differ",
        "manifest_bytes",
        "manifest_owner",
        "manifest_scope",
    ],
)
async def test_historical_uncertainty_is_ineligible(historical, fault):
    h = historical
    if fault in {"transport", "timeout"}:
        change_event(h.callback, value={"exception_type": "ProviderUnavailableError" if fault == "transport" else "TimeoutError"})
    elif fault == "wrong_callback":
        change_event(h.callback, value={"operation_key": "publication:" + "0" * 64})
    elif fault == "wrong_request":
        change_event(h.callback, value={"request_id": "foreign"})
    elif fault == "wrong_image":
        change_event(h.callback, pod={"container_hash": "wrong-image"})
    elif fault == "wrong_pod":
        change_event(h.callback, pod={"pod_id": "other-pod"})
    elif fault == "wrong_worker":
        change_event(h.worker, pod={"pod_id": "foreign"})
    elif fault == "wrong_worker_image":
        change_event(h.worker, pod={"container_hash": "wrong-worker"})
    elif fault == "duplicate_callback":
        h.rows[h.operation].append(copy.deepcopy(h.callback))
    elif fault == "absent_callback":
        h.rows[h.operation].clear()
    elif fault == "late_callback":
        change_event(h.callback, value={"timestamp": "2026-01-01T10:00:09Z"})
    elif fault == "wrong_gateway_status":
        change_event(h.last, value={"status_code": 500})
    elif fault == "raw_log_differs":
        change_event(h.callback, value={"exception_type": "ProviderUnavailableError"}, inconsistent=True)
    elif fault == "image_sources_differ":
        h.images.side_effect = ValueError("historical image sources differ")
    elif fault == "manifest_bytes":
        h.artifacts.read_artifact.return_value = b"modified"
    elif fault == "manifest_owner":
        h.artifact.owner_principal_id = "human:other"
    elif fault == "manifest_scope":
        h.raw_manifest["changes"][0]["path"] = "foreign/file.py"
        raw = json.dumps(h.raw_manifest).encode()
        h.artifact.content_sha256 = hashlib.sha256(raw).hexdigest()
        h.basis["publication"]["binding"]["artifact_digest"] = h.artifact.content_sha256
        h.artifacts.read_artifact.return_value = raw
    with pytest.raises(ValueError):
        await h.evidence.read(h.basis)
