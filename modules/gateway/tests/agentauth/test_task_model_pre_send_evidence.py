"""Recovery consumes AWS log/image evidence, never a no-send boolean assertion."""

import copy
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.agentauth.task_model_input import TASK_MODEL_INPUT_POLICY, TASK_MODEL_INPUT_REQUEST_SHAPE
from src.agentauth.task_model_pre_send_evidence import HISTORICAL_SOURCES, HistoricalV4Evidence, validate_binding, verify_events


@pytest.fixture
def historical():
    turn = "10000000-0000-4000-8000-000000000001"
    request = "10000000-0000-4000-8000-000000000002"
    operation = {
        "task_id": "tsk_fixture",
        "turn_id": turn,
        "claimed_at": "2026-11-14T12:00:00Z",
        "model_id": "openai.gpt-6-sol",
        "request_digest": "d" * 64,
        "model_input_transport": {"version": 1, "byte_length": 67449, "content_sha256": "d" * 64},
    }
    grant = {
        "model_binding": {
            "transport": "openai_responses",
            "request_shape_version": TASK_MODEL_INPUT_REQUEST_SHAPE,
            "model_id": operation["model_id"],
        },
        "harness": {"model_input_transport": TASK_MODEL_INPUT_POLICY, "tools": ["fixture"]},
    }
    metadata = {
        "pod_name": "fixture-gateway",
        "namespace_name": "gateway",
        "pod_id": "pod-uid",
        "docker_id": "container-id",
        "container_name": "bedrockgateway",
        "container_hash": "123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-gateway@sha256:" + "a" * 64,
    }
    values = [
        {"event": "request_start", "method": "POST", "path": "/internal/v1/agent/task/model"},
        {
            "message": "Task model operation interrupted",
            "module": "src.agentauth.task_model",
            "task_id": operation["task_id"],
            "turn_id": turn,
            "exception_type": "ValidationError",
            "provider_may_have_started": True,
        },
        {"event": "request_end", "method": "POST", "path": "/internal/v1/agent/task/model", "status_code": 200},
    ]
    events = []
    for index, value in enumerate(values):
        value["request_id"] = request
        events.append(
            {
                "eventId": str(index),
                "timestamp": int(datetime.fromisoformat("2026-11-14T12:00:00+00:00").timestamp() * 1000) + index,
                "logStreamName": "aws-stream",
                "message": json.dumps({"log": json.dumps(value), "log_processed": value, "kubernetes": metadata}),
            }
        )
    return SimpleNamespace(operation=operation, grant=grant, metadata=metadata, events=events)


@pytest.mark.parametrize("fault", ["manifest_bool", "digest", "plain_shape", "no_tools"])
def test_manifest_and_grant_must_establish_the_exact_historical_invariant(historical, fault):
    state = historical
    if fault == "manifest_bool":
        state.operation["model_input_transport"]["version"] = True
    if fault == "digest":
        state.operation["request_digest"] = "f" * 64
    if fault == "plain_shape":
        state.grant["model_binding"]["request_shape_version"] = "different"
    if fault == "no_tools":
        state.grant["harness"]["tools"] = []
    with pytest.raises(ValueError):
        validate_binding(state.operation, state.grant)


@pytest.mark.parametrize("fault", ["other_turn", "timeout", "missing_start", "conflicting_container", "wrong_image", "bad_status"])
def test_independent_log_correlation_refuses_other_causes_or_container_identity(historical, fault):
    state = historical
    selected = 1
    if fault == "missing_start":
        state.events = state.events[1:]
    else:
        if fault == "bad_status":
            selected = 2
        envelope = json.loads(state.events[selected]["message"])
        value = json.loads(envelope["log"])
        if fault == "other_turn":
            value["turn_id"] = "different"
        if fault == "timeout":
            value["exception_type"] = "TimeoutError"
        if fault == "conflicting_container":
            envelope["kubernetes"]["docker_id"] = "other-container"
        if fault == "wrong_image":
            envelope["kubernetes"]["container_hash"] = "mutable-tag"
        if fault == "bad_status":
            value["status_code"] = 500
        envelope.update(log=json.dumps(value), log_processed=value)
        state.events[selected]["message"] = json.dumps(envelope)
    with pytest.raises(ValueError):
        verify_events(state.events, operation=state.operation, account="123456789012", region="us-east-1", namespace="gateway")


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "source_hash", "source_image"])
async def test_evidence_loader_reads_aws_and_actual_container_sources(historical, fault):
    state = historical
    aws = Mock()
    sts, logs = Mock(), Mock()
    sts.get_caller_identity.return_value = {"Account": "123456789012"}
    logs.filter_log_events.return_value = {"events": state.events}
    aws.client.side_effect = lambda name, **kwargs: {"sts": sts, "logs": logs}[name]
    reader = HistoricalV4Evidence(
        aws=aws,
        account="123456789012",
        region="us-east-1",
        log_group="aws-application",
        kubeconfig="fixture",
        namespace="gateway",
        source_pod="fixture-gateway",
    )
    image = state.metadata["container_hash"]
    pod = {
        "metadata": {"uid": "fixture-pod", "labels": {"app": "bedrockgateway"}, "ownerReferences": [{"kind": "ReplicaSet", "controller": True}]},
        "spec": {"containers": [{"name": "bedrockgateway", "image": image}]},
        "status": {"containerStatuses": [{"name": "bedrockgateway", "ready": True, "imageID": image}]},
    }
    if fault == "source_image":
        pod["status"]["containerStatuses"][0]["imageID"] = "other-image"
    sources = copy.deepcopy(HISTORICAL_SOURCES)
    if fault == "source_hash":
        sources["task_model.py"] = "0" * 64
    hashes = "\n".join(value + "  /app/src/agentauth/" + name for name, value in sources.items())
    reader._kubectl = Mock(side_effect=lambda *args: json.dumps(pod) if args[0] == "get" else hashes)
    if fault:
        with pytest.raises(ValueError):
            await reader.read(state.operation, state.grant)
    else:
        proof = await reader.read(state.operation, state.grant)
        assert proof["sources"] == HISTORICAL_SOURCES
        assert proof["input_manifest"] == state.operation["model_input_transport"]
        assert proof["gateway"]["container_hash"] == image
        assert len(proof["events"]) == 3 and logs.filter_log_events.call_count == 2
        assert reader._kubectl.call_count == 3


def test_maintenance_cli_does_not_require_application_auth_secrets():
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    environment = {key: value for key, value in os.environ.items() if key != "BG_TOKEN_SECRET_KEY"}
    result = subprocess.run(
        [sys.executable, "scripts/reconcile-task-v4-pre-send.py", "--help"], cwd=root, env=environment, capture_output=True, text=True, timeout=20
    )
    assert result.returncode == 0, result.stderr
    assert "--expected-snapshot" in result.stdout
